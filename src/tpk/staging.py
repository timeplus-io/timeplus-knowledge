"""One import at a time per corpus, in throwaway streams of its own (#111).

`ImportRun` is a running import. Its row in `kg_imports` is there before its
first staging stream and goes after the last one. So the row says both that an
import is running, in whatever process, and which streams belong to it.

A process can be killed, and then the row stays. No clock can tell: a running
import counts up its `beat` every few seconds, and one whose beat does not change
while somebody watches is dead. Its streams and its row are removed then, by the
next import or by the server when it starts. An engine that is stopped can lose
the row, too: streams without one belong to no import that goes on (`check`).
"""

import logging
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from timeplus_connect.driver.exceptions import DatabaseError

from tpk import db
from tpk.config import Settings
from tpk.sources import SourcesError

logger = logging.getLogger(__name__)

BEAT = 3.0          # seconds between two signs of life
STOP_AFTER = 20.0   # an import that cannot give one for so long stops ...
WATCH = 35.0        # ... before anybody takes it for dead
READABLE = 60.0     # until a row that was written, or deleted, is so for readers


def _now() -> tuple[float, float]:
    # The first stands still while a laptop sleeps, the second can be set.
    return time.monotonic(), time.time()


def _stage(prefix: str, import_id: str) -> str:
    return f"{prefix}imp_{import_id}_"


def _streams(client, prefix: str, stage: str) -> dict[str, str]:
    """{stream: import id} of the staging streams under `prefix`"""
    pattern = re.compile(re.escape(prefix) + stage + r"([0-9a-f]{8})_(?:" + "|".join(db.GRAPH_STREAMS) + ")")
    names = (r[0] for r in client.query(f"SHOW STREAMS FROM {db.database()}").result_rows)
    return {n: m[1] for n in names if (m := pattern.fullmatch(n))}


def _runs(client, prefix: str) -> dict[str, int]:
    """{import id: its last beat}"""
    return dict(client.query(
        f"SELECT import_id, beat FROM {db.latest(db.qualified('kg_imports', prefix))}").result_rows)


def _until(done, what: str) -> None:
    deadline = time.monotonic() + READABLE
    while not done():
        if time.monotonic() > deadline:
            raise SourcesError(f"the engine has not {what} in {READABLE:.0f} seconds. Nothing was changed; try again")
        time.sleep(0.1)


def _forget(client, prefix: str, import_id: str) -> None:
    """The streams first: without the row nobody would know whose they are."""
    db.drop_graph_streams(client, _stage(prefix, import_id))
    db.delete(client, db.qualified("kg_imports", prefix), "import_id = %(i)s", {"i": import_id}, ("import_id",))


def _at_work(client, prefix: str, import_id: str) -> bool:
    """Does the engine still carry out a statement on its streams? It goes on
    with one when the process that sent it is gone."""
    try:
        return bool(client.query(
            "SELECT count() FROM system.processes WHERE position(query, %(s)s) > 0"
            " AND position(query, 'system.processes') = 0",
            parameters={"s": _stage(prefix, import_id)}).result_rows[0][0])
    except Exception:  # noqa: BLE001 -- no right to look
        return False


def clear_dead(client, prefix: str = "") -> set[str]:
    """Remove what killed imports have left. Returns the ids of those that are
    alive, as soon as one is: it takes `WATCH` seconds to be sure of a dead one."""
    stages = set(_streams(client, prefix, "imp_").values())
    seen = _runs(client, prefix)        # after the streams: a new import has its row first
    for i in stages - seen.keys():
        db.drop_graph_streams(client, _stage(prefix, i))
    deadline = time.monotonic() + WATCH
    while seen:
        time.sleep(min(1.0, WATCH / 5))
        now = _runs(client, prefix)
        alive = {i for i, beat in now.items() if seen.get(i) != beat or _at_work(client, prefix, i)}
        if alive:
            return alive
        seen = now                      # one that has ended is not in it any more
        if seen and time.monotonic() > deadline:
            for i in seen:
                _forget(client, prefix, i)
                logger.warning("removed the streams of an import that did not end (%s)", _stage(prefix, i))
            _until(lambda: not seen.keys() & _runs(client, prefix).keys(), "removed what a stopped import has left")
            return set()
    return set()


BUSY = ("another import into this corpus is running, here or in another process. Nothing was changed; "
        "try again when it has ended")


class ImportRun:
    """`with ImportRun(client, prefix) as run:` the only import into the streams
    under `prefix`, with streams of its own under `run.stage`. Raises SourcesError
    when there is another one."""

    def __init__(self, client, prefix: str = ""):
        self._client, self._prefix = client, prefix
        self._id = uuid.uuid4().hex[:8]
        self.stage = _stage(prefix, self._id)
        self._started = datetime.now(timezone.utc)
        self._beat, self._last = 0, _now()
        self._readable = False          # our row: seconds after it was written, on proton
        self._end = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "ImportRun":
        if clear_dead(self._client, self._prefix):
            raise SourcesError(BUSY)
        # Rows become readable in the order they were written. So when this one
        # can be read, an import that has written its own before can be seen; one
        # that comes later sees this one. Of two at the same moment none may start.
        self._last = _now()             # it lives from here: `clear_dead` can take WATCH
        self._write(self._client)
        self._thread = threading.Thread(target=self._keep_alive, daemon=True)
        self._thread.start()
        try:
            _until(lambda: self._id in _runs(self._client, self._prefix), "recorded the import")
            self._readable = True
            if _runs(self._client, self._prefix).keys() - {self._id}:
                raise SourcesError(BUSY)
            db.ensure_graph_streams(self._client, self.stage)
        except BaseException:
            self.__exit__()
            raise
        return self

    def _write(self, client) -> bool:
        now = _now()                    # before, since the answer can take long
        if self._silent(now):
            return False                # too late: do not come back
        self._beat += 1
        client.insert(db.qualified("kg_imports", self._prefix), [[self._id, self._beat, self._started]],
                      column_names=["import_id", "beat", "started_at"])
        self._last = now
        return True

    def _silent(self, now=None) -> bool:
        """Has there been no sign of life for so long that somebody may have
        taken this import for dead?"""
        return max(b - a for a, b in zip(self._last, now or _now())) > STOP_AFTER

    def _keep_alive(self) -> None:
        client = None
        while not self._end.wait(BEAT):
            try:
                # Its own connection: the other one waits for long statements.
                client = client or db.get_client(Settings.from_env(), read_timeout=STOP_AFTER)
                if self._readable and self._id not in _runs(client, self._prefix):
                    return
                if self._end.is_set() or not self._write(client):
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning("import: no sign of life written: %s", str(exc).splitlines()[0] if str(exc) else exc)
                client = None

    def check(self) -> None:
        """Before each change. This import may have been stopped for a while (a
        laptop that was closed) and taken for dead."""
        if self._silent() or self._id not in _runs(self._client, self._prefix):
            raise SourcesError("this import was interrupted for too long, and another one may have started since. "
                               "The entries may not be complete; run the same import again")

    def __exit__(self, *_exc) -> None:
        self._end.set()
        try:
            if self._thread is not None:
                self._thread.join(timeout=STOP_AFTER)
            try:
                _forget(self._client, self._prefix, self._id)
            except DatabaseError:
                # After Ctrl-C the engine still works for the interrupted
                # statement, and refuses others in the same session.
                self._client = db.get_client(Settings.from_env())
                _forget(self._client, self._prefix, self._id)
            # So that the next one does not find an import that has ended.
            _until(lambda: self._id not in _runs(self._client, self._prefix), "removed the record of the import")
        except Exception as exc:  # noqa: BLE001 -- never in place of the reason the import ended for
            logger.warning("the streams %s* of this import could not be removed (%s). The next import, or the "
                           "next start of the server, removes them", self.stage, type(exc).__name__)


def tidy_up(prefix: str = "") -> None:
    """For the start of the server."""
    try:
        client = db.get_client(Settings.from_env())
        clear_dead(client, prefix)
        # Versions before `kg_imports` say nothing about whether they still run.
        if left := sorted(_streams(client, prefix, "imp")):
            logger.warning("streams of an import by an older version: %s. If no such import is running, remove "
                           "them with DROP STREAM", ", ".join(f"{db.database()}.{n}" for n in left))
    except Exception as exc:  # noqa: BLE001
        logger.warning("could not look for what stopped imports have left: %s", exc)


def tidy_up_in_background(prefix: str = "") -> None:
    threading.Thread(target=tidy_up, args=(prefix,), daemon=True).start()
