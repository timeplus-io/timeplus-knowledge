"""Time limits for work that waits on the database (#106).

`run_with_deadline` bounds one call. Two clocks, because they mean different
things to the caller: time the call itself takes (TPK_TOOL_TIMEOUT), and time
it spends queued for the shared connection behind other calls (TPK_TOOL_WAIT).
A healthy call must not fail because others are busy.

`HEALTH` remembers that the database stopped answering altogether, so that
calls fail at once instead of each starting a thread that waits for nothing."""

import contextlib
import threading
import time
from contextvars import ContextVar, copy_context

from tpk.config import tool_timeout, tool_wait


class ToolTimeout(TimeoutError):
    """The call itself ran into the time limit. `str()` is written for a model
    that called a tool, `short` for a person."""

    short = "the knowledge graph did not answer in time"

    def __init__(self, limit: float):
        super().__init__(
            f"the call did not finish within the {limit:g}s time limit and was stopped. "
            "Do not repeat it unchanged: narrow it (fewer hops, a repo or kind filter, "
            "a smaller limit) or answer from what you already have.")


class ToolBusy(ToolTimeout):
    """The call never started: others held the connection for too long."""

    short = "the knowledge graph is busy; try again"

    def __init__(self, waited: float):
        TimeoutError.__init__(
            self, f"the knowledge graph is busy: this call waited {waited:g}s for other calls to "
            "finish and was not started. Nothing is wrong with the call itself; try the same "
            "call again.")


class DatabaseStuck(ToolTimeout):
    """The database does not answer at all; nothing was started."""

    short = "the database is not answering; try again in a minute"

    def __init__(self):
        TimeoutError.__init__(
            self, "the database is not answering right now, so nothing was started. Other tools "
            "will fail the same way: do not call more of them, say that the knowledge graph is "
            "temporarily unavailable, and answer from what you already have.")


class DatabaseHealth:
    """Is the database answering at all?

    A call that hits its time limit only raises the suspicion: it may just have
    been slow, which is no reason to turn others away. One background thread
    then runs a trivial query. If that is not answered either,
    `stuck` is set, and the same thread keeps asking until it does."""

    def __init__(self, probe, interval: float = 1.0):
        self.stuck = False
        self._probe, self._interval = probe, interval
        self._lock = threading.Lock()
        self._checking = False

    def suspect(self) -> None:
        with self._lock:
            if self._checking:
                return
            self._checking = True
        threading.Thread(target=self._watch, daemon=True, name="tpk-db-health").start()

    def _watch(self) -> None:
        try:
            while not self._probe():
                self.stuck = True
                time.sleep(self._interval)
        finally:
            with self._lock:
                self.stuck = self._checking = False


def _database_responds() -> bool:
    from tpk import db

    return db.responds()


HEALTH = DatabaseHealth(_database_responds)


class Budget:
    """The two clocks of one call. Only one runs at a time."""

    def __init__(self, limit: float, wait: float):
        self.limit, self.wait = limit, wait
        self._left = {"run": limit, "queue": wait}
        self._clock, self._since = "run", time.monotonic()
        self._queued = False
        self._cond = threading.Condition()
        self._done = False
        self._given_up = False

    def left(self) -> float:
        with self._cond:
            return self._remaining()

    def _remaining(self) -> float:
        return self._left[self._clock] - (time.monotonic() - self._since)

    def _switch(self, queued: bool) -> None:
        with self._cond:
            self._queued = queued
            self._left[self._clock] = self._remaining()
            # wait=0: the caller has one limit for everything.
            self._clock = "queue" if queued and self.wait > 0 else "run"
            self._since = time.monotonic()
            self._cond.notify_all()

    def error(self) -> ToolTimeout:
        if self._queued:
            return ToolBusy(self.wait or self.limit)
        return ToolTimeout(self.limit)

    def check(self) -> float:
        """Seconds left; raises when there are none, or when the caller has
        already been told so."""
        left = self.left()
        if left <= 0 or self._given_up:
            raise self.error()
        return left

    @contextlib.contextmanager
    def hold(self, lock):
        """Hold `lock`, charging the wait for it to the queue clock."""
        self._switch(queued=True)
        while True:
            left = self.check()
            # In slices, to notice a database that got stuck meanwhile.
            got = lock.acquire(timeout=min(left, 0.1))
            if HEALTH.stuck:
                if got:
                    lock.release()
                raise DatabaseStuck()
            if got:
                break
        self._switch(queued=False)
        try:
            yield
        finally:
            lock.release()

    def finish(self) -> None:
        with self._cond:
            self._done = True
            self._cond.notify_all()

    def join(self) -> ToolTimeout | None:
        """Wait for finish(). Returns the error when a clock ran out first."""
        with self._cond:
            while not self._done:
                left = self._remaining()
                if left <= 0:
                    self._given_up = True
                    return self.error()
                self._cond.wait(left)
        return None


# The budget of the call running in this context; None = no limit.
BUDGET: ContextVar[Budget | None] = ContextVar("BUDGET", default=None)


def run_with_deadline(fn, limit: float | None = None, wait: float | None = None):
    """Run a blocking call for at most `limit` seconds, not counting up to
    `wait` seconds queued for the shared connection (defaults: the
    TPK_TOOL_TIMEOUT and TPK_TOOL_WAIT settings; limit 0 = unlimited; wait 0 =
    queueing counts against `limit`). Raises ToolTimeout or a subclass.

    Python cannot interrupt a thread that waits on a socket, so the work runs
    in a daemon thread that is abandoned at the limit. It does not linger: it
    may not start another query on the shared connection, and the clients used
    here have a read timeout just above the limit (db.get_bounded_client; the
    driver may try twice). Contextvars (ROLE_SCOPE) are
    copied into the thread. A nested call shares the outer budget."""
    if BUDGET.get() is not None:
        return fn()
    limit = tool_timeout() if limit is None else limit
    if limit <= 0:
        return fn()
    if HEALTH.stuck:
        raise DatabaseStuck()
    budget = Budget(limit, tool_wait() if wait is None else wait)
    box = {}

    def work():
        BUDGET.set(budget)
        try:
            box["result"] = fn()
        except BaseException as exc:  # re-raised in the caller's thread
            box["error"] = exc
        finally:
            budget.finish()

    threading.Thread(target=copy_context().run, args=(work,), daemon=True, name="tpk-tool").start()
    error = budget.join() or box.get("error")
    if type(error) is ToolTimeout:
        HEALTH.suspect()
    if error is not None:
        raise error
    return box["result"]
