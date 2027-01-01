"""Which files in the checkout folder are those of an entry (#111)."""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

import tpk.fetch as fetch_mod
from conftest import requires_timeplus
from source_helpers import commit, git, make_repo
from test_api import _client, _eventually, admin_hdr  # noqa: F401  (fixture)
from test_import_guards import _all, _graph, _post, _quick_signs_of_life, pair  # noqa: F401  (fixtures)
from test_source_transfer import PRIV, PUB, SLASH, UNDER, _until, w  # noqa: F401  (fixture)
from test_sources_api import api  # noqa: F401  (fixture)
from tpk import corpus, db, ingest, sources, transfer
from tpk.config import RepoConfig, entry_key, managed_repo_path
from tpk.sources import SourcesError
from tpk.tools import KnowledgeGraph, SourceUnavailable

ENTRY = RepoConfig(name="docs", github="o/docs", ref="v1")
MOVED = replace(ENTRY, github="o/moved")


@pytest.fixture()
def disk(tmp_path, monkeypatch):
    """Two repositories and an empty checkout folder."""
    remotes = tmp_path / "remotes"
    monkeypatch.setenv("TPK_CHECKOUT_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(fetch_mod, "clone_url", lambda github: str(remotes / github))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return {gh: make_repo(remotes / gh, {"a.py": f"text of {gh}\n"}) for gh in ("o/docs", "o/moved")}


def _record(cfg):
    return managed_repo_path(cfg) / ".git" / "tpk-source.json"


def disk_remote(cfg):
    return Path(fetch_mod.clone_url(cfg.github))


def _text(cfg):
    return (managed_repo_path(cfg) / "a.py").read_text()


# -- whose files they are ----------------------------------------------------

def test_a_checkout_is_that_of_the_entry_it_was_made_for(disk):
    sources.fetch_sources(ENTRY, disk["o/docs"])
    assert sources.is_own(ENTRY) and sources.is_own(replace(ENTRY, github="O/Docs", description="x"))
    assert not sources.is_own(MOVED)
    assert sources.source_state(ENTRY, disk["o/docs"]) == "ok"
    assert sources.source_state(MOVED, None) == sources.source_state(MOVED, disk["o/docs"]) == "foreign"
    # `a/b` and `a_b` have one folder name.
    sources.fetch_sources(replace(SLASH, github="o/docs"), disk["o/docs"])
    assert sources.is_own(replace(SLASH, github="o/docs"))
    assert not sources.is_own(replace(UNDER, github="o/docs"), lambda: disk["o/docs"])


def test_a_checkout_without_a_record_shows_its_repository(disk):
    fetch_mod.fetch_github_repo(ENTRY)
    _record(ENTRY).unlink()
    assert sources.is_own(ENTRY) and not sources.is_own(MOVED)
    # In a shared folder the commit of the graph tells.
    assert not sources.is_own(ENTRY, lambda: None, shared=True)
    assert sources.is_own(ENTRY, lambda: disk["o/docs"], shared=True)
    # The same where the folder name does not say all of the ref.
    slash = replace(SLASH, github="o/docs")
    sources.fetch_sources(slash, disk["o/docs"])
    _record(slash).unlink()
    for commit_, own in ((None, False), ("f" * 40, False), (disk["o/docs"], True)):
        assert sources.is_own(slash, lambda: commit_) is own
        assert sources.source_state(slash, commit_) == ("ok" if own else "foreign")


def test_a_record_counts_for_the_commit_it_was_made_for(disk):
    """Something else can change the checkout later."""
    fetch_mod.fetch_github_repo(ENTRY)
    folder = managed_repo_path(ENTRY)
    commit(folder, {"a.py": "changed\n"})
    git(folder, "remote", "set-url", "origin", str(folder))
    assert not sources.is_own(ENTRY)
    for text in ("{", "[]", "null", '{"entry": 1}'):
        _record(ENTRY).write_text(text)
        assert not sources.is_own(ENTRY)


@pytest.mark.parametrize("plain", [False, True])
def test_an_export_has_only_files_of_the_entry(disk, plain):
    """`rel@a/b` and `rel@a_b` with one repository and commit: the files are of
    the one they were fetched for."""
    at = disk["o/docs"]
    slash, under = (replace(c, github="o/docs") for c in (SLASH, UNDER))
    folder = managed_repo_path(slash)
    if plain:
        folder.mkdir(parents=True)
        (folder / "a.py").write_text("text\n")
        sources._marker_path(folder).write_text(
            json.dumps({"commit": at, "github": "o/docs", "entry": entry_key(slash)}))
    else:
        sources.fetch_sources(slash, at)
    for cfg, own in ((slash, True), (under, False)):
        [plan] = sources.plan_export([cfg], {entry_key(cfg): at})
        assert plan.included is own, plan.reason
        assert own or "not known to" in plan.reason


def test_plain_files_need_a_marker_of_the_entry(disk):
    folder = managed_repo_path(ENTRY)
    folder.mkdir(parents=True)
    (folder / "a.py").write_text("by hand\n")
    assert not sources.is_own(ENTRY)
    local = RepoConfig(name="docs", ref="v1")       # no repository: somebody has put them there
    assert sources.is_own(local) and not sources.is_own(local, named=False)
    marker = sources._marker_path(folder)
    for data, own in (({"commit": "a" * 40, "github": "o/docs"}, True),
                      ({"commit": "a" * 40, "github": "o/docs", "entry": "docs@v1"}, True),
                      ({"commit": "a" * 40, "github": "o/docs", "entry": "docs@v2"}, False),
                      ({"commit": "a" * 40, "github": "o/moved"}, False),
                      ({"commit": 7, "github": "o/docs"}, False), ({}, False)):
        marker.write_text(json.dumps(data))
        assert sources.is_own(ENTRY) is own, data


def test_an_ingest_makes_a_new_checkout_for_another_repository(disk, monkeypatch):
    fetch_mod.fetch_github_repo(ENTRY)
    (managed_repo_path(ENTRY) / "left.py").write_text("left over\n")
    # It cannot be reached: the old files stay, and are not those of the entry.
    with monkeypatch.context() as mp:
        mp.setattr(fetch_mod, "clone_url", lambda github: "/nowhere")
        with pytest.raises(fetch_mod.FetchError):
            fetch_mod.fetch_github_repo(MOVED)
    assert not sources.is_own(MOVED)
    fetch_mod.fetch_github_repo(MOVED)
    assert sources.is_own(MOVED) and _text(MOVED) == "text of o/moved\n"
    assert not (managed_repo_path(MOVED) / "left.py").exists()
    assert [p.name for p in managed_repo_path(MOVED).parent.iterdir()] == ["v1"]
    # The same repository is updated in place, and recorded again.
    new = commit(disk_remote(MOVED), {"a.py": "newer\n"})
    git(disk_remote(MOVED), "tag", "-f", "v1")
    fetch_mod.fetch_github_repo(MOVED)
    assert _text(MOVED) == "newer\n" and json.loads(_record(MOVED).read_text())["commit"] == new


def test_a_marker_never_stands_beside_files_it_is_not_about(disk, monkeypatch):
    folder = managed_repo_path(ENTRY)
    new = folder.with_name("new")
    for d in (folder, new):
        d.mkdir(parents=True)
        (d / "a.py").write_text(d.name)
    marker = sources._marker_path(folder)
    marker.write_text('{"commit": "old"}')
    real, seen = os.rename, []

    def rename(a, b):
        if b == folder:
            seen.append(marker.exists())
            if len(seen) == 1:
                raise OSError("disk full")
        return real(a, b)
    monkeypatch.setattr(sources.os, "rename", rename)
    with pytest.raises(OSError):
        sources.install(new, folder, {"commit": "new"})
    assert seen[0] is False and marker.read_text() == '{"commit": "old"}' and _text(ENTRY) == "v1"
    sources.install(new, folder, {"commit": "new"})
    assert json.loads(marker.read_text()) == {"commit": "new"} and _text(ENTRY) == "new"


def test_files_that_cannot_be_removed_are_an_error(disk, monkeypatch):
    fetch_mod.fetch_github_repo(ENTRY)

    def no(folder):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(sources, "remove_folder", no)
    assert sources.drop_foreign_files(ENTRY, None) is False
    with pytest.raises(SourcesError, match="docs@v1 .*cannot be removed: Permission denied. Nothing was changed"):
        sources.drop_foreign_files(MOVED, None)


# -- a local folder in the checkout folder -----------------------------------

@pytest.mark.parametrize("where", ["proj", "proj/v1", "docs@v2/x"])
def test_a_local_folder_in_the_checkout_folder(disk, tmp_path, where):
    cache = tmp_path / "cache"
    root = cache / where
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "b.py").write_text("own\n")
    (root / "c.py").write_text("own\n")
    kg = KnowledgeGraph(None, repo_paths={"proj": root}, repos={"proj": RepoConfig(name="proj", path=root)})
    assert kg.source_status() == {"proj": True}
    for f in ("c.py", "src/pkg/b.py"):
        assert not sources.is_of_another(root, (root / f).resolve()), f
    # A git checkout of its own makes no difference.
    git(root, "init", "-q")
    assert not sources.is_of_another(root, (root / "src/pkg/b.py").resolve())


def test_each_entry_reads_its_own_folder(disk, tmp_path):
    fetch_mod.fetch_github_repo(ENTRY)
    folder, cache = managed_repo_path(ENTRY), tmp_path / "cache"
    for root in (tmp_path, cache, folder.parent):
        assert sources.is_of_another(root, folder / "a.py")
        assert sources.is_of_another(root, folder / "a.py", [folder])
    for root in (folder, folder / "src"):
        assert not sources.is_of_another(root, folder / "src" / "x.py", [folder])
    # Plain files, known from the registry.
    plain = managed_repo_path(replace(ENTRY, name="plain"))
    plain.mkdir(parents=True)
    assert sources.is_of_another(cache, plain / "a.py", [folder, plain])


# -- against an engine -------------------------------------------------------

def _refused(world, prefix, key="docs@v1", file="guide.md"):
    kg = world.kg(prefix)
    with pytest.raises(SourceUnavailable) as got:
        kg.read_source(key, file, 1, 5)
    assert kg.source_status()[key] is False and "8123" not in str(got.value)
    return str(got.value)


@requires_timeplus
@pytest.mark.parametrize("same", [True, False])
def test_an_entry_that_is_added_again(api, w, same):  # noqa: F811
    cfg = PUB if same else replace(PUB, github="o/moved")
    assert api.post("/api/repos/delete", json={"name": "docs", "ref": "v1", "purge": True}).status_code == 200
    assert _until(lambda: "docs@v1" not in w.entries())
    assert managed_repo_path(PUB).exists()
    assert _post(api, cfg).status_code == 200
    assert managed_repo_path(PUB).exists() is same
    if same:
        assert "8123" in w.kg(w.prefix).read_source("docs@v1", "guide.md", 1, 5)
    else:
        _refused(w, w.prefix)


@requires_timeplus
def test_an_entry_that_gets_another_repository(api, w):  # noqa: F811
    assert _post(api, replace(PUB, github="o/moved")).status_code == 200
    assert not managed_repo_path(PUB).exists()
    _refused(w, w.prefix)


@requires_timeplus
def test_files_that_are_not_known_to_be_its_own_are_not_used(api, w):  # noqa: F811
    corpus.upsert_entry(w.client, replace(PUB, github="o/moved"), prefix=w.prefix)
    assert _until(lambda: w.entries()["docs@v1"].github == "o/moved")
    assert "not known to be of this entry" in _refused(w, w.prefix)
    rows = {x["entry_key"]: x["sources"] for x in api.get("/api/repos").json()}
    assert rows == {"docs@v1": "foreign", "code@v1": "ok"}
    [plan] = [p for p in transfer.plan_sources(w.client, w.prefix) if p.entry_key == "docs@v1"]
    assert not plan.included and plan.reason
    # "Fetch sources" helps.
    sha = make_repo(w.remotes / "o/moved", {"guide.md": "moved\n"})
    w.log(PUB, sha)
    assert _until(lambda: ingest.graph_commits(w.client, w.prefix)["docs@v1"] == sha)
    ingest.fetch_entry_sources(w.client, w.entries()["docs@v1"], w.prefix)
    assert w.kg(w.prefix).read_source("docs@v1", "guide.md", 1, 5) == "moved\n"


@requires_timeplus
def test_the_static_registry_goes_by_the_same_rule(w):  # noqa: F811
    folder = managed_repo_path(PUB)
    for cfg, own in ((PUB, True), (replace(PUB, github="o/moved"), False)):
        kg = KnowledgeGraph(w.client, stream_prefix=w.new_prefix, repo_paths={"docs": folder}, repos={"docs": cfg})
        assert kg.source_status() == {"docs": own}
        if own:
            assert "8123" in kg.read_source("docs", "guide.md", 1, 5)
        else:
            with pytest.raises(SourceUnavailable):
                kg.read_source("docs", "guide.md", 1, 5)


@pytest.fixture()
def moved(w):  # noqa: F811
    """A bundle with `docs@v1`, and an importer that has a checkout of another
    repository in the folder of that name."""
    out, _ = w.export(include_sources=False)
    w.here("importer")
    make_repo(w.remotes / "o/moved", {"guide.md": "The port is 8123.\n"})
    fetch_mod.fetch_github_repo(replace(PUB, github="o/moved"))
    db.ensure_schema(w.client, w.new_prefix)
    return out


@requires_timeplus
@pytest.mark.parametrize("kw", [{}, {"replace": True}, {"entries": ["docs@v1"]}])
def test_an_import_registers_an_entry_when_its_folder_is_its_own(w, moved, kw, monkeypatch):  # noqa: F811
    folder, seen = managed_repo_path(PUB), []
    real = corpus.upsert_entry

    def upsert(client, cfg, **k):
        seen.append((entry_key(cfg), folder.exists()))
        return real(client, cfg, **k)
    monkeypatch.setattr(corpus, "upsert_entry", upsert)
    w.imported(moved, **kw)
    assert ("docs@v1", False) in seen and ("docs@v1", True) not in seen
    assert _until(lambda: "docs@v1" in w.entries(w.new_prefix))
    _refused(w, w.new_prefix)


@requires_timeplus
def test_an_import_that_cannot_make_room_changes_nothing(w, moved, monkeypatch):  # noqa: F811
    def no(folder):
        raise PermissionError(13, "Permission denied")
    before = _all(w)
    with monkeypatch.context() as mp:
        mp.setattr(sources, "remove_folder", no)
        with pytest.raises(SourcesError, match="docs@v1 .*cannot be removed"):
            w.imported(moved, replace=True)
    assert _all(w) == before and w.entries(w.new_prefix) == {}
    w.imported(moved, replace=True)
    assert _until(lambda: "docs@v1" in w.entries(w.new_prefix)) and not managed_repo_path(PUB).exists()


@requires_timeplus
def test_files_are_compared_when_they_are_read_and_the_import_repairs(w, moved, monkeypatch):  # noqa: F811
    """It does not depend on the order of the steps of an import."""
    with monkeypatch.context() as mp:
        mp.setattr(sources, "drop_foreign_files", lambda *a, **k: False)
        w.imported(moved)
    assert managed_repo_path(PUB).exists()
    _refused(w, w.new_prefix)
    w.imported(moved)
    assert not managed_repo_path(PUB).exists()
    _refused(w, w.new_prefix)


@requires_timeplus
def test_an_import_keeps_a_checkout_of_the_entry(w):  # noqa: F811
    out, _ = w.export(include_sources=False)
    w.here("importer")
    db.ensure_schema(w.client, w.new_prefix)
    for cfg in (PUB, PRIV):
        fetch_mod.fetch_github_repo(cfg)
    _record(PRIV).unlink()              # made by an older version
    w.imported(out, replace=True)
    assert "8123" in w.kg().read_source("docs@v1", "guide.md", 1, 5)
    assert w.kg().source_status() == {"docs@v1": True, "code@v1": True}


@requires_timeplus
def test_a_whole_replace_leaves_no_folder_that_two_entries_used(pair):  # noqa: F811
    pair.new_prefix, source = pair.prefix, pair.new_prefix
    # A bundle with `docs@v1` alone.
    db.ensure_schema(pair.client, source)
    corpus.upsert_entry(pair.client, PUB, prefix=source)
    _graph(pair, source, "docs@v1", ["docs1", "docs2"])
    assert _until(lambda: pair.entries(source))
    out = pair.tmp / "one"
    transfer.export_bundle(pair.client, out, prefix=source, include_sources=False)
    db.drop_schema(pair.client, source)
    folder = managed_repo_path(SLASH)
    assert folder.exists()
    transfer.import_bundle(pair.client, out, prefix=pair.prefix, replace=True)
    assert set(pair.entries()) == {"docs@v1"} and not folder.exists()
    # A folder of its own stays for when the entry comes back.
    assert managed_repo_path(PRIV).exists()


@requires_timeplus
def test_a_local_entry_in_the_checkout_folder_reads_its_files(api, w):  # noqa: F811
    root = managed_repo_path(PUB).parent.parent / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "own.py").write_text("own text\n")
    assert _post(api, RepoConfig(name="proj", path=root)).status_code == 200
    kg = w.kg(w.prefix)
    assert kg.read_source("proj", "src/own.py", 1, 5) == "own text\n"
    assert kg.source_status()["proj"] is True
    assert {x["entry_key"]: x["sources"] for x in api.get("/api/repos").json()}["proj"] in ("ok", "unverified")
