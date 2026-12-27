"""Loaded tables that requests share, so that one page view loads a table once.

Nothing here knows how a table is read: DeltaReader passes that in. What the store holds is never
changed after it was made. A newer state of a table replaces it, so requests can read it freely.
"""
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Generic, Optional, TypeVar
from weakref import WeakValueDictionary

log = logging.getLogger("snapshots")

DEFAULT_MAX_TABLES = 4
REUSE_SECONDS = 5          # how long a snapshot is served without looking for new commits
IDLE_SECONDS = 5 * 60      # an unused snapshot is dropped after this time, to free its memory

T = TypeVar("T")


def parse_max_tables(value: Optional[str]) -> int:
    """The MAX_CACHED_TABLES setting: a whole number, where 0 turns the store off."""
    text = (value or "").strip()
    if not text:
        return DEFAULT_MAX_TABLES
    if not (text.isascii() and text.isdigit()):
        raise ValueError(f"MAX_CACHED_TABLES must be a whole number of 0 or more, not {text!r}")
    return int(text)


class Once(Generic[T]):
    """A value that is worked out when first needed. Threads that need it meanwhile share the result or error."""

    def __init__(self, make: Callable[[], T]):
        self._make: Optional[Callable[[], T]] = make
        self._lock = threading.Lock()
        self._result: Optional[Future] = None

    def get(self) -> T:
        with self._lock:
            if self._result is None:
                self._result = Future()
                try:
                    self._result.set_result(self._make())
                except BaseException as e:  # panics in delta-rs are not an Exception
                    self._result.set_exception(e)
                self._make = None  # it can hold on to much more than the value
        result = self._result
        try:
            return result.result()
        finally:
            del self, result  # an error refers to this frame, which must not refer to the error

    def value(self) -> Optional[T]:
        """The value if it is worked out already, without waiting for it."""
        result = self._result
        return result.result() if result is not None and result.done() and result.exception() is None else None

    def failed(self, is_failure: Callable[[T], bool]) -> bool:
        """Whether working it out ended with an error, or with a value that counts as one."""
        result = self._result
        return result is not None and result.done() and (
            result.exception() is not None or is_failure(result.result()))


class SharedList(Generic[T]):
    """The items of a slow iterator, read only as far as needed and only once, by any number of threads."""

    def __init__(self, source: Iterator[T], limit: int):
        self._source = source
        self._limit = limit
        self._lock = threading.Lock()
        self._items: list[T] = []
        self._finished = False
        self._error: Optional[BaseException] = None

    def first(self, count: int, before_each: Callable[[], None] = lambda: None) -> list[T]:
        """The first items. An error of before_each only ends this call, and is not kept for others."""
        count = min(count, self._limit)
        # One item at a time, so that a caller who needs few does not wait for one who needs many
        for _ in range(count):
            before_each()
            if not self._read_next(count):
                break
        with self._lock:
            return self._items[:count]

    def _read_next(self, count: int) -> bool:
        """Read one more item, or return False if there are already count items or no more to read."""
        with self._lock:
            if len(self._items) >= count or self._finished:
                return False
            if self._error is not None:
                raise self._error
            try:
                self._items.append(next(self._source))
            except StopIteration:
                self._finished = True
            except BaseException as e:
                self._error = e
                raise
            return not self._finished

    @property
    def failed(self) -> bool:
        """Whether reading stopped with an error, which every later caller gets too."""
        with self._lock:
            return self._error is not None

    def all_if_read(self) -> Optional[list[T]]:
        """Every item, or None if some have not been read yet."""
        with self._lock:
            complete = self._finished or len(self._items) >= self._limit
            return list(self._items) if complete else None


@dataclass
class _Held:
    snapshot: Any
    checked: float   # when it was last known to be current
    used: float


class SnapshotStore:
    """The most recently used snapshots by table path, at most max_tables of them.

    Callers must validate the path first: the store returns what it holds to anyone who asks.
    is_temporary tells which errors say nothing about the snapshot held, such as a timeout.
    """

    def __init__(self, max_tables: int, is_temporary: Callable[[BaseException], bool] = lambda e: False):
        self.max_tables = max_tables
        self._is_temporary = is_temporary
        self._lock = threading.Lock()  # never held while a table is read
        self._held: OrderedDict[str, _Held] = OrderedDict()  # least recently used first
        self._loading: dict[str, Future] = {}
        self._timer: Optional[threading.Timer] = None
        # What is known of the logs of tables, by path. Only as long as a snapshot uses it, held here or by a request,
        # or requests for the table wait for their turn, so max_tables does not limit it
        self.logs: WeakValueDictionary[str, Any] = WeakValueDictionary()

    def get(self, key: str, load: Callable[[Optional[Any]], T]) -> T:
        """Return the snapshot for key, calling load if there is none or it may be out of date.

        load gets the previous snapshot, or None, and returns that same one or a new one. Requests that
        arrive while it runs wait for it and share its result or error. An error is not kept. After a temporary
        one the previous snapshot stays, and the next request passes it to load again.
        """
        if self.max_tables <= 0:
            return load(None)
        with self._lock:
            self._drop_idle()
            held = self._held.get(key)
            if held is not None:
                held.used = time.monotonic()
                self._held.move_to_end(key)
                if held.used - held.checked < REUSE_SECONDS:
                    return held.snapshot
            loading = self._loading.get(key)
            mine = loading is None
            if mine:
                loading = self._loading[key] = Future()
        if not mine:
            return loading.result()

        try:
            snapshot = load(held.snapshot if held is not None else None)
        except BaseException as e:  # panics in delta-rs are not an Exception
            with self._lock:
                del self._loading[key]
                if not self._is_temporary(e):
                    self._held.pop(key, None)
            loading.set_exception(e)
            raise
        with self._lock:
            del self._loading[key]
            now = time.monotonic()
            self._held.pop(key, None)
            while len(self._held) >= self.max_tables:
                self._held.popitem(last=False)
            self._held[key] = _Held(snapshot, checked=now, used=now)
            self._start_timer()
        loading.set_result(snapshot)
        return snapshot

    def discard(self, key: str, snapshot: Any) -> None:
        """Forget a snapshot that turned out not to work, unless a newer one has replaced it."""
        with self._lock:
            held = self._held.get(key)
            if held is not None and held.snapshot is snapshot:
                del self._held[key]

    def clear(self) -> None:
        with self._lock:
            self._held.clear()
            self.logs.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._held)

    def _drop_idle(self) -> None:
        now = time.monotonic()
        for key in [k for k, held in self._held.items() if now - held.used >= IDLE_SECONDS]:
            log.info("Dropping a table that was not used for a while")
            del self._held[key]

    def _start_timer(self) -> None:
        """Drop idle snapshots even if no more requests arrive."""
        if self._timer is None and self._held:
            oldest = min(held.used for held in self._held.values())
            self._timer = threading.Timer(max(0.0, oldest + IDLE_SECONDS - time.monotonic()), self._on_timer)
            self._timer.daemon = True
            self._timer.start()

    def _on_timer(self) -> None:
        with self._lock:
            self._timer = None
            self._drop_idle()
            self._start_timer()
