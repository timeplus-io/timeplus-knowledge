"""An import that ends early, two at the same time, and runs that were made with
the clock ahead (#111)."""

import logging
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from timeplus_connect.driver.exceptions import DatabaseError, OperationalError

from conftest import requires_timeplus
from test_graph_state import KEY, r  # noqa: F401  (fixture)
from test_import_guards import _all, _graph, _quick_signs_of_life, _rows, _unchanged, target  # noqa: F401  (fixtures)
from test_source_transfer import _until, w  # noqa: F401  (fixture)
from test_sources_api import cli  # noqa: F401  (fixture)
from tpk import db, ingest, staging, transfer
from tpk.config import Settings
from tpk.model import EDGE_COLUMNS, NODE_COLUMNS, Edge, Node, edge_rows, node_rows
from tpk.sources import SourcesError

pytestmark = requires_timeplus


def _client():
    return db.get_client(Settings.from_env())


def _streams(w, prefix):  # noqa: F811
    return sorted(x for x, in w.client.query("SHOW STREAMS").result_rows if x.startswith(f"{prefix}imp"))


def _same_graph(w, a, b):  # noqa: F811
    return all(_rows(w, a, s) == _rows(w, b, s) for s in ("kg_nodes", "kg_edges"))


# -- an import that ends early -----------------------------------------------

@pytest.mark.parametrize("stream", ["kg_nodes", "kg_edges"])
@pytest.mark.parametrize("kw", [{"replace": True}, {"entries": [KEY], "replace": True}])
def test_the_streams_take_rows_wherever_the_wait_for_a_delete_ends(w, target, stream, kw):  # noqa: F811
    out, _ = w.export(include_sources=False)
    real, name = transfer._wait_until, f"deleted the old rows of {stream}"
    for i, (after, exc) in enumerate([(0, KeyboardInterrupt()), (0.05, OperationalError("no answer")),
                                      (0.1, SourcesError("too long")), (0.15, KeyboardInterrupt()),
                                      (0.2, DatabaseError("failed")), (0.3, KeyboardInterrupt()),
                                      (0.6, SystemExit())]):
        def ends(client, query, params, what, **k):
            if what == name:
                time.sleep(after)
                raise exc
            return real(client, query, params, what, **k)
        w.mp.setattr(transfer, "_wait_until", ends)
        with pytest.raises((type(exc), SourcesError)):
            w.imported(out, **kw)
        w.mp.setattr(transfer, "_wait_until", real)
        assert not _streams(w, target)
        # Rows of any entry, written now, can be read (and are the old rows of the next round).
        _graph(w, target, KEY, [f"docs_old{i}", f"docs_older{i}"])
        assert _until(lambda: f"docs_old{i}" in str(_rows(w, target, "kg_edges")))
    time.sleep(1)       # the last DELETE has been carried out, and took no new row
    ids = {x[0] for x in _rows(w, target, "kg_nodes")}
    assert ids >= {x[0] for x in _rows(w, w.prefix, "kg_nodes") if x[1] == KEY}
    assert KEY in ingest.unfinished(w.client, target)
    w.imported(out, **kw)
    assert KEY not in ingest.unfinished(w.client, target)
    if "entries" not in kw:
        assert _until(lambda: _same_graph(w, target, w.prefix))
    assert "docs_old" not in str(_rows(w, target, "kg_nodes"))


def test_a_delete_reads_no_other_stream(w, target):  # noqa: F811
    """The engine carries it out later, and again after a restart."""
    if db.db_backend() == "proton":
        pytest.skip("no DELETE")
    seen = []

    class Client:
        def __getattr__(self, name):
            return getattr(w.client, name)

        def command(self, sql, *a, **k):
            seen.append(sql)
            return w.client.command(sql, *a, **k)
    w.here("importer")
    for kw in ({}, {"replace": True}, {"entries": [KEY], "replace": True}):
        out, _ = w.export(f"b{len(kw)}", include_sources=False)
        transfer.import_bundle(Client(), out, prefix=target, **kw)
    deletes = [s for s in seen if s.startswith("DELETE") and "kg_imports" not in s]
    assert len(deletes) == 6        # nodes and edges twice; the entry that goes, and its state
    assert not [s for s in deletes if "SELECT" in s or "imp" in s.replace(target, "")]


KILLED = """
import signal, sys, time
from tpk import db, staging, transfer
from tpk.config import Settings
staging.BEAT = 0.3
signal.signal(signal.SIGINT, signal.default_int_handler)    # a shell can have it ignored
def wait(client, query, params, what, **k):
    if what.startswith(sys.argv[3]):
        print("here", flush=True)
        time.sleep(600)
transfer._wait_until = wait
transfer.import_bundle(db.get_client(Settings.from_env()), sys.argv[1], prefix=sys.argv[2], replace=True)
"""


@pytest.mark.parametrize("at", ["stored the new rows of kg_edges", "deleted the old rows of kg_nodes"])
def test_the_next_import_removes_what_a_killed_one_has_left(w, target, at, caplog):  # noqa: F811
    out, _ = w.export(include_sources=False)
    w.here("importer")
    src = Path(staging.__file__).parents[1]
    proc = subprocess.Popen([sys.executable, "-c", KILLED, str(out), target, at], stdout=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": str(src)})
    try:
        assert proc.stdout.readline() == "here\n"
        left = _streams(w, target)
        assert len(left) == 4
        # While it lives, nobody else gets in or removes its streams.
        for _ in range(2):
            with pytest.raises(SourcesError, match="another import"):
                w.imported(out, replace=True)
        assert _streams(w, target) == left
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait()
    if db.db_backend() == "proton":
        time.sleep(4)           # until its last sign of life can be read
    with caplog.at_level(logging.WARNING):
        w.imported(out, replace=True)
    assert "did not end" in caplog.text
    assert not _streams(w, target) and not staging._runs(w.client, target)
    assert _until(lambda: _same_graph(w, target, w.prefix))


def test_an_import_stopped_with_ctrl_c_removes_its_streams(w, target):  # noqa: F811
    """Also in the middle of a statement, for which the engine goes on working."""
    script = KILLED.replace("time.sleep(600)", "client.query(\"SELECT sleep_each_row(1) FROM numbers(15) \"\n"
                            "                     \"SETTINGS max_block_size = 1\")")
    out, _ = w.export(include_sources=False)
    w.here("importer")
    proc = subprocess.Popen([sys.executable, "-c", script, str(out), target, "deleted the old rows of kg_nodes"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env={**os.environ, "PYTHONPATH": str(Path(staging.__file__).parents[1])})
    assert proc.stdout.readline() == "here\n" and len(_streams(w, target)) == 4
    time.sleep(1)
    proc.send_signal(signal.SIGINT)
    assert "KeyboardInterrupt" in proc.communicate(timeout=30)[1]
    assert not _streams(w, target) and _until(lambda: not staging._runs(w.client, target))
    w.imported(out, replace=True)


def test_the_server_removes_it_when_it_starts(w, target, caplog):  # noqa: F811
    w.client.insert(f"{target}kg_imports", [["deadbeef", 7, datetime.now(timezone.utc)]],
                    column_names=["import_id", "beat", "started_at"])
    db.ensure_graph_streams(w.client, staging._stage(target, "deadbeef"))
    # The engine can lose the row when it is stopped.
    db.ensure_graph_streams(w.client, staging._stage(target, "0badf00d"))
    # One of an older version, which may run: it has no row at any time.
    db.ensure_graph_streams(w.client, f"{target}impcafecafe_")
    assert _until(lambda: staging._runs(w.client, target))
    with caplog.at_level(logging.WARNING):
        staging.tidy_up(target)
    assert _streams(w, target) == [f"{target}impcafecafe_{s}" for s in sorted(db.GRAPH_STREAMS)]
    assert f"{target}impcafecafe_kg_nodes" in caplog.text and "DROP STREAM" in caplog.text
    db.drop_graph_streams(w.client, f"{target}impcafecafe_")
    # Streams that only look alike are not touched or named.
    db.ensure_graph_streams(w.client, f"{target}imports_")
    caplog.clear()
    staging.tidy_up(target)
    assert not caplog.text and len(_streams(w, target)) == 4
    db.drop_graph_streams(w.client, f"{target}imports_")


def test_the_server_starts_without_an_engine(monkeypatch, caplog):
    monkeypatch.setenv("TIMEPLUS_PORT", "1")
    with caplog.at_level(logging.WARNING):
        staging.tidy_up("x_")
    assert "could not look" in caplog.text


def test_an_import_the_engine_still_works_for_is_not_dead(w, target):  # noqa: F811
    w.client.insert(f"{target}kg_imports", [["deadbeef", 7, datetime.now(timezone.utc)]],
                    column_names=["import_id", "beat", "started_at"])
    assert _until(lambda: staging._runs(w.client, target))
    name = f"{staging._stage(target, 'deadbeef')}kg_nodes"
    db.ensure_graph_streams(w.client, staging._stage(target, "deadbeef"))
    other = _client()
    busy = threading.Thread(target=lambda: other.query(
        f"SELECT sleep_each_row(0.5) FROM numbers(12) WHERE '{name}' != '' SETTINGS max_block_size = 1"))
    busy.start()
    assert _until(lambda: staging._at_work(w.client, target, "deadbeef"))
    assert staging.clear_dead(w.client, target) == {"deadbeef"}
    busy.join()
    assert staging.clear_dead(w.client, target) == set() and not _streams(w, target)


# -- one at a time -----------------------------------------------------------

def test_a_second_import_is_refused_while_one_runs(w, target):  # noqa: F811
    out, _ = w.export(include_sources=False)
    before = _all(w)
    with staging.ImportRun(_client(), target) as run:
        run.check()
        for kw in ({}, {"replace": True}, {"entries": [KEY]}):
            with pytest.raises(SourcesError, match="another import into this corpus is running"):
                w.imported(out, **kw)
        time.sleep(3 * staging.BEAT)
        run.check()
        assert set(staging._runs(w.client, target)) == {run._id} and len(_streams(w, target)) == 4
        assert _all(w) == before
        # Another corpus in the same database has nothing to do with it.
        with staging.ImportRun(_client(), w.prefix):
            pass
    assert not _streams(w, target)
    w.imported(out, replace=True)
    assert _until(lambda: _same_graph(w, target, w.prefix))


def test_two_whole_replaces_at_once_leave_one_whole_corpus(w, target):  # noqa: F811
    outs = [w.export("both", include_sources=False)[0], w.export("one", entries=["code@v1"], include_sources=False)[0]]
    w.here("importer")
    keys = [["code@v1", KEY], ["code@v1"]]
    now = ["docs@v1", "own@v1"]
    for _ in range(3):
        start, got = threading.Barrier(2), {}

        def run(i):
            client = _client()
            start.wait()
            try:
                transfer.import_bundle(client, outs[i], prefix=target, replace=True)
                got[i] = "ok"
            except SourcesError as exc:
                got[i] = str(exc)
        threads = [threading.Thread(target=run, args=(i,)) for i in (0, 1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        done = [i for i in (0, 1) if got[i] == "ok"]
        assert all("another import" in v for i, v in got.items() if i not in done), got
        # One after the other is fine too.
        possible = [keys[i] for i in done] or [now]
        assert _until(lambda: sorted(w.entries(target)) in possible), (got, sorted(w.entries(target)))
        now = sorted(w.entries(target))
        assert _until(lambda: {x[1] for x in _rows(w, target, "kg_nodes")} == set(now)), got
        assert not ingest.unfinished(w.client, target) and not _streams(w, target)


@pytest.mark.parametrize("clock", [0, 1])
def test_an_import_that_was_stopped_for_a_while_changes_nothing_more(w, target, clock):  # noqa: F811
    """A laptop that was closed. One of its clocks stands still. Its record may
    still be there: another import removes that last."""
    out, _ = w.export(include_sources=False)
    real, before, seen = transfer._import, _all(w), []

    def closed(client, src, manifest, prefix, replace, selected, section, run):
        time.sleep(2 * staging.BEAT)
        long_ago = tuple(t - (staging.STOP_AFTER + 1) * (i == clock) for i, t in enumerate(run._last))
        for _ in range(20):                 # a last sign of life can be under way
            run._last = long_ago
            time.sleep(0.1)
        time.sleep(2)
        seen.append(staging._runs(w.client, target)[run._id])
        time.sleep(4 * staging.BEAT + 2)
        seen.append(staging._runs(w.client, target)[run._id])
        return real(client, src, manifest, prefix, replace, selected, section, run)
    w.mp.setattr(transfer, "_import", closed)
    with pytest.raises(SourcesError, match="interrupted for too long"):
        w.imported(out, replace=True)
    assert seen and seen[0] == seen[1] and _all(w) == before    # no sign of life any more
    assert not staging._runs(w.client, target) and not _streams(w, target)


@pytest.mark.parametrize("later", [(0, 0), (100, 0), (0, 100)])
def test_either_clock_shows_that_an_import_was_stopped(monkeypatch, later):
    """One stands still while a laptop sleeps, the other can be set."""
    now = [1000, 5000]
    monkeypatch.setattr(staging, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[1]))
    run = staging.ImportRun(None, "")
    now[:] = [a + b for a, b in zip(now, later)]
    assert run._silent() is any(later)


@pytest.mark.parametrize("where", ["_runs", "insert"])
def test_an_import_does_not_come_back_wherever_it_was_stopped(monkeypatch, where):
    """In the middle of a sign of life."""
    now, sent = [1000, 5000], []

    def stopped(at):
        now[0] += (staging.STOP_AFTER + 1) * (at == where)
    client = SimpleNamespace(insert=lambda *a, **k: (sent.append(a), stopped("insert")))
    monkeypatch.setattr(staging, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[1]))
    monkeypatch.setattr(db, "get_client", lambda *a, **k: client)
    run = staging.ImportRun(client, "")
    run._readable = True
    monkeypatch.setattr(staging, "_runs", lambda *a: (stopped("_runs"), {run._id: 1})[1])
    beats = threading.Thread(target=run._keep_alive, daemon=True)
    beats.start()
    beats.join(10)
    alive = beats.is_alive()
    run._end.set()
    assert not alive and len(sent) == (where == "insert")
    with pytest.raises(SourcesError, match="interrupted for too long"):
        run.check()


@pytest.mark.parametrize("where", ["", "insert"])
def test_an_import_starts_after_it_has_watched_a_dead_one(monkeypatch, where):
    """That takes longer than an import may be silent. One that is stopped while
    it records itself does not go on."""
    now, rows = [1000, 5000], {}

    def insert(_stream, values, column_names):
        rows[values[0][0]] = values[0][1]
        now[0] += (staging.STOP_AFTER + 1) * (where == "insert")

    def watch(*a):
        now[:] = [t + staging.WATCH for t in now]
        return set()
    client = SimpleNamespace(insert=insert)
    monkeypatch.setattr(staging, "time", SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[1], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    monkeypatch.setattr(staging, "BEAT", 600)
    monkeypatch.setattr(staging, "clear_dead", watch)
    monkeypatch.setattr(staging, "_runs", lambda *a: dict(rows))
    monkeypatch.setattr(staging, "_forget", lambda *a: rows.clear())
    monkeypatch.setattr(db, "ensure_graph_streams", lambda *a: None)
    with staging.ImportRun(client, "") as run:
        assert list(rows) == [run._id]
        if where:
            with pytest.raises(SourcesError, match="interrupted for too long"):
                run.check()
        else:
            run.check()


def test_an_import_that_was_stopped_at_its_end_does_not_say_that_it_is_complete(w, target):  # noqa: F811
    out, _ = w.export(include_sources=False)
    real = transfer._switch

    def closed(client, manifest, run, *a):
        loaded = real(client, manifest, run, *a)
        run._end.set()
        run._thread.join()
        run._last = tuple(t - staging.STOP_AFTER - 1 for t in run._last)
        return loaded
    with w.mp.context() as mp:
        mp.setattr(transfer, "_switch", closed)
        with pytest.raises(SourcesError, match="interrupted for too long"):
            w.imported(out, replace=True)
    assert ingest.unfinished(w.client, target)
    w.imported(out, replace=True)
    assert _until(lambda: not ingest.unfinished(w.client, target) & w.entries(target).keys())


def test_an_import_whose_record_is_gone_changes_nothing_more(w, target):  # noqa: F811
    out, _ = w.export(include_sources=False)
    real, before = transfer._checked_entries, _all(w)

    def gone(*a):
        [run] = staging._runs(w.client, target)
        for _ in range(10):         # a sign of life can be under way, and brings it back
            db.delete(w.client, f"{target}kg_imports", "import_id = %(i)s", {"i": run}, ("import_id",))
            assert _until(lambda: not staging._runs(w.client, target))
            time.sleep(4 * staging.BEAT + 1)
            if not staging._runs(w.client, target):
                return real(*a)
        raise AssertionError("it goes on with signs of life")
    if db.db_backend() == "proton":
        pytest.skip("a row that is written before the deletion can be read comes back")
    w.mp.setattr(transfer, "_checked_entries", gone)
    with pytest.raises(SourcesError, match="interrupted for too long"):
        w.imported(out, replace=True)
    assert _all(w) == before


# -- the engine is gone ------------------------------------------------------

def test_the_first_reason_is_told_when_the_engine_goes(w, target):  # noqa: F811
    out, _ = w.export(include_sources=False)
    before = _all(w)

    class Gone:
        down = False

        def __getattr__(self, name):
            if self.down:
                raise OperationalError("connection refused")
            return getattr(w.client, name)

        def raw_insert(self, **k):
            self.down = True
            raise OperationalError("the reason it went")
    w.here("importer")
    with pytest.raises(SourcesError, match="does not answer: the reason it went.*the same import"):
        transfer.import_bundle(Gone(), out, prefix=target, replace=True)
    assert _all(w) == before


def test_the_command_line_says_that_there_is_no_engine(cli, w, monkeypatch):  # noqa: F811
    out, _ = w.export(include_sources=False)
    monkeypatch.setenv("TIMEPLUS_PORT", "1")
    text = cli("import", str(out), code=1)
    assert text.count("import failed") == 1 and "Traceback" not in text


# -- a run that was made with the clock ahead --------------------------------

AHEAD = timedelta(days=30)


def _ahead(w, prefix, sha, log=True, state=True):  # noqa: F811
    """What a run of KEY leaves whose clock was 30 days ahead: a run of 0.0.9 no
    state, a run whose log is gone (it is made anew by an import) only that."""
    at = datetime.now(timezone.utc) + AHEAD
    w.client.insert(f"{prefix}kg_nodes", node_rows(
        [Node(i, KEY, "function", "ahead", i, "a.py", 1, 1, "", "c", "public") for i in ("docs1", "docs_ahead")], at),
        column_names=NODE_COLUMNS)
    w.client.insert(f"{prefix}kg_edges", edge_rows([Edge("docs1", "docs_ahead", "calls", "EXTRACTED", KEY)], at),
                    column_names=EDGE_COLUMNS)
    if log:
        w.client.insert(f"{prefix}kg_ingest_log",
                        [[KEY, "ahead", 2, 1, "", "started", at], [KEY, "ahead", 2, 1, f"{sha} (v1)", "ok", at]],
                        column_names=["repo", "run_id", "nodes", "edges", "git_sha", "status", "_tp_time"])
    if state:
        w.client.insert(f"{prefix}kg_graph_state", [[KEY, "ok", sha if len(sha) == 40 else "", "ahead", at, at]],
                        column_names=["entry_key", "status", "commit", "run_id", "updated_at", "_tp_time"])
    assert _until(lambda: "docs_ahead" in str(_rows(w, prefix, "kg_nodes"))
                  and (not log or "ahead" in str(_rows(w, prefix, "kg_ingest_log")))
                  and (not state or ingest._state_rows(w.client, prefix).get(KEY, ("",) * 3)[2] == "ahead"))


@pytest.mark.parametrize("left", [{}, {"log": False}, {"state": False}])
@pytest.mark.parametrize("sha", ["d" * 40, "unknown"], ids=["known", "unknown"])
def test_a_reindex_counts_after_a_run_with_the_clock_ahead(r, sha, left):  # noqa: F811
    _ahead(r, r.prefix, sha, **left)
    for text in ("two\n", "three\n"):       # also the one after it
        new = r.push(text)
        assert r.ingest().status == "ok"
        assert _until(lambda: KEY not in ingest.unfinished(r.client, r.prefix))
        assert ingest.graph_commits(r.client, r.prefix)[KEY] == new
        assert _until(lambda: {x[0] for x in _rows(r, r.prefix, "kg_nodes") if x[1] == KEY} == {"docs1"})
        assert _until(lambda: KEY not in str(_rows(r, r.prefix, "kg_edges")))
        assert r.fetch().commit == new and r.guide() == text
    # One that fails or is stopped is seen as such, too.
    ingest.mark_writing(r.client, r.prefix, [KEY], "stopped")
    assert KEY in ingest.unfinished(r.client, r.prefix)


@pytest.mark.parametrize("kw", [{"replace": True}, {"entries": [KEY], "replace": True}])
def test_an_import_counts_after_a_run_with_the_clock_ahead(w, target, kw):  # noqa: F811
    _ahead(w, target, "d" * 40)
    out, _ = w.export()
    w.imported(out, **kw)
    assert ingest.graph_commits(w.client, target)[KEY] == w.shas[KEY]
    assert _until(lambda: "ahead" not in str(_rows(w, target, "kg_nodes") + _rows(w, target, "kg_edges")))
    assert "8123" in w.kg().read_source(KEY, "guide.md", 1, 5)


def test_a_bundle_with_the_clock_ahead_can_be_replaced(w, target):  # noqa: F811
    _ahead(w, w.prefix, w.shas[KEY])
    first, _ = w.export("first", include_sources=False)
    w.imported(first, replace=True)
    assert _until(lambda: "docs_ahead" in str(_rows(w, target, "kg_nodes")))
    [(last,)] = w.client.query(f"SELECT max(updated_at) FROM table({target}kg_nodes)").result_rows
    assert last.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc) + timedelta(days=1)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_of_two_runs_at_once_the_later_one_stays(w, monkeypatch, order):  # noqa: F811
    """Their DELETEs come in any order: neither takes the rows of both."""
    real, held, turn = db.delete, ([], []), [0]
    monkeypatch.setattr(db, "delete", lambda *a: held[turn[0]].append(a))
    for i in (0, 1):
        turn[0] = i
        ingest.upsert_graph(w.client, w.prefix, [
            Node(n, KEY, "function", f"run{i}", n, "a.py", 1, 1, "", "c", "public") for n in ("same", f"own{i}")
        ], [], datetime.now(timezone.utc) - timedelta(seconds=i), {KEY})
        assert _until(lambda: {("same", KEY, f"run{i}", ""), (f"own{i}", KEY, f"run{i}", "")}
                      <= set(_rows(w, w.prefix, "kg_nodes")))
    monkeypatch.setattr(db, "delete", real)
    for i in order:
        for a in held[i]:
            real(*a)
    assert _until(lambda: {x for x in _rows(w, w.prefix, "kg_nodes") if x[1] == KEY}
                  == {("same", KEY, "run1", ""), ("own1", KEY, "run1", "")})
