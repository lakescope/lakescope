"""Long searches that requests share, and that stop when no request waits for them any more.

Nothing here knows what is searched: DeltaReader passes that in. A request runs in a thread of its own, which
Python cannot stop from outside. Its work therefore has to ask now and then whether it is still wanted.
"""
import threading
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import Any, Generic, Optional, TypeVar

import anyio
import anyio.from_thread
import anyio.to_thread

T = TypeVar("T")

MAX_SEARCHES = 400  # that run at the same time, as many as requests about tables. Others wait without a thread

# Done when nobody waits for the answer of the request that this thread works on. None outside of a request
_gone: ContextVar[Optional[Future]] = ContextVar("gone", default=None)
# Gives up the slot of this request, if it has one
_free_slot: ContextVar[Callable[[], None]] = ContextVar("free_slot", default=lambda: None)


class RequestGone(Exception):
    """Nobody waits for the answer any more. Says nothing about the table."""


def check_wanted() -> None:
    """Raise RequestGone if nobody waits for the answer of the current request."""
    gone = _gone.get()
    if gone is not None and gone.done():
        raise RequestGone


def free_slot() -> None:
    """Let another request have the slot of the current one, which goes on without it."""
    _free_slot.get()()


@asynccontextmanager
async def _slot(slots: Optional[anyio.CapacityLimiter]) -> AsyncIterator[Callable[[], None]]:
    """Wait for a slot. Gives a function that frees it early, for the thread of the request."""
    if slots is None:
        yield lambda: None
        return
    holder = object()
    is_held = True

    def free() -> None:
        nonlocal is_held
        if is_held:
            is_held = False
            slots.release_on_behalf_of(holder)

    await slots.acquire_on_behalf_of(holder)
    try:
        yield lambda: anyio.from_thread.run_sync(free)  # limiters may only be used in the event loop
    finally:
        free()


async def run_while_wanted(
    work: Callable[[], T], gone: Callable[[], Awaitable[Any]] = anyio.sleep_forever,
    turn: Any = None, slots: Optional[anyio.CapacityLimiter] = None, limiter: Optional[anyio.CapacityLimiter] = None,
) -> T:
    """Run blocking work in a thread. When gone returns, or the caller is cancelled, the work is told to stop.

    turn and slots are limiters to wait for before a thread is used, and limiter is the one for the thread itself.
    The work can call free_slot when it no longer needs its place in slots.
    Raises RequestGone if the work was not done because of gone.
    """
    is_gone: Future = Future()
    outcome: Future = Future()  # not raised inside the task group, which would wrap the error

    def run(free: Callable[[], None]) -> None:
        _gone.set(is_gone)  # only for this call: every call has its own context
        _free_slot.set(free)
        try:
            outcome.set_result(work())
        except BaseException as e:
            outcome.set_exception(e)

    async with anyio.create_task_group() as tasks:
        async def watch() -> None:
            try:
                await gone()
            finally:
                is_gone.set_result(None)
            tasks.cancel_scope.cancel()

        tasks.start_soon(watch)
        async with turn or nullcontext(), _slot(slots) as free:
            # Returns when the thread is done, even if cancelled
            await anyio.to_thread.run_sync(run, free, limiter=limiter)
        tasks.cancel_scope.cancel()
    try:
        if not outcome.done():
            raise RequestGone
        return outcome.result()
    finally:
        del outcome  # see SharedSearch.result


class SharedSearch(Generic[T]):
    """A search in a thread of its own, for the requests that have joined it.

    It gets a function to call before each step, from any thread. If that returns False, nobody waits any more and
    the search must end. This is decided together with the last request leaving, so a search that has ended without a
    result is never joined, and one that goes on has never lost anything.
    """

    _threads_lock = threading.Lock()
    _threads = 0  # counted until they end, also if nobody waits for their search any more
    _queue: deque["SharedSearch"] = deque()

    def __init__(self, search: Callable[[Callable[[], bool]], T]):
        self._search: Optional[Callable[[Callable[[], bool]], T]] = search
        self._lock = threading.Lock()
        self._waiting = 1  # the request that makes it
        self._abandoned = False
        self._result: Future = Future()

    def start(self) -> None:
        """Search in a new thread, or once there are fewer than MAX_SEARCHES."""
        cls = SharedSearch
        with cls._threads_lock:
            if cls._threads >= MAX_SEARCHES:
                # Without those that nobody waits for, so there are never more than requests
                cls._queue = deque(search for search in cls._queue if search._is_wanted())
                cls._queue.append(self)
                return
            threading.Thread(target=self._run_all, name="search", daemon=True).start()
            cls._threads += 1

    def _run_all(self) -> None:
        """Run this search, and then those that wait for a thread."""
        cls, search = SharedSearch, self
        while True:
            search._run()
            with cls._threads_lock:
                if not cls._queue:
                    cls._threads -= 1
                    return
                search = cls._queue.popleft()

    def join(self) -> bool:
        """Wait for this search too, or return False if it was given up or failed. Call leave afterwards."""
        with self._lock:
            if self._abandoned or (self._result.done() and self._result.exception() is not None):
                return False
            self._waiting += 1
            return True

    def leave(self) -> None:
        with self._lock:
            self._waiting -= 1

    def result(self) -> T:
        """The result or error, once there is one. Raises RequestGone if the current request ends before that."""
        gone, result = _gone.get(), self._result
        wait([result] if gone is None else [result, gone], return_when=FIRST_COMPLETED)
        try:
            if not result.done():
                raise RequestGone
            return result.result()
        finally:
            # An error refers to the frames it went through. If one of them refers to the error, all that they
            # use is only freed when the garbage collector runs
            del self, result

    def _is_wanted(self) -> bool:
        with self._lock:
            self._abandoned = self._waiting == 0
            return not self._abandoned

    def _run(self) -> None:
        try:
            result = self._search(self._is_wanted)
        except BaseException as e:  # passed on to the requests, which handle it
            e.__traceback__ = e.__context__ = None  # their frames hold on to the search, see result
            self._result.set_exception(e)
        else:
            if not self._abandoned:
                self._result.set_result(result)
        self._search = None  # it holds on to the snapshot
