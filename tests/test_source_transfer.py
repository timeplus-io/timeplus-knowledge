"""#108 against an engine: what a bundle holds for public and for other
entries, and what an import does with the files in it."""

import asyncio
import json
import re
import subprocess
import tarfile
import time
import uuid
from datetime import datetime, timezone

import pytest

import tpk.fetch as fetch_mod
from conftest import requires_timeplus
from source_helpers import commit, make_repo
from tpk import corpus, db, ingest, sources, transfer
from tpk import tools as tools_mod
from tpk.config import RepoConfig, entry_key, managed_repo_path
from tpk.model import EDGE_COLUMNS, NODE_COLUMNS, Edge, Node, edge_rows, node_rows
from tpk.tools import KnowledgeGraph
from tpk.transfer import BadBundle, ExportChanged

pytestmark = requires_timeplus

PUB = RepoConfig(name="docs", github="o/docs", ref="v1", visibility="public", description="Docs")
PRIV = RepoConfig(name="code", github="o/code", ref="v1", visibility="internal", description="Code")
MARK = "ZZSECRET"          # in every text of the private entry that could carry source
LONG = f"{MARK} " + "a sentence somebody wrote " * 6


def _until(fn, timeout=10.0):
    end = time.monotonic() + timeout
    while not (out := fn()) and time.monotonic() < end:
        time.sleep(0.1)
    return out


def _nodes(cfg: RepoConfig, mark: str) -> list[Node]:
    key, vis = entry_key(cfg), cfg.visibility

    def node(i, kind, name, line, summary="", qual=None):
        return Node(f"{cfg.name}{i}", key, kind, name, qual or f"src/a.py::{name}", "src/a.py", line, line,
                    summary, "c1", vis)
    long = LONG.replace(MARK, mark)
    return [node(1, "function", "run_pump", 3, f"{mark} docstring"),
            node(2, "rationale", f"{mark} why it is so", 4),
            node(3, "doc", long, 5, qual=f"src/a.py::{long}"),
            node(4, "symbol", f"two\n{mark}", 6)]


class World:
    """A deployment with a public and a private entry, checked out from local
    repositories, and a second, empty one to import into."""

    def __init__(self, client, prefix, tmp_path, monkeypatch):
        self.client, self.prefix, self.tmp, self.mp = client, prefix, tmp_path, monkeypatch
        self.remotes = tmp_path / "remotes"
        monkeypatch.setattr(fetch_mod, "clone_url", lambda github: str(self.remotes / github))
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        self.here("exporter")
        self.shas = {
            "docs@v1": make_repo(self.remotes / "o/docs", {"guide.md": "# Guide\nThe port is 8123.\n"}),
            "code@v1": make_repo(self.remotes / "o/code", {"src/a.py": f"# {MARK} in a file\n"}),
        }
        for cfg, mark in ((PUB, "OPENTEXT"), (PRIV, MARK)):
            self.add(cfg, mark)
        self.new_prefix = f"test_{uuid.uuid4().hex[:6]}_"

    def here(self, name):
        """Work with this deployment's checkout folder."""
        self.mp.setenv("TPK_CHECKOUT_DIR", str(self.tmp / name))

    def add(self, cfg, mark):
        key, now = entry_key(cfg), datetime.now(timezone.utc)
        c, p = self.client, self.prefix
        nodes = _nodes(cfg, mark)
        c.insert(f"{p}kg_nodes", node_rows(nodes, now), column_names=NODE_COLUMNS)
        c.insert(f"{p}kg_edges", edge_rows([Edge(nodes[0].id, nodes[1].id, "describes", "EXTRACTED", key)], now),
                 column_names=EDGE_COLUMNS)
        corpus.upsert_entry(c, cfg, prefix=p)
        self.log(cfg, self.shas[key], "failed", f"SyntaxError at: {mark} = 1")
        self.log(cfg, self.shas[key])
        sources.fetch_sources(cfg, self.shas[key])
        _until(lambda: key in ingest.graph_commits(c, p) and any(
            entry_key(e) == key for e in corpus.list_entries(c, prefix=p)))

    def log(self, cfg, sha, status="ok", error="", prefix=None):
        self.client.insert(f"{prefix or self.prefix}kg_ingest_log",
                           [[entry_key(cfg), uuid.uuid4().hex[:8], 4, 1, f"{sha} ({cfg.ref})", status, error]],
                           column_names=["repo", "run_id", "nodes", "edges", "git_sha", "status", "error"])

    def flip(self, cfg, visibility):
        from dataclasses import replace
        corpus.upsert_entry(self.client, replace(cfg, visibility=visibility), prefix=self.prefix)
        assert _until(lambda: self.entries()[entry_key(cfg)].visibility == visibility)

    def entries(self, prefix=None):
        return {entry_key(e): e for e in corpus.list_entries(self.client, prefix=prefix or self.prefix)}

    def export(self, name="bundle", **kw):
        out = self.tmp / name
        # Native is not compressed, so a text in it can be searched for.
        manifest = transfer.export_bundle(self.client, out, prefix=self.prefix, fmt="Native", **kw)
        return out, manifest

    def imported(self, src, **kw):
        self.here("importer")
        return transfer.import_bundle(self.client, src, prefix=self.new_prefix, **kw)

    def kg(self, prefix=None):
        return KnowledgeGraph(self.client, stream_prefix=prefix or self.new_prefix)


@pytest.fixture()
def w(tp, tmp_path, monkeypatch):
    client, prefix = tp
    world = World(client, prefix, tmp_path, monkeypatch)
    yield world
    db.drop_schema(client, world.new_prefix)


def _holds(folder, text: str) -> list[str]:
    return [p.name for p in folder.iterdir() if text.encode() in p.read_bytes()]


# -- what the bundle holds ---------------------------------------------------

def test_bundle_has_the_public_sources_and_no_private_text(w):
    out, manifest = w.export()
    assert manifest["bundle_version"] == 2 and manifest["entries"] == ["code@v1", "docs@v1"]
    assert list(manifest["sources"]["entries"]) == ["docs@v1"]
    assert manifest["sources"]["entries"]["docs@v1"]["commit"] == w.shas["docs@v1"]
    assert _holds(out, MARK) == []
    assert "sources-need-a-newer-tpk.tar" in _holds(out, "The port is 8123.")
    # The public entry keeps its texts, and the private one its structure.
    assert _holds(out, "OPENTEXT") == ["kg_nodes.native"]
    w.imported(out)
    names = {r[0]: r[1:] for r in w.client.query(
        f"SELECT id, name, qualified_name, summary, line_start FROM table({w.new_prefix}kg_nodes)").result_rows}
    assert names["code1"] == ("run_pump", "src/a.py::run_pump", "", 3)
    assert names["code2"] == ("rationale at line 4", "src/a.py::rationale_code2", "", 4)
    assert names["code3"][0] == "doc at line 5" and names["code4"][0] == "symbol at line 6"
    assert names["docs2"][0] == "OPENTEXT why it is so" and names["docs1"][2] == "OPENTEXT docstring"


def test_private_entry_picked_by_hand(w):
    out, manifest = w.export(entries=["code@v1"])
    assert "sources" not in manifest and manifest["bundle_version"] == 1
    assert _holds(out, MARK) == []
    # `only_sources` can only take away.
    out, manifest = w.export("b2", only_sources=["code@v1"])
    assert "sources" not in manifest and _holds(out, MARK) == []


def test_entry_that_became_private(w):
    w.flip(PUB, "internal")
    out, manifest = w.export()
    assert "sources" not in manifest
    assert _holds(out, "OPENTEXT") == [] and _holds(out, "The port is") == []


@pytest.mark.parametrize("when", ["before the files", "after the files"])
def test_entry_that_becomes_private_while_the_export_runs(w, when):
    real = sources.pack_sources

    def pack(plans, out_file):
        if when == "before the files":
            w.flip(PUB, "internal")
            return real(plans, out_file)
        section = real(plans, out_file)
        w.flip(PUB, "internal")
        return section
    w.mp.setattr(sources, "pack_sources", pack)
    out = w.tmp / "bundle"
    out.mkdir()
    (out / "mine.txt").write_text("not from the export")
    with pytest.raises(ExportChanged, match="docs@v1"):
        w.export()
    assert [p.name for p in out.iterdir()] == ["mine.txt"]


def test_the_graph_texts_are_checked_again_too(w):
    """Also without source files a bundle must not keep texts of an entry that
    turned private half-way."""
    real, calls = transfer.list_entry_keys, []

    def keys(*a, **k):
        if not calls:
            calls.append(1)
            w.flip(PUB, "internal")
        return real(*a, **k)
    w.mp.setattr(transfer, "list_entry_keys", keys)
    with pytest.raises(ExportChanged):
        w.export(include_sources=False)


def test_entry_that_became_public_keeps_its_old_texts_out_until_reindexed(w):
    w.flip(PRIV, "public")
    out, manifest = w.export()
    # Its files are public now and are carried; what was indexed while it was
    # private is still marked so, node by node.
    assert set(manifest["sources"]["entries"]) == {"docs@v1", "code@v1"}
    assert "kg_nodes.native" not in _holds(out, MARK)


def test_rows_of_an_entry_that_is_not_registered_any_more(w):
    corpus.delete_entry(w.client, "docs", "v1", prefix=w.prefix)
    assert _until(lambda: "docs@v1" not in w.entries())
    out, manifest = w.export()
    assert "sources" not in manifest and _holds(out, "OPENTEXT") == []


def test_without_sources_the_bundle_is_the_old_format(w):
    out, manifest = w.export(include_sources=False)
    assert manifest["bundle_version"] == 1 and "sources" not in manifest
    assert sorted(p.name for p in out.iterdir()) == sorted(
        ["manifest.json", *(f"{s}.native" for s in transfer.GRAPH_STREAMS)])
    # and an old folder that is written again loses what it had
    w.export("again")
    assert not (w.export("again", include_sources=False)[0] / sources.SOURCES_FILE).exists()


# -- after an import ---------------------------------------------------------

def _offered(kg) -> set[str]:
    from mcp import Client

    from tpk.mcp_server import build_server

    async def ask():
        async with Client(build_server(kg)) as c:
            return {t.name for t in (await c.list_tools()).tools}
    return asyncio.run(ask())


def test_import_then_fetch_without_a_restart(w):
    out, _ = w.export()
    archive = transfer.pack_bundle(out, w.tmp / "b.tar.gz")
    w.here("importer")
    db.ensure_schema(w.client, w.new_prefix)
    kg = w.kg()                                   # the running server's, built before the import
    assert not kg.has_any_source() and "read_source" not in _offered(kg)

    transfer.unpack_bundle(archive, w.tmp / "in")
    manifest = w.imported(w.tmp / "in")
    assert manifest["loaded_sources"] == ["docs@v1"]
    assert _until(lambda: kg.source_status() == {"docs@v1": True, "code@v1": False})
    assert "read_source" in _offered(kg)
    assert "The port is 8123." in str(kg.read_source("docs@v1", "guide.md", 1, 5))

    entries = w.entries(w.new_prefix)
    commits = ingest.graph_commits(w.client, w.new_prefix)
    assert commits == w.shas
    got = sources.fetch_sources(entries["code@v1"], commits["code@v1"], entries.values())
    assert got.fetched and MARK in str(kg.read_source("code@v1", "src/a.py", 1, 5))
    # The importing side exports the public files again, and still not the others.
    again = w.tmp / "again"
    m = transfer.export_bundle(w.client, again, prefix=w.new_prefix, fmt="Native")
    assert list(m["sources"]["entries"]) == ["docs@v1"] and _holds(again, MARK) == []


def test_role_scope_and_toggle_apply_to_imported_sources(w):
    out, _ = w.export()
    w.imported(out)
    kg = w.kg()
    assert _until(kg.has_any_source)
    token = tools_mod.ROLE_SCOPE.set(frozenset({"code@v1"}))
    try:
        assert not kg.has_any_source()
        with pytest.raises(ValueError, match="unknown repo"):
            kg.read_source("docs@v1", "guide.md", 1, 2)
    finally:
        tools_mod.ROLE_SCOPE.reset(token)
    corpus.set_enabled(w.client, "docs", "v1", False, prefix=w.new_prefix)
    assert _until(lambda: not kg.has_any_source())


def test_partial_import_takes_only_the_picked_sources(w):
    out, _ = w.export()
    manifest = w.imported(out, entries=["code@v1"])
    assert manifest["loaded_sources"] == [] and not managed_repo_path(PUB).exists()
    assert w.imported(out, entries=["docs@v1"])["loaded_sources"] == ["docs@v1"]


def test_a_newer_graph_without_sources_removes_the_old_files(w):
    w.imported(w.export()[0])
    w.here("exporter")
    new = commit(w.remotes / "o/docs", {"guide.md": "# Guide\nnew\n"})
    w.log(PUB, new)
    assert _until(lambda: ingest.graph_commits(w.client, w.prefix)["docs@v1"] == new)
    out, _ = w.export("b2", include_sources=False)
    w.imported(out)
    assert not managed_repo_path(PUB).exists()


def test_the_commit_is_the_loaded_one_after_an_own_later_ingest(w):
    out, _ = w.export()
    db.ensure_schema(w.client, w.new_prefix)
    w.log(PUB, "c" * 40, prefix=w.new_prefix)
    assert _until(lambda: ingest.graph_commits(w.client, w.new_prefix).get("docs@v1") == "c" * 40)
    w.imported(out)
    assert _until(lambda: ingest.graph_commits(w.client, w.new_prefix)["docs@v1"] == w.shas["docs@v1"])


def test_a_bundle_cannot_open_up_an_entry_that_is_private_here(w):
    out, _ = w.export()
    w.here("importer")
    db.ensure_schema(w.client, w.new_prefix)
    from dataclasses import replace
    corpus.upsert_entry(w.client, replace(PUB, visibility="internal"), prefix=w.new_prefix)
    assert _until(lambda: w.entries(w.new_prefix))
    for kw in ({}, {"replace": True}, {"entries": ["docs@v1"], "replace": True}):
        assert w.imported(out, **kw)["kept_private"] == ["docs@v1"]
        assert _until(lambda: w.entries(w.new_prefix).get("docs@v1")).visibility == "internal"


# -- tampered bundles --------------------------------------------------------

def _refused(w, out, why, **kw):
    """Refused, and nothing in the target or on disk has changed."""
    before = w.client.query("SHOW STREAMS").result_rows
    with pytest.raises((BadBundle, ValueError, sources.SourcesError), match=why):
        w.imported(out, **kw)
    left = [p for p in (w.tmp / "importer").rglob("*") if "@locks" not in p.parts]
    assert not any(p.is_file() or "@" in p.name for p in left)
    if any(r[0] == f"{w.new_prefix}kg_repos" for r in w.client.query("SHOW STREAMS").result_rows):
        assert w.entries(w.new_prefix) == {}
        assert w.client.query(f"SELECT count() FROM table({w.new_prefix}kg_nodes)").result_rows[0][0] == 0
    stages = [r[0] for r in w.client.query("SHOW STREAMS").result_rows if r[0].startswith(f"{w.new_prefix}imp")]
    assert stages == [] and before is not None


def _edit(out, fn):
    m = json.loads((out / "manifest.json").read_text())
    fn(m)
    (out / "manifest.json").write_text(json.dumps(m))


def test_sources_for_a_private_entry_are_refused(w):
    out, _ = w.export()
    _edit(out, lambda m: m["sources"]["entries"].update({"code@v1": m["sources"]["entries"].pop("docs@v1")}))
    _refused(w, out, "not public")


def test_sources_for_an_unknown_entry_are_refused(w):
    out, _ = w.export()
    _edit(out, lambda m: m["sources"]["entries"].update({"x@v1": m["sources"]["entries"].pop("docs@v1")}))
    _refused(w, out, "not an entry of the bundle")


def test_sources_of_another_commit_are_refused(w):
    out, _ = w.export()
    _edit(out, lambda m: m["sources"]["entries"]["docs@v1"].update(commit="d" * 40))
    _refused(w, out, "not at the commit of its graph")


def test_a_bad_path_in_the_sources_leaves_everything_as_it_was(w):
    out, _ = w.export()
    with tarfile.open(out / sources.SOURCES_FILE, "a") as tar:
        tar.addfile(tarfile.TarInfo("0/../../../evil"))
    _refused(w, out, "leaves its folder")
    _refused(w, out, "leaves its folder", replace=True)


@pytest.mark.parametrize("bad,why", [
    (RepoConfig(name="..", ref="v1", github="o/x"), "not allowed"),
    (RepoConfig(name="x", ref="../../etc", github="o/x"), "not allowed"),
    (RepoConfig(name="x", ref="v1", github="evil.example/a/b"), "not org/repo"),
])
def test_bad_registry_rows_are_refused(w, bad, why):
    corpus.upsert_entry(w.client, bad, prefix=w.prefix)
    assert _until(lambda: len(w.entries()) == 3)
    # Such a row cannot come from the API; the export does not judge it.
    out, _ = w.export(include_sources=False)
    _refused(w, out, why)


# -- versions ----------------------------------------------------------------

BEFORE = "c4f9143"      # the last commit without this feature


def _old_transfer(tmp_path):
    """transfer.py as it was, on top of today's db/corpus modules."""
    import importlib.util
    from pathlib import Path

    got = subprocess.run(["git", "show", f"{BEFORE}:src/tpk/transfer.py"], capture_output=True, text=True,
                         cwd=Path(__file__).parent)
    if got.returncode != 0:
        pytest.skip("no git history here")
    f = tmp_path / "old_transfer.py"
    f.write_text(got.stdout)
    spec = importlib.util.spec_from_file_location("old_transfer", f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_an_older_bundle_still_imports(w):
    old = _old_transfer(w.tmp)
    m = old.export_bundle(w.client, w.tmp / "old", prefix=w.prefix)
    archive = old.pack_bundle(w.tmp / "old", w.tmp / "old.tar.gz")
    assert "sources" not in m
    transfer.unpack_bundle(archive, w.tmp / "in")
    got = w.imported(w.tmp / "in")
    assert got["loaded_sources"] == [] and _until(lambda: len(w.entries(w.new_prefix)) == 2)


def test_an_older_tpk_refuses_sources_and_loads_a_bundle_without(w):
    old = _old_transfer(w.tmp)
    archive = transfer.pack_bundle(w.export()[0], w.tmp / "new.tar.gz")
    with pytest.raises(old.BadBundle, match=re.escape("['sources-need-a-newer-tpk.tar']")):
        old.unpack_bundle(archive, w.tmp / "in1")
    archive = transfer.pack_bundle(w.export("b2", include_sources=False)[0], w.tmp / "plain.tar.gz")
    old.unpack_bundle(archive, w.tmp / "in2")
    old.import_bundle(w.client, w.tmp / "in2", prefix=w.new_prefix)
    assert _until(lambda: len(w.entries(w.new_prefix)) == 2)


# -- checks the review asked for ---------------------------------------------

def test_errors_of_no_entry_are_exported(w):
    """A line of a file can be in the error of a failed run, and the log does
    not say whether the entry was public then."""
    w.flip(PRIV, "public")
    out, _ = w.export(include_sources=False)
    assert _holds(out, "SyntaxError at") == []
    w.imported(out)
    errors = {r[0] for r in w.client.query(
        f"SELECT error FROM table({w.new_prefix}kg_ingest_log) WHERE status = 'failed'").result_rows}
    assert errors == {"not exported"}


def _twin(w, ref="main"):
    """A private entry of the public one's repository, at the same commit."""
    from dataclasses import replace
    cfg = replace(PUB, ref=ref, visibility="internal")
    ingest.mark_ok(w.client, w.prefix, {entry_key(cfg): w.shas["docs@v1"]}, "t")
    corpus.upsert_entry(w.client, cfg, prefix=w.prefix)
    assert _until(lambda: entry_key(cfg) in w.entries()
                  and entry_key(cfg) in ingest.graph_commits(w.client, w.prefix))


def test_a_private_entry_at_the_same_commit_keeps_the_files_out(w):
    _twin(w)
    plan = {p.entry_key: p for p in transfer.plan_sources(w.client, w.prefix)}["docs@v1"]
    assert not plan.included and plan.reason == "docs@main is at the same commit and is not public"
    out, manifest = w.export()
    assert "sources" not in manifest and _holds(out, "The port is") == []


def test_a_private_entry_at_the_same_commit_that_appears_while_the_export_runs(w):
    """The entry itself stays public and unchanged: only a second look at the
    source plan can find this."""
    real = sources.pack_sources

    def pack(plans, out_file):
        section = real(plans, out_file)
        _twin(w)
        return section
    w.mp.setattr(sources, "pack_sources", pack)
    with pytest.raises(ExportChanged, match="docs@v1"):
        w.export()
    assert list((w.tmp / "bundle").iterdir()) == []


def test_a_bundle_file_that_is_a_link_is_refused(w):
    out, manifest = w.export()
    for name in (sources.SOURCES_FILE, manifest["streams"]["kg_nodes"]["file"]):
        elsewhere = w.tmp / "elsewhere"
        (out / name).rename(elsewhere)
        (out / name).symlink_to(elsewhere)
        _refused(w, out, "is a link")
        (out / name).unlink()
        elsewhere.rename(out / name)


# Two keys, one folder name.
SLASH = RepoConfig(name="rel", ref="a/b", github="o/x", visibility="public")
UNDER = RepoConfig(name="rel", ref="a_b", github="o/y", visibility="public")


@pytest.mark.parametrize("first,second", [(SLASH, UNDER), (UNDER, SLASH)])
def test_an_entry_with_the_folder_of_one_that_is_here_is_refused(w, first, second):
    corpus.upsert_entry(w.client, second, prefix=w.prefix)
    assert _until(lambda: entry_key(second) in w.entries())
    out, _ = w.export(include_sources=False)
    w.here("importer")
    db.ensure_schema(w.client, w.new_prefix)
    corpus.upsert_entry(w.client, first, prefix=w.new_prefix)
    assert _until(lambda: w.entries(w.new_prefix))
    for kw in ({}, {"entries": [entry_key(second)]}, {"entries": [entry_key(second)], "replace": True}):
        with pytest.raises(BadBundle, match="would use the same folder on this server"):
            w.imported(out, **kw)
        assert set(w.entries(w.new_prefix)) == {entry_key(first)}
        assert w.client.query(f"SELECT count() FROM table({w.new_prefix}kg_nodes)").result_rows[0][0] == 0
    # The others can be loaded, and a whole replace leaves no second user.
    w.imported(out, entries=["docs@v1"])
    w.imported(out, replace=True)
    assert _until(lambda: set(w.entries(w.new_prefix)) == {"docs@v1", "code@v1", entry_key(second)})


def test_two_entries_of_a_bundle_with_one_folder_are_refused(w):
    for cfg in (SLASH, UNDER):
        corpus.upsert_entry(w.client, cfg, prefix=w.prefix)
    assert _until(lambda: len(w.entries()) == 4)
    out, _ = w.export(include_sources=False)
    _refused(w, out, "would use the same folder")
    _refused(w, out, "would use the same folder", entries=["rel@a/b", "rel@a_b"])
    w.imported(out, entries=["rel@a/b"])


def test_a_local_entry_of_a_bundle_does_not_get_a_used_folder(w):
    """Without a GitHub source it is given a folder here, which can be taken."""
    corpus.upsert_entry(w.client, RepoConfig(name="rel@a_b", visibility="public"), prefix=w.prefix)
    corpus.upsert_entry(w.client, RepoConfig(name="rel", ref="a_b", visibility="public"), prefix=w.prefix)
    assert _until(lambda: "rel@a_b" in w.entries())
    out, _ = w.export(include_sources=False)
    with pytest.raises(BadBundle):
        w.imported(out)


def test_import_leaves_files_alone_that_an_ingest_is_using(w):
    out, _ = w.export()
    w.here("importer")
    with sources.folder_lock(managed_repo_path(PUB)):
        _refused(w, out, "in use by another")
    assert w.imported(out)["loaded_sources"] == ["docs@v1"]
