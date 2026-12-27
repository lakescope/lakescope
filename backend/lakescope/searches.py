"""Long searches that requests share, and that stop when no request waits for them any more.

Nothing here knows what is searched: DeltaReader passes that in. A request runs in a thread of its own, which
Python cannot stop from outside. Its work therefore has to ask now and then whether it is still wanted.
"""
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import nullcontext
from contextvars import ContextVar
from typing import Any, Generic, Optional, TypeVar

import anyio
import anyio.to_thread

T = TypeVar("T")

# Done when nobody waits for the answer of the request that this thread works on. None outside of a request
_gone: ContextVar[Optional[Future]] = ContextVar("gone", default=None)


class RequestGone(Exception):
    """Nobody waits for the answer any more. Says nothing about the table."""


def check_wanted() -> None:
    """Raise RequestGone if nobody waits for the answer of the current request."""
    gone = _gone.get()
    if gone is not None and gone.done():
        raise RequestGone


async def run_while_wanted(
    work: Callable[[], T], gone: Callable[[], Awaitable[Any]] = anyio.sleep_forever,
    turn: Any = None, limiter: Optional[anyio.CapacityLimiter] = None,
) -> T:
    """Run blocking work in a thread. When gone returns, or the caller is cancelled, the work is told to stop.

    turn is a limiter to wait for before a thread is used, and limiter the one for the thread itself.
    Raises RequestGone if the work was not done because of gone.
    """
    is_gone: Future = Future()
    outcome: Future = Future()  # not raised inside the task group, which would wrap the error

    def run() -> None:
        _gone.set(is_gone)  # only for this call: every call has its own context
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
        async with turn or nullcontext():
            await anyio.to_thread.run_sync(run, limiter=limiter)  # returns when the thread is done, even if cancelled
        tasks.cancel_scope.cancel()
    try:
        if not outcome.done():
            raise RequestGone
        return outcome.result()
    finally:
        del outcome  # see SharedSearch.result


class SharedSearch(Generic[T]):
    """A search in a thread of its own, for the requests that have joined it.

    It gets a function to call before each step. If that returns False, nobody waits any more and the search must
    end. This is decided together with the last request leaving, so a search that has ended without a result is
    never joined, and one that goes on has never lost anything.
    """

    def __init__(self, search: Callable[[Callable[[], bool]], T]):
        self._search: Optional[Callable[[Callable[[], bool]], T]] = search
        self._lock = threading.Lock()
        self._waiting = 1  # the request that makes it
        self._abandoned = False
        self._result: Future = Future()

    def start(self) -> None:
        threading.Thread(target=self._run, name="search", daemon=True).start()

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
