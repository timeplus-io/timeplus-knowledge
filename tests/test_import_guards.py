"""What an import loads and what it leaves alone, one folder per entry, and
which commit a graph is from when another version wrote it."""

import logging
from datetime import datetime, timedelta, timezone
from threading import Timer

import pytest

from conftest import requires_timeplus
from source_helpers import make_repo
from test_api import _client, _eventually, admin_hdr  # noqa: F401  (fixture)
from test_graph_state import KEY, r  # noqa: F401  (fixture)
from test_source_transfer import (  # noqa: F401  (fixture)
    PRIV, PUB, SLASH, UNDER, _edit, _old_transfer, _until, w,
)
from test_sources_api import _job, api, cli  # noqa: F401  (fixture)
from tpk import corpus, db, ingest, sources, staging, transfer
from tpk.config import RepoConfig, Settings, entry_key, managed_repo_path
from tpk.model import EDGE_COLUMNS, NODE_COLUMNS, Edge, Node, edge_rows, node_rows
from tpk.sources import SourcesError
from tpk.tools import SourceUnavailable
from tpk.transfer import BadBundle, ExportChanged

pytestmark = requires_timeplus

STREAMS = {"kg_nodes": "id, repo, name, summary", "kg_edges": "src, dst, rel, repo, confidence",
           "kg_repos": "name, ref, visibility, description", "kg_ingest_log": "repo, run_id, git_sha, status"}


@pytest.fixture(autouse=True)
def _quick_signs_of_life(monkeypatch):
    # In the order of the real ones.
    assert staging.BEAT < staging.STOP_AFTER < staging.WATCH
    for name, seconds in (("BEAT", 0.3), ("STOP_AFTER", 4.0), ("WATCH", 6.0)):
        monkeypatch.setattr(staging, name, seconds)


def _rows(w, prefix, stream):  # noqa: F811
    name = db.qualified(stream, prefix)
    return sorted(w.client.query(
        f"SELECT {STREAMS[stream]} FROM {f'table({name})' if stream == 'kg_ingest_log' else db.latest(name)}"
    ).result_rows)


def _all(w, prefix=None):  # noqa: F811
    out = {s: _rows(w, prefix or w.new_prefix, s) for s in STREAMS}
    out["state"] = sorted(ingest._states(w.client, prefix or w.new_prefix).items())
    return out


def _graph(w, prefix, key, ids, summary="mine", edges=True):  # noqa: F811
    """A graph for `key`, made of these node ids and an edge from the first to the last."""
    now = datetime.now(timezone.utc)
    w.client.insert(f"{prefix}kg_nodes", node_rows(
        [Node(i, key, "function", i, i, "a.py", 1, 1, summary, "c", "internal") for i in ids], now),
        column_names=NODE_COLUMNS)
    if edges:
        w.client.insert(f"{prefix}kg_edges", edge_rows([Edge(ids[0], ids[-1], "calls", "EXTRACTED", key)], now),
                        column_names=EDGE_COLUMNS)
    assert _until(lambda: {i for i, repo, *_ in _rows(w, prefix, "kg_nodes") if repo == key} >= set(ids))


@pytest.fixture()
def target(w):  # noqa: F811
    """A deployment with entries of its own: `docs@v1`, which the bundle also
    has, and `own@v1`, which is private and only here."""
    p = w.new_prefix
    db.ensure_schema(w.client, p)
    for cfg in (PUB, RepoConfig(name="own", github="o/own", ref="v1", visibility="internal")):
        corpus.upsert_entry(w.client, cfg, prefix=p)
    _graph(w, p, "docs@v1", ["docs1", "docs_old"], "before")
    _graph(w, p, "own@v1", ["own1", "own2"])
    w.log(RepoConfig(name="own", ref="v1"), "e" * 40, prefix=p)
    assert _until(lambda: len(w.entries(p)) == 2 and len(_rows(w, p, "kg_edges")) == 2
                  and _rows(w, p, "kg_ingest_log"))
    return p


def _unchanged(w, src, why, exc=BadBundle, **kw):  # noqa: F811
    before = _all(w)
    with pytest.raises(exc, match=why) as got:
        w.imported(src, **kw)
    assert _all(w) == before
    assert not [x for x, in w.client.query("SHOW STREAMS").result_rows if x.startswith(f"{w.new_prefix}imp")]
    return str(got.value)


# -- a damaged file ----------------------------------------------------------

WAYS = [{}, {"replace": True}, {"entries": [KEY], "replace": True}]


@pytest.mark.parametrize("stream", list(STREAMS))
@pytest.mark.parametrize("fmt", ["Parquet", "Native"])
def test_a_damaged_file_changes_nothing(w, target, stream, fmt):  # noqa: F811
    out = w.tmp / "b"
    manifest = transfer.export_bundle(w.client, out, prefix=w.prefix, fmt=fmt)
    f = out / manifest["streams"][stream]["file"]
    whole = f.read_bytes()
    for damaged in (whole[:len(whole) // 2], b"", b"x" * 400):
        f.write_bytes(damaged)
        _unchanged(w, out, f.name, replace=True)
    for kw in WAYS:
        _unchanged(w, out, f.name, **kw)
    f.write_bytes(whole)
    w.imported(out, replace=True)
    assert _until(lambda: _rows(w, target, "kg_nodes") == _rows(w, w.prefix, "kg_nodes"))


@pytest.mark.parametrize("more", [1, -1])
def test_a_file_with_other_rows_than_announced_changes_nothing(w, target, more, monkeypatch):  # noqa: F811
    """One more or less is also what an entry that was written during an export
    of 0.0.9 leaves behind: exporting again helps."""
    real = transfer._wait_rows
    monkeypatch.setattr(transfer, "_wait_rows", lambda *a: real(*a, timeout=3))
    out, _ = w.export(include_sources=False)
    for stream in STREAMS:
        _edit(out, lambda m: m["streams"][stream].update(rows=m["streams"][stream]["rows"] + more))
        assert "Export the bundle again" in _unchanged(w, out, "says", replace=True)
        _edit(out, lambda m: m["streams"][stream].update(rows=m["streams"][stream]["rows"] - more))
    w.imported(out, replace=True)


def test_all_rows_of_a_file_are_seen_by_the_checks(w, target):  # noqa: F811
    """The number in the manifest does not decide how long to wait for them."""
    out, _ = w.export(include_sources=False)
    held = {s: i["rows"] for s, i in transfer.load_manifest(out)["streams"].items()}
    _edit(out, lambda m: [i.update(rows=0) for i in m["streams"].values()])
    real, waited = transfer._wait_rows, {}

    def wait(client, stream, prefix, want, **k):
        waited[stream] = want
        return real(client, stream, prefix, want, **k)
    w.mp.setattr(transfer, "_wait_rows", wait)
    for stream in STREAMS:
        _unchanged(w, out, f"{stream}.native does not fit")
        assert waited[stream] == held[stream] > 0
        _edit(out, lambda m: m["streams"][stream].update(rows=held[stream]))


@pytest.mark.parametrize("kw", WAYS)
def test_the_graph_is_there_at_every_step_of_the_switch(w, target, kw):  # noqa: F811
    """The engine can fail after any statement: the old rows go only when the
    new ones are in, and the entry says it is not complete."""
    out, _ = w.export(include_sources=False)
    n = 0
    while True:
        calls = []

        class Failing:
            def __getattr__(self, name):
                return getattr(w.client, name)

            def _step(self, real, table, *a, **k):
                if f"default.{w.new_prefix}kg_" in str(table) and "kg_imports" not in str(table) \
                        and f"{w.new_prefix}imp" not in str(table).split("SELECT")[0]:
                    if len(calls) == n:
                        raise RuntimeError("the engine is gone")
                    calls.append(str(table)[:60])
                return real(table, *a, **k)

            def command(self, sql, *a, **k):
                if sql.lstrip().startswith(("CREATE", "ALTER")):
                    return w.client.command(sql, *a, **k)
                return self._step(w.client.command, sql, *a, **k)

            def insert(self, table, *a, **k):
                return self._step(w.client.insert, table, *a, **k)
        w.here("importer")
        try:
            transfer.import_bundle(Failing(), out, prefix=target, **kw)
            break
        except RuntimeError as exc:
            assert "the engine is gone" in str(exc)
        n += 1
        ids = {i for i, repo, *_ in _rows(w, target, "kg_nodes") if repo == KEY}
        assert "docs1" in ids and _rows(w, target, "kg_edges"), n
        assert KEY in w.entries(target)
        # from the first change on
        changed = not {"docs1", "docs_old"} == ids
        assert not changed or KEY in ingest.unfinished(w.client, target)
    assert n > 4        # it did fail at each of them
    assert _until(lambda: KEY not in ingest.unfinished(w.client, target))
    if kw.get("replace"):
        assert _until(lambda: "docs_old" not in {x[0] for x in _rows(w, target, "kg_nodes")})
    assert ("own@v1" in w.entries(target)) == (kw != {"replace": True})


@pytest.mark.parametrize("kw", WAYS)
def test_each_step_of_the_switch_waits_for_the_one_before(w, target, kw, monkeypatch):  # noqa: F811
    """New rows can be read, and a DELETE is carried out, a moment after the
    engine has answered. A long moment, here."""
    monkeypatch.setenv("TPK_DB_BACKEND", "timeplusd")
    out, _ = w.export(include_sources=False)
    new = {x[0] for x in _rows(w, w.prefix, "kg_nodes") if "entries" not in kw or x[1] == KEY}
    other, late, at_delete, at_end = db.get_client(Settings.from_env()), [], [], []

    def ids():
        return {x[0] for x in _rows(w, target, "kg_nodes")}

    class Slow:
        def __getattr__(self, name):
            return getattr(w.client, name)

        def command(self, sql, *a, **k):
            if sql.startswith("DELETE"):
                at_delete.append(ids())
            if sql.startswith((f"INSERT INTO {db.qualified('kg_nodes', target)} ",
                               f"DELETE FROM {db.qualified('kg_nodes', target)} ")):
                late.append(Timer(1.5, other.command, (sql, *a), k))
                return late[-1].start()
            return w.client.command(sql, *a, **k)
    real = db.drop_graph_streams

    def drop(*a, **k):
        at_end.append(ids())
        return real(*a, **k)
    monkeypatch.setattr(db, "drop_graph_streams", drop)
    w.here("importer")
    transfer.import_bundle(Slow(), out, prefix=target, **kw)
    for t in late:
        t.join()
    assert at_end[0] >= new and all(x >= new for x in at_delete)
    assert len(late) == (2 if kw else 1)
    if kw:
        assert at_end[0] - new == ({"own1", "own2"} if "entries" in kw else set())


def test_an_engine_that_does_not_delete_leaves_the_entries_incomplete(w, target, monkeypatch):  # noqa: F811
    out, _ = w.export(include_sources=False)
    real, delete = transfer._wait_until, db.delete
    monkeypatch.setattr(transfer, "_wait_until", lambda *a: real(*a, timeout=2))
    with monkeypatch.context() as mp:
        mp.setattr(db, "delete", lambda c, stream, *a: None if "kg_nodes" in stream else delete(c, stream, *a))
        with pytest.raises(SourcesError, match="run the same import again"):
            w.imported(out, replace=True)
    assert KEY in ingest.unfinished(w.client, target)
    monkeypatch.setattr(transfer, "_wait_until", real)
    w.imported(out, replace=True)
    assert not ingest.unfinished(w.client, target)
    assert "docs_old" not in str(_rows(w, target, "kg_nodes"))


def test_whole_replace_leaves_exactly_the_bundle(w, target):  # noqa: F811
    out, _ = w.export(include_sources=False)
    w.imported(out, replace=True)
    for stream in STREAMS:
        assert _until(lambda: _rows(w, target, stream) == _rows(w, w.prefix, stream)), stream


# -- rows of entries the registry does not list ------------------------------

def _unregister(w, cfg):  # noqa: F811
    """As "Delete" does without "also delete indexed data"."""
    assert corpus.delete_entry(w.client, cfg.name, cfg.ref, prefix=w.prefix)
    assert _until(lambda: entry_key(cfg) not in w.entries())


def _whole_dump(w, name="dump"):  # noqa: F811
    """A bundle with every row there is, as versions up to 0.0.9 write it."""
    out = w.tmp / name
    _old_transfer(w.tmp).export_bundle(w.client, out, prefix=w.prefix, fmt="Native")
    return out


def test_a_whole_export_holds_registered_entries_only(w):  # noqa: F811
    _unregister(w, PRIV)
    out, manifest = w.export()
    assert manifest["entries"] == [KEY] and not manifest["partial"]
    got = w.imported(out)
    assert got["left_out"] == {}
    for stream in ("kg_nodes", "kg_edges", "kg_ingest_log"):
        assert _until(lambda: _rows(w, w.new_prefix, stream))
        rows = _rows(w, w.new_prefix, stream)
        assert rows and "code@v1" not in str(rows)
        assert manifest["streams"][stream]["rows"] == len(rows) == got["streams"][stream]["rows"]


@pytest.mark.parametrize("kw", [{}, {"replace": True}])
def test_rows_of_an_entry_nobody_knows_are_left_out(w, target, kw):  # noqa: F811
    _unregister(w, PRIV)
    got = w.imported(_whole_dump(w), **kw)
    # 4 nodes, 1 edge, 2 log rows
    assert got["left_out"] == {"code@v1": 7}
    assert got["streams"]["kg_nodes"]["rows"] == 4
    assert _until(lambda: len([1 for x in _rows(w, target, "kg_nodes") if x[1] == KEY]) >= 4)
    assert "code@v1" not in str(_all(w))


@pytest.mark.parametrize("only", ["kg_nodes", "kg_edges"])
def test_a_graph_for_an_entry_here_that_is_not_listed_is_refused(w, target, only):  # noqa: F811
    """`own@v1` is private here."""
    if only == "kg_nodes":
        _graph(w, w.prefix, "own@v1", ["other1"], edges=False)
    else:
        w.client.insert(f"{w.prefix}kg_edges", edge_rows(
            [Edge("other1", "other2", "calls", "EXTRACTED", "own@v1")], datetime.now(timezone.utc)),
            column_names=EDGE_COLUMNS)
        assert _until(lambda: len(_rows(w, w.prefix, "kg_edges")) == 3)
    out = _whole_dump(w)
    text = _unchanged(w, out, "own@v1")
    assert "Pick the entries" in text and "export" in text
    # What is picked has nothing to do with it, and a whole replace ends the entry.
    w.imported(out, entries=[KEY])
    assert _until(lambda: any(x[3] == "OPENTEXT docstring" for x in _rows(w, target, "kg_nodes")))
    assert w.imported(out, replace=True)["left_out"] == {"own@v1": 1}
    assert _until(lambda: "own@v1" not in str(_all(w)))


def test_log_rows_of_an_entry_here_that_is_not_listed_are_left_out(w, target):  # noqa: F811
    own = RepoConfig(name="own", ref="v1")
    w.log(own, "f" * 40)
    assert _until(lambda: "f" * 40 in str(_rows(w, w.prefix, "kg_ingest_log")))
    assert w.imported(_whole_dump(w))["left_out"] == {"own@v1": 1}
    assert _until(lambda: "code@v1" in str(_rows(w, target, "kg_ingest_log")))
    assert ingest.graph_commits(w.client, target)["own@v1"] == "e" * 40


@pytest.mark.parametrize("kw", [{}, {"entries": [KEY]}, {"entries": [KEY], "replace": True}])
@pytest.mark.parametrize("what", ["node", "edge"])
def test_a_row_with_the_key_of_another_entry_here_is_refused(w, target, what, kw):  # noqa: F811
    now = datetime.now(timezone.utc)
    if what == "node":
        _graph(w, w.prefix, KEY, ["own1"], "changed", edges=False)
    else:
        w.client.insert(f"{w.prefix}kg_edges", edge_rows(
            [Edge("own1", "own2", "calls", "INFERRED", KEY)], now), column_names=EDGE_COLUMNS)
        assert _until(lambda: len(_rows(w, w.prefix, "kg_edges")) == 3)
    out, _ = w.export(include_sources=False)
    _unchanged(w, out, "own@v1", **kw)
    w.imported(out, replace=True)       # nothing of the other entry is left to protect


def test_a_graph_without_a_registry_is_refused(w, target):  # noqa: F811
    out, _ = w.export(streams=["kg_nodes", "kg_edges", "kg_ingest_log"])
    _unchanged(w, out, "does not say which entries")
    _unchanged(w, out, "does not say which entries", replace=True)


def test_replace_of_an_entry_the_bundle_does_not_have_keeps_it(w, target):  # noqa: F811
    out, _ = w.export(include_sources=False)
    before = _all(w)
    w.imported(out, entries=["own@v1"], replace=True)
    assert _all(w) == before


@pytest.mark.parametrize("kw", [{}, {"replace": True}, {"entries": [KEY, "code@v1"]}])
def test_bundles_of_this_and_the_previous_version_import(w, target, kw):  # noqa: F811
    old = _whole_dump(w)
    new, _ = w.export(include_sources=False)
    for src in (old, new):
        assert w.imported(src, **kw)["left_out"] == {}
        assert _until(lambda: {x[0] for x in _rows(w, target, "kg_nodes")} >= {"docs1", "docs4", "code1", "code4"})
        assert _until(lambda: {KEY, "code@v1"} <= set(w.entries(target)))


def test_the_command_line_names_what_was_left_out_and_what_goes(cli, w, target, monkeypatch):  # noqa: F811
    _unregister(w, PRIV)
    out = _whole_dump(w)
    monkeypatch.setenv("TPK_STREAM_PREFIX", target)
    w.here("importer")
    text = cli("import", str(out))
    assert "left out: 7 rows of code@v1" in text and "own@v1" not in text
    text = cli("import", str(out), "--replace")
    assert text.index("only here and will be gone: own@v1") < text.index("kg_nodes")
    assert _until(lambda: set(w.entries(target)) == {KEY})


def test_a_whole_replace_ends_no_entry_that_was_not_named(cli, w, target, monkeypatch):  # noqa: F811
    """People go by the manifest, the import by the registry in the bundle."""
    out, _ = w.export(include_sources=False)
    _edit(out, lambda m: m["entries"].append("own@v1"))
    assert "own@v1" in _unchanged(w, out, "the manifest lists", replace=True)
    # A bundle from before `entries` names none.
    _edit(out, lambda m: m.pop("entries"))
    monkeypatch.setenv("TPK_STREAM_PREFIX", target)
    w.here("importer")
    text = cli("import", str(out), "--replace")
    assert text.index("will be gone unless the bundle has them: docs@v1, own@v1") < text.index("kg_nodes")
    (out / "manifest.json").write_text("{")
    assert "import failed" in cli("import", str(out), code=1)


def test_the_command_line_says_why_a_bundle_is_refused(cli, w, target, monkeypatch):  # noqa: F811
    _graph(w, w.prefix, "own@v1", ["other1"], edges=False)
    out = _whole_dump(w)
    monkeypatch.setenv("TPK_STREAM_PREFIX", target)
    assert "import failed" in cli("import", str(out), code=1)
    (out / "kg_nodes.native").write_bytes(b"x")
    assert "kg_nodes.native" in cli("import", str(out), code=1)


def test_the_job_says_what_was_left_out(api, w):  # noqa: F811
    _unregister(w, PRIV)
    archive = transfer.pack_bundle(_whole_dump(w), w.tmp / "b.tar.gz")
    with open(archive, "rb") as fh:
        res = api.post("/api/corpus/import", files={"file": ("b.tar.gz", fh)})
    job = _job(api, res.json()["job_id"])
    assert job["status"] == "ok" and job["left_out"] == {"code@v1": 7}


# -- one folder per entry ----------------------------------------------------

def _post(c, cfg, **kw):
    return c.post("/api/repos", json={"name": cfg.name, "ref": cfg.ref, "github": cfg.github,
                                      "path": str(cfg.path or ""), "ingest": False, **kw})


@pytest.mark.parametrize("first,second", [(SLASH, UNDER), (UNDER, SLASH)])
def test_adding_an_entry_with_the_folder_of_another_is_refused(api, w, first, second):  # noqa: F811
    assert _post(api, first).status_code == 200
    # Straight away: the first one counts as soon as the request is answered.
    got = _post(api, second, ingest=True)
    assert got.status_code == 409
    assert entry_key(first) in got.json()["detail"] and "same folder" in got.json()["detail"]
    assert entry_key(second) not in w.entries() and api.get("/api/jobs").json() == []
    assert _post(api, first, description="again").status_code == 200
    assert api.post("/api/repos/delete", json={"name": first.name, "ref": first.ref}).status_code == 200
    assert _until(lambda: entry_key(first) not in w.entries())
    assert _post(api, second).status_code == 200


def test_adding_ends_when_the_entry_can_be_read(w, monkeypatch):  # noqa: F811
    real, seen = corpus.find_entry, []

    def later(*a, **k):
        seen.append(real(*a, **k) if len(seen) > 2 else None)
        return seen[-1]
    monkeypatch.setattr(corpus, "find_entry", later)
    corpus.add_entry(w.client, SLASH, prefix=w.prefix)
    assert len(seen) > 3 and seen[-1].ref == "a/b"


def test_two_requests_at_once_add_one_of_the_two(api, w):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(x.status_code for x in pool.map(lambda c: _post(api, c), (SLASH, UNDER)))
    assert codes == [200, 409]


def test_a_local_path_in_the_folder_of_an_entry_is_refused(api, w):  # noqa: F811
    folder = managed_repo_path(PRIV)
    for path in (folder, folder / "src"):
        got = _post(api, RepoConfig(name="loc", path=path))
        assert got.status_code == 409 and "code@v1" in got.json()["detail"]
    # Also when an entry is changed, and the other way round.
    own = w.tmp / "local"
    own.mkdir()
    assert _post(api, RepoConfig(name="loc", path=own)).status_code == 200
    assert _post(api, RepoConfig(name="loc", path=folder)).status_code == 409
    assert w.entries()["loc"].path == own
    # Two entries that name one local folder say so themselves.
    assert _post(api, RepoConfig(name="loc2", path=own)).status_code == 200


def test_each_entry_reads_the_files_of_its_own_folder(w):  # noqa: F811
    folder = managed_repo_path(PUB)
    (w.tmp / "own.py").write_text("own text\n")
    for name, path in (("above", w.tmp), ("cache", folder.parent.parent), ("name", folder.parent)):
        corpus.upsert_entry(w.client, RepoConfig(name=name, path=path), prefix=w.prefix)
    assert _until(lambda: len(w.entries()) == 5)
    kg = w.kg(w.prefix)
    assert kg.read_source("above", "own.py", 1, 5) == "own text\n"
    assert "8123" in kg.read_source(KEY, "guide.md", 1, 5)
    for name, root in (("above", w.tmp), ("cache", folder.parent.parent), ("name", folder.parent)):
        with pytest.raises(ValueError, match="folder of another entry"):
            kg.read_source(name, str((folder / "guide.md").relative_to(root)), 1, 5)
    # The same when the one above is a checkout itself.
    (folder.parent / ".git").mkdir()
    with pytest.raises(ValueError, match="folder of another entry"):
        kg.read_source("name", str((folder / "guide.md").relative_to(folder.parent)), 1, 5)


def _toml(w, *cfgs):  # noqa: F811
    f = w.tmp / "repos.toml"
    f.write_text("".join(
        f'[repos."{c.name}"]\ngithub = "{c.github}"\nref = "{c.ref}"\nvisibility = "public"\n' for c in cfgs))
    return f


def test_the_registry_file_does_not_add_it_and_the_rest_starts(w, caplog):  # noqa: F811
    corpus.upsert_entry(w.client, SLASH, prefix=w.prefix)
    assert _until(lambda: "rel@a/b" in w.entries())
    f = _toml(w, UNDER, RepoConfig(name="more", github="o/more", ref="v1"))
    with caplog.at_level(logging.WARNING):
        assert corpus.seed_from_toml(w.client, f, prefix=w.prefix) == 1
    assert "rel@a_b" in caplog.text and "rel@a/b" in caplog.text
    assert _until(lambda: "more@v1" in w.entries()) and "rel@a_b" not in w.entries()


def test_the_command_line_does_not_add_it(cli, w):  # noqa: F811
    corpus.upsert_entry(w.client, SLASH, prefix=w.prefix)
    assert _until(lambda: "rel@a/b" in w.entries())
    f = _toml(w, UNDER)
    cli("ingest", "--repos-file", str(f), "--repo", "rel@a_b", code=2)
    assert "rel@a_b" not in w.entries()


@pytest.fixture()
def pair(w):  # noqa: F811
    """A registry that has two such entries already."""
    text = {}
    for cfg in (SLASH, UNDER):
        corpus.upsert_entry(w.client, cfg, prefix=w.prefix)
        _graph(w, w.prefix, entry_key(cfg), [f"{cfg.ref}1", f"{cfg.ref}2"])
        text[entry_key(cfg)] = make_repo(w.remotes / cfg.github, {"a.py": f"text of {cfg.ref}\n"})
        w.log(cfg, text[entry_key(cfg)])
    sources.fetch_sources(SLASH, text["rel@a/b"])
    assert _until(lambda: len(w.entries()) == 4 and {"rel@a/b", "rel@a_b"} <= set(
        ingest.graph_commits(w.client, w.prefix)))
    w.pair = text
    return w


def test_two_entries_with_one_folder_answer_from_the_graph(pair, monkeypatch):
    from tpk import server
    kg = pair.kg(pair.prefix)
    for key in ("rel@a/b", "rel@a_b"):
        with pytest.raises(SourceUnavailable) as got:
            kg.read_source(key, "a.py", 1, 5)
        other = {"rel@a/b", "rel@a_b"} - {key}
        assert other.pop() not in str(got.value) and "text of a" not in str(got.value)
        assert kg.source_status()[key] is False
    assert "8123" in kg.read_source(KEY, "guide.md", 1, 5)
    # An entry that is switched off still has its files there.
    corpus.set_enabled(pair.client, "rel", "a/b", False, prefix=pair.prefix)
    assert _until(lambda: not pair.entries()["rel@a/b"].enabled)
    with pytest.raises(SourceUnavailable):
        pair.kg(pair.prefix).read_source("rel@a_b", "a.py", 1, 5)
    # The site starts, also when both are in its registry file.
    monkeypatch.setattr(server, "REPOS_TOML", _toml(pair, UNDER))
    started, _ = server._build_kg_and_repos(pair.prefix)
    for name in ("rel", "rel@a_b"):
        with pytest.raises(SourceUnavailable):
            started.read_source(name, "a.py", 1, 5)


def test_the_table_and_the_export_say_so(pair, api):  # noqa: F811
    rows = {x["entry_key"]: x for x in api.get("/api/repos").json()}
    assert rows["rel@a/b"]["sources"] == rows["rel@a_b"]["sources"] == "shared"
    assert rows["rel@a/b"]["shares_folder_with"] == "rel@a_b" and rows[KEY]["shares_folder_with"] is None
    plan = {p.entry_key: p for p in transfer.plan_sources(pair.client, pair.prefix)}
    assert not plan["rel@a/b"].included and "rel@a_b" in plan["rel@a/b"].reason
    assert plan[KEY].included


def test_deleting_one_of_the_two_gives_the_folder_to_the_other(pair, api):  # noqa: F811
    folder = managed_repo_path(SLASH)
    with sources.folder_lock(folder):
        got = api.post("/api/repos/delete", json={"name": "rel", "ref": "a/b"})
        assert got.status_code == 409 and "in use by another" in got.json()["detail"]
        assert len(pair.entries()) == 4 and folder.exists()
    assert api.post("/api/repos/delete", json={"name": "rel", "ref": "a/b"}).status_code == 200
    assert _until(lambda: "rel@a/b" not in pair.entries())
    # The folder went with it.
    with pytest.raises(SourceUnavailable):
        pair.kg(pair.prefix).read_source("rel@a_b", "a.py", 1, 5)
    ingest.fetch_entry_sources(pair.client, UNDER, pair.prefix)
    assert pair.kg(pair.prefix).read_source("rel@a_b", "a.py", 1, 5) == "text of a_b\n"
    # Deleting an entry with a folder of its own leaves the files, as before.
    api.post("/api/repos/delete", json={"name": "docs", "ref": "v1"})
    assert managed_repo_path(PUB).exists()


def _leftover(w):  # noqa: F811
    """The checkout of an entry that is not in the registry any more."""
    sha = make_repo(w.remotes / SLASH.github, {"a.py": "text of a/b\n"})
    sources.fetch_sources(SLASH, sha)
    return sha


def test_a_new_entry_starts_with_a_folder_of_its_own(api, w):  # noqa: F811
    _leftover(w)
    assert _post(api, UNDER).status_code == 200
    assert _until(lambda: "rel@a_b" in w.entries())
    with pytest.raises(SourceUnavailable):
        w.kg(w.prefix).read_source("rel@a_b", "a.py", 1, 5)


def test_a_new_entry_keeps_files_at_the_commit_of_its_graph(api, w):  # noqa: F811
    w.log(SLASH, _leftover(w))
    assert _until(lambda: "rel@a/b" in ingest.graph_commits(w.client, w.prefix))
    assert _post(api, SLASH).status_code == 200
    assert managed_repo_path(SLASH).exists()


@pytest.mark.parametrize("kw", [{}, {"replace": True}])
def test_an_imported_entry_starts_with_a_folder_of_its_own(w, kw):  # noqa: F811
    corpus.upsert_entry(w.client, UNDER, prefix=w.prefix)
    _graph(w, w.prefix, "rel@a_b", ["rel1"])
    assert _until(lambda: "rel@a_b" in w.entries())
    out, _ = w.export(include_sources=False)
    w.here("importer")
    db.ensure_schema(w.client, w.new_prefix)
    if kw:
        corpus.upsert_entry(w.client, SLASH, prefix=w.new_prefix)
        assert _until(lambda: w.entries(w.new_prefix))
    _leftover(w)
    w.imported(out, **kw)
    assert _until(lambda: "rel@a_b" in w.entries(w.new_prefix))
    with pytest.raises(SourceUnavailable):
        w.kg().read_source("rel@a_b", "a.py", 1, 5)


# -- which commit, after another version wrote the graph ---------------------

def _older_ingest(r, text):  # noqa: F811
    """A run of a version that writes the graph and its log, and no state."""
    new = r.push(text)
    now = datetime.now(timezone.utc)
    r.client.insert(f"{r.prefix}kg_nodes", node_rows(
        [Node("docs1", KEY, "function", "older", "f", "guide.md", 1, 1, "", "c", "public")], now),
        column_names=NODE_COLUMNS)
    r.log(PUB, "", "started")
    r.log(PUB, new)
    assert _until(lambda: new in str(_rows(r, r.prefix, "kg_ingest_log")))
    return new


def test_fetch_after_a_run_of_an_older_version_gets_its_commit(r):  # noqa: F811
    old = r.push("one\n")
    r.ingest()
    assert ingest.graph_commits(r.client, r.prefix)[KEY] == old
    new = _older_ingest(r, "two\n")
    assert ingest.graph_commits(r.client, r.prefix)[KEY] == new
    got = r.fetch()
    assert (got.commit, r.guide()) == (new, "two\n")
    # and a run of this version counts again at once
    newest = r.push("three\n")
    r.ingest()
    assert ingest.graph_commits(r.client, r.prefix)[KEY] == newest
    assert _until(lambda: newest in str(_rows(r, r.prefix, "kg_ingest_log")))
    assert ingest.graph_commits(r.client, r.prefix)[KEY] == newest


def test_a_later_run_without_a_commit_leaves_it_open(r):  # noqa: F811
    r.push("one\n")
    r.ingest()
    r.log(PUB, "unknown")
    assert _until(lambda: "unknown" in str(_rows(r, r.prefix, "kg_ingest_log")))
    assert KEY not in ingest.graph_commits(r.client, r.prefix)
    with pytest.raises(SourcesError, match="does not record which commit"):
        r.fetch(wait=0.2)
    assert r.guide() == "one\n"


def test_a_later_run_of_an_older_version_completes_a_graph(r):  # noqa: F811
    ingest.mark_writing(r.client, r.prefix, [KEY], "stopped")
    assert KEY in ingest.unfinished(r.client, r.prefix)
    new = _older_ingest(r, "two\n")
    assert KEY not in ingest.unfinished(r.client, r.prefix)
    assert r.fetch().commit == new


def test_a_failed_run_later_does_not_count(r):  # noqa: F811
    old = r.push("one\n")
    r.ingest()
    r.log(PUB, "d" * 40, "failed")
    assert _until(lambda: "d" * 40 in str(_rows(r, r.prefix, "kg_ingest_log")))
    assert ingest.graph_commits(r.client, r.prefix)[KEY] == old


@pytest.mark.parametrize("kw", [{}, {"entries": [KEY]}])
def test_log_rows_from_a_server_whose_clock_is_ahead(r, kw):  # noqa: F811
    """They are loaded as old as they can be here, in their order."""
    sha, ahead = r.shas[KEY], datetime.now(timezone.utc) + timedelta(days=2)
    r.client.insert(f"{r.prefix}kg_ingest_log",
                    [[KEY, "later", 1, 0, "", "started", ahead],
                     [KEY, "later", 4, 1, f"{sha} (v1)", "ok", ahead + timedelta(minutes=5)]],
                    column_names=["repo", "run_id", "nodes", "edges", "git_sha", "status", "_tp_time"])
    assert _until(lambda: "later" in str(_rows(r, r.prefix, "kg_ingest_log")))
    out, _ = r.export()
    r.imported(out, **kw)
    assert _until(lambda: "later" in str(_rows(r, r.new_prefix, "kg_ingest_log")))
    runs = {x["run_id"]: x for x in ingest.list_runs(r.client, r.new_prefix)}
    assert runs["later"]["duration_s"] == 300 and runs["later"]["status"] == "ok"
    assert ingest.graph_commits(r.client, r.new_prefix)[KEY] == sha
    # An ingest here is later than all of them.
    new = r.push("new\n")
    ingest.ingest_repo(r.client, PUB, prefix=r.new_prefix, out_root=r.tmp / "out")
    assert _until(lambda: new in str(_rows(r, r.new_prefix, "kg_ingest_log")))
    assert ingest.graph_commits(r.client, r.new_prefix)[KEY] == new


# -- the graph of an entry without source files changes during an export -----

@pytest.mark.parametrize("change", ["reindexed", "being written", "being written, from no known commit"])
@pytest.mark.parametrize("private", [True, False])
def test_an_export_without_files_notices_a_reindex(r, change, private):  # noqa: F811
    """No files are packed for the entry, so only a look at its graph's commit
    and state can find this."""
    if private:
        r.flip(PUB, "internal")
    if "no known" in change:
        r.log(PUB, "unknown")
        assert _until(lambda: KEY not in ingest.graph_commits(r.client, r.prefix))
    real, calls = transfer.list_entry_keys, []

    def keys(*a, **k):
        if not calls:
            calls.append(1)
            if change == "reindexed":
                r.push("new\n")
                r.ingest()
                assert _until(lambda: not ingest.unfinished(r.client, r.prefix))
            else:
                ingest.mark_writing(r.client, r.prefix, [KEY], "other")
        return real(*a, **k)
    r.mp.setattr(transfer, "list_entry_keys", keys)
    with pytest.raises(ExportChanged, match=KEY):
        r.export(include_sources=private)
    assert calls and list((r.tmp / "bundle").iterdir()) == []
