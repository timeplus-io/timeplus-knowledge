"""#108: the source files of an entry are those of the commit its graph is
from. One rule for ingest, import and fetch: "writing" can be read before the
graph changes, "ok" with the commit comes after."""

import threading

import pytest

import tpk.fetch as fetch_mod
from conftest import requires_timeplus
from source_helpers import commit, git, make_repo
from test_api import _client, admin_hdr  # noqa: F401  (fixture)
from test_source_transfer import PRIV, PUB, _edit, _until, w  # noqa: F401  (fixture)
from test_sources_api import _job, api  # noqa: F401  (fixture)
from tpk import ingest, sources, transfer
from tpk.config import RepoConfig, managed_repo_path
from tpk.model import Node
from tpk.sources import SourcesError
from tpk.transfer import ExportChanged

pytestmark = requires_timeplus

KEY = "docs@v1"


@pytest.fixture()
def r(w, monkeypatch):  # noqa: F811
    """`w` with a graphify that finds one function, named after the run."""
    w.runs = 0

    def parse(_json, key, visibility):
        w.runs += 1
        return [Node("docs1", key, "function", f"run{w.runs}", "f", "guide.md", 1, 1, "", "c", visibility)], []
    monkeypatch.setattr(ingest, "run_graphify", lambda *a, **k: "{}")
    monkeypatch.setattr(ingest, "parse_graph_json", parse)
    w.push = lambda text: _push(w, text)
    w.ingest = lambda cfg=PUB: ingest.ingest_repo(w.client, cfg, prefix=w.prefix, out_root=w.tmp / "out")
    w.fetch = lambda wait=20.0: ingest.fetch_entry_sources(w.client, PUB, w.prefix, wait=wait)
    w.guide = lambda: (managed_repo_path(PUB) / "guide.md").read_text()
    w.names = lambda: {x[0] for x in w.client.query(
        f"SELECT name FROM table({w.prefix}kg_nodes) WHERE repo = '{KEY}'").result_rows}
    return w


def _push(w, text):  # noqa: F811
    sha = commit(w.remotes / "o/docs", {"guide.md": text})
    git(w.remotes / "o/docs", "tag", "-f", "v1")
    return sha


# -- ingest and fetch --------------------------------------------------------

def test_fetch_right_after_a_reindex_keeps_the_new_files(r):
    for i in range(3):
        new = r.push(f"text {i}\n")
        assert r.ingest().status == "ok"
        got = r.fetch()
        assert (got.commit, got.fetched, r.guide()) == (new, False, f"text {i}\n")


def test_fetch_after_a_reindex_elsewhere_gets_the_new_files(r):
    new = r.push("new\n")
    r.ingest()
    r.here("another host")
    assert (r.fetch().commit, r.guide()) == (new, "new\n")


def test_reindex_and_fetch_in_the_job_queue(api, r, monkeypatch):  # noqa: F811
    monkeypatch.setattr("tpk.api.ingest_repo", lambda *a, **k: ingest.ingest_repo(*a, **{**k, "out_root": r.tmp / "o"}))
    new = r.push("new\n")
    first = api.post("/api/repos/reindex", json={"name": "docs", "ref": "v1"}).json()["job_id"]
    second = api.post("/api/repos/fetch-sources", json={"name": "docs", "ref": "v1"}).json()["job_id"]
    assert _job(api, first)["status"] == "ok"
    job = _job(api, second)
    assert job["status"] == "ok" and new[:12] in job["message"] and r.guide() == "new\n"


def test_fetch_waits_for_a_run_that_is_just_finishing(r):
    new = r.push("new\n")
    ingest.mark_writing(r.client, r.prefix, [KEY], "run")
    from tpk.config import Settings
    from tpk import db
    other = db.get_client(Settings.from_env())
    t = threading.Timer(1.0, ingest.mark_ok, (other, r.prefix, {KEY: new}, "run"))
    t.start()
    assert (r.fetch().commit, r.guide()) == (new, "new\n")
    t.join()


@pytest.mark.parametrize("state,why", [("writing", "stopped halfway"), ("ok", "does not record which commit")])
def test_fetch_without_a_certain_commit_changes_nothing(r, state, why):
    r.push("new\n")
    ingest.mark_writing(r.client, r.prefix, [KEY], "run")
    if state == "ok":
        ingest.mark_ok(r.client, r.prefix, {KEY: None}, "run")
        assert _until(lambda: not ingest.unfinished(r.client, r.prefix))
    r.mp.setattr(fetch_mod, "checkout_commit", lambda *a: pytest.fail("nothing may be fetched"))
    before = r.guide()
    with pytest.raises(SourcesError, match=why) as e:
        r.fetch(wait=0.5)
    assert "Nothing was changed" in str(e.value) and r.guide() == before


def test_fetch_that_a_reindex_overtakes_changes_nothing(r):
    r.here("another host")
    real = fetch_mod.checkout_commit

    def slow(cfg, sha, dest):
        real(cfg, sha, dest)
        ingest.mark_writing(r.client, r.prefix, [KEY], "run")
    r.mp.setattr(fetch_mod, "checkout_commit", slow)
    with pytest.raises(SourcesError, match="changed while its files were fetched"):
        r.fetch()
    assert [p for p in managed_repo_path(PUB).parent.iterdir() if p.name != "@locks"] == []


def test_the_state_can_be_read_before_the_first_row_changes(r):
    seen = []
    real = ingest.upsert_graph

    def upsert(*a, **k):
        seen.append((ingest.unfinished(r.client, r.prefix), KEY in ingest.graph_commits(r.client, r.prefix)))
        return real(*a, **k)
    r.mp.setattr(ingest, "upsert_graph", upsert)
    assert r.ingest().status == "ok" and seen == [({KEY}, False)]


def test_a_graph_is_not_changed_when_that_cannot_be_recorded(r):
    r.ingest()
    assert _until(lambda: r.names() == {"run1"})
    real = ingest.mark_writing
    r.mp.setattr(ingest, "mark_writing", lambda *a: real(*a, timeout=0.3))
    r.mp.setattr(ingest, "_states", lambda *a: {})
    assert r.ingest().status == "failed" and r.names() == {"run1"}


def test_a_run_that_stops_halfway_is_unfinished_until_the_next(api, r):  # noqa: F811
    def state():
        return {x["entry_key"]: x["sources"] for x in api.get("/api/repos").json()}[KEY]
    assert state() == "ok"
    with r.mp.context() as mp:
        mp.setattr(ingest, "upsert_graph", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("connection lost")))
        assert r.ingest().status == "failed"
    assert state() == "unfinished"
    with pytest.raises(ExportChanged, match=f"graph of {KEY} is not complete"):
        r.export()
    r.export("other", entries=["code@v1"])         # not asked for, not in the way
    r.ingest()
    assert _until(lambda: state() == "ok")


def test_a_run_that_fails_before_the_graph_changes_keeps_the_commit(r):
    r.mp.setattr(ingest, "run_graphify", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no model")))
    r.push("new\n")
    assert r.ingest().status == "failed"
    # The files were already updated; a fetch brings back those of the graph.
    assert r.guide() == "new\n"
    assert r.fetch().commit == r.shas[KEY] and "8123" in r.guide()


def test_a_local_folder_that_changes_during_a_run_has_no_commit(r):
    folder = r.tmp / "local"
    first = make_repo(folder, {"a.py": "1"})
    cfg = RepoConfig(name="local", path=folder)
    r.ingest(cfg)
    assert _until(lambda: ingest.graph_commits(r.client, r.prefix).get("local") == first)
    r.mp.setattr(ingest, "run_graphify", lambda *a, **k: commit(folder, {"a.py": "2"}))
    r.ingest(cfg)
    assert _until(lambda: "local" not in ingest.graph_commits(r.client, r.prefix)
                  and not ingest.unfinished(r.client, r.prefix))


def test_an_entry_from_before_this_record_uses_its_log(r):
    assert ingest._states(r.client, r.prefix) == {}
    assert ingest.graph_commits(r.client, r.prefix) == r.shas


def test_a_reindex_during_an_export_stops_it(r):
    real = sources.pack_sources

    def pack(plans, out_file):
        section = real(plans, out_file)
        r.push("new\n")
        r.ingest()
        return section
    r.mp.setattr(sources, "pack_sources", pack)
    with pytest.raises(ExportChanged, match=KEY):
        r.export()


def test_ingest_and_fetch_do_not_touch_the_files_at_the_same_time(r):
    def graphify(*a, **k):
        with pytest.raises(SourcesError, match="in use by another"):
            sources.fetch_sources(PUB, r.shas[KEY])
        r.looked = True
        return "{}"
    r.mp.setattr(ingest, "run_graphify", graphify)
    assert r.ingest().status == "ok" and r.looked


# -- import ------------------------------------------------------------------

@pytest.mark.parametrize("kw", [{}, {"replace": True}, {"entries": [KEY]}, {"entries": [KEY], "replace": True}])
def test_an_import_that_stops_halfway_is_not_ok(r, kw):
    r.imported(r.export()[0])
    old = ingest.graph_commits(r.client, r.new_prefix)[KEY]
    r.here("exporter")
    new = r.push("new\n")
    r.ingest()
    assert _until(lambda: ingest.graph_commits(r.client, r.prefix).get(KEY) == new != old)
    out, _ = r.export("b2")

    def broken(*a, **k):
        real(*a, **k)
        raise RuntimeError("connection lost")
    name = "_copy_entries" if "entries" in kw else "_load_streams"
    real = getattr(transfer, name)
    with r.mp.context() as mp:
        mp.setattr(transfer, name, broken)
        with pytest.raises(RuntimeError, match="connection lost"):
            r.imported(out, **kw)
    assert KEY in ingest.unfinished(r.client, r.new_prefix)
    assert KEY not in ingest.graph_commits(r.client, r.new_prefix)
    with pytest.raises(SourcesError, match="stopped halfway"):
        ingest.fetch_entry_sources(r.client, PUB, r.new_prefix, wait=0.2)
    r.imported(out, **kw)
    assert _until(lambda: ingest.graph_commits(r.client, r.new_prefix).get(KEY) == new)
    assert not ingest.unfinished(r.client, r.new_prefix) and r.guide() == "new\n"


def test_fetch_right_after_an_import(r):
    r.imported(r.export()[0])
    got = ingest.fetch_entry_sources(r.client, PRIV, r.new_prefix)
    assert got.commit == r.shas["code@v1"] and got.fetched


def test_a_bundle_without_a_graph_does_not_say_what_the_graph_is_from(r):
    r.imported(r.export()[0])
    assert _until(lambda: ingest.graph_commits(r.client, r.new_prefix) == r.shas)
    r.here("exporter")
    r.log(PUB, "d" * 40)
    assert _until(lambda: ingest.graph_commits(r.client, r.prefix)[KEY] == "d" * 40)
    out, manifest = r.export("reg", streams=["kg_repos", "kg_ingest_log"])
    assert "sources" not in manifest
    r.imported(out)
    assert ingest.graph_commits(r.client, r.new_prefix) == r.shas
    # and the files that fit the graph stay
    assert r.guide() and sources.source_state(PUB, r.shas[KEY]) == "ok"


def test_whole_replace_forgets_entries_that_are_gone(r):
    both, _ = r.export()
    one, _ = r.export("one", entries=["code@v1"])
    r.imported(both)
    r.imported(one, replace=True)
    assert _until(lambda: set(ingest._states(r.client, r.new_prefix)) == {"code@v1"})


def test_an_export_right_after_a_reindex_names_the_new_commit(r):
    """The log row of the run cannot be read yet; the bundle must not name the
    commit before."""
    new = r.push("new\n")
    r.ingest()
    out, manifest = r.export()
    assert manifest["commits"][KEY] == manifest["sources"]["entries"][KEY]["commit"] == new
    r.imported(out)
    assert _until(lambda: ingest.graph_commits(r.client, r.new_prefix).get(KEY) == new)
    assert r.guide() == "new\n"


def test_a_bundle_from_before_commits_uses_its_log(r):
    out, _ = r.export()
    _edit(out, lambda m: m.pop("commits"))
    r.imported(out)
    assert _until(lambda: ingest.graph_commits(r.client, r.new_prefix) == r.shas)
