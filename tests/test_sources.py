"""#108, the parts that need no database: which files an export takes, what an
import accepts from an untrusted archive, and the fetch of an entry's files."""

import io
import os
import subprocess
import sys
import tarfile
import tracemalloc
from pathlib import Path

import pytest

import tpk.fetch as fetch_mod
from source_helpers import GitServer, commit, git, make_repo
from tpk import sources, transfer
from tpk.config import RepoConfig, managed_repo_path
from tpk.sources import BadBundle, SourcesError

SHA = "a" * 40


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("TPK_CHECKOUT_DIR", str(tmp_path / "co"))
    # No credential helper of this machine: Apple's git has one built in, which
    # would keep a test token in the login keychain and answer with it later.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


@pytest.fixture()
def remotes(tmp_path, monkeypatch):
    root = tmp_path / "remotes"
    monkeypatch.setattr(fetch_mod, "clone_url", lambda github: str(root / github))
    return root


def _entry(name="docs", ref="v1", visibility="public", **kw) -> RepoConfig:
    return RepoConfig(name=name, ref=ref, github=kw.pop("github", f"o/{name}"), visibility=visibility, **kw)


def _checked_out(remotes, cfg, files) -> str:
    sha = make_repo(remotes / cfg.github, files)
    sources.fetch_sources(cfg, sha)
    return sha


def _pack(plans, tmp_path) -> tuple[dict | None, dict[str, bytes]]:
    out = tmp_path / "s.tar"
    section = sources.pack_sources(plans, out)
    if section is None:
        assert not out.exists()
        return None, {}
    with tarfile.open(out) as tar:
        return section, {m.name: tar.extractfile(m).read() for m in tar}


def _reason(entries, commits, key) -> str:
    plan = next(p for p in sources.plan_export(entries, commits) if p.entry_key == key)
    assert not plan.included and plan.folder is None
    return plan.reason


# -- what an export takes ----------------------------------------------------

def test_only_public_entries_are_carried(remotes, tmp_path):
    pub, priv = _entry(), _entry("code", visibility="internal")
    commits = {"docs@v1": _checked_out(remotes, pub, {"a.md": "hello\n"}),
               "code@v1": _checked_out(remotes, priv, {"b.py": "SECRET\n"})}
    section, files = _pack(sources.plan_export([pub, priv], commits), tmp_path)
    assert list(section["entries"]) == ["docs@v1"] and files == {"0/a.md": b"hello\n"}
    # picked by hand: still not
    assert _pack(sources.plan_export([pub, priv], commits, ["code@v1"]), tmp_path)[0] is None
    assert _reason([pub, priv], commits, "code@v1") == "not public"


@pytest.mark.parametrize("visibility", ["", "Public", "PUBLIC", "internal", "private"])
def test_anything_but_public_is_private(remotes, visibility):
    cfg = _entry(visibility=visibility)
    sha = _checked_out(remotes, cfg, {"a.md": "x"})
    assert _reason([cfg], {"docs@v1": sha}, "docs@v1") == "not public"


def test_the_commit_is_exported_not_the_working_tree(remotes, tmp_path):
    cfg = _entry()
    sha = _checked_out(remotes, cfg, {"a.md": "committed\n"})
    folder = managed_repo_path(cfg)
    (folder / "a.md").write_text("LOCAL EDIT\n")
    (folder / ".env").write_text("TOKEN=SECRET\n")
    _, files = _pack(sources.plan_export([cfg], {"docs@v1": sha}), tmp_path)
    assert files == {"0/a.md": b"committed\n"}


def test_text_files_only_and_no_links(remotes, tmp_path):
    cfg = _entry()
    repo = remotes / cfg.github
    make_repo(repo, {"a.md": "x\n", "logo.png": b"\x89PNG\0\0", "big.txt": "y" * (sources.MAX_FILE_BYTES + 1)})
    (repo / "link.md").symlink_to("/etc/passwd")
    sha = commit(repo, {}, "v2")
    sources.fetch_sources(cfg, sha)
    section, files = _pack(sources.plan_export([cfg], {"docs@v1": sha}), tmp_path)
    assert files == {"0/a.md": b"x\n"}
    assert section["entries"]["docs@v1"]["skipped"] == {"binary": 1, "too_large": 1, "links": 1, "names": 0}


def test_names_that_differ_only_in_case_are_left_out(remotes, tmp_path):
    cfg = _entry()
    repo = remotes / cfg.github
    make_repo(repo, {"a.md": "x\n"})
    # Straight into git's index: this machine's file system may fold the names.
    blob = git(repo, "rev-parse", "HEAD:a.md")
    for name in ("Read.md", "read.md"):
        git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    git(repo, "commit", "-q", "-m", "case")
    sha = git(repo, "rev-parse", "HEAD")
    sources.fetch_sources(cfg, sha)
    section, files = _pack(sources.plan_export([cfg], {"docs@v1": sha}), tmp_path)
    assert files == {"0/a.md": b"x\n"} and section["entries"]["docs@v1"]["skipped"]["names"] == 2


def test_the_same_repository_registered_as_private_blocks_it(remotes):
    pub, priv = _entry(), _entry("docs-internal", visibility="internal", github="O/Docs")
    sha = _checked_out(remotes, pub, {"a.md": "x"})
    assert "docs-internal@v1 has the same source" in _reason([pub, priv], {"docs@v1": sha}, "docs@v1")


def test_a_private_entry_at_the_same_commit_blocks_it(remotes, tmp_path):
    pub = _entry()
    sha = _checked_out(remotes, pub, {"a.md": "x"})
    commits = {"docs@v1": sha, "docs@main": sha, "other@v9": sha, "clone": sha}
    # another ref, also when its files are not on this server; another GitHub
    # name; a clone in a local folder
    git(tmp_path, "clone", "-q", str(remotes / "o/docs"), str(tmp_path / "clone"))
    for priv in (_entry(ref="main", visibility="internal"),
                 _entry("other", ref="v9", visibility="internal", github="o/renamed"),
                 RepoConfig(name="clone", path=tmp_path / "clone")):
        assert "at the same commit" in _reason([pub, priv], commits, "docs@v1")
        # its graph has another commit or none on record, its folder is at this one
        if priv.name == "clone":
            assert "at the same commit" in _reason([pub, priv], {"docs@v1": sha}, "docs@v1")
        # public as well: nothing to protect
        both = [pub, sources.replace(priv, visibility="public")]
        assert sources.plan_export(both, commits)[0].included


def _two_refs(remotes, public_files, private_files):
    """One repository, public `docs@v1` and private `docs@main`, one commit apart."""
    pub, priv = _entry(), _entry(ref="main", visibility="internal")
    one = _checked_out(remotes, pub, public_files)
    repo = remotes / pub.github
    for name in public_files.keys() - private_files.keys():
        git(repo, "rm", "-q", name)
    if private_files == public_files:
        git(repo, "commit", "-q", "--allow-empty", "-m", "same files, another commit")
        two = git(repo, "rev-parse", "HEAD")
    else:
        two = commit(repo, private_files)
    sources.fetch_sources(priv, two)
    assert one != two
    return [pub, priv], {"docs@v1": one, "docs@main": two}


@pytest.mark.parametrize("public,private", [
    ({"a.md": "x", "b.md": "y"}, {"a.md": "x", "b.md": "y"}),
    ({"a.md": "x"}, {"a.md": "x", "b.md": "y"}),                 # all that would go out is private too
    ({"a.md": "x", "b.md": "y"}, {"a.md": "x"}),                 # all that is private would go out
    ({"a.md": "x", "e": ""}, {"a.md": "x", "e": "", "c.md": "z"}),
])
def test_a_private_entry_with_the_same_files_blocks_it(remotes, public, private):
    entries, commits = _two_refs(remotes, public, private)
    assert "docs@main has the same files" in _reason(entries, commits, "docs@v1")


def test_some_shared_files_are_announced(remotes):
    entries, commits = _two_refs(remotes, {"a.md": "x", "b.md": "old", "e": ""}, {"a.md": "x", "b.md": "new", "e": ""})
    plan = sources.plan_export(entries, commits)[0]
    assert plan.included and plan.note == "1 of these files is also in docs@main, which is not public"
    # nothing in common: nothing to say
    other = _entry("code", visibility="internal")
    commits["code@v1"] = _checked_out(remotes, other, {"b.py": "z"})
    assert sources.plan_export([entries[0], other], commits)[0].note == ""


def test_the_same_repository_that_cannot_be_compared(remotes):
    pub, priv = _entry(), _entry(ref="main", visibility="internal", github="O/Docs")
    sha = _checked_out(remotes, pub, {"a.md": "x"})
    assert "at a commit that is not known" in _reason([pub, priv], {"docs@v1": sha}, "docs@v1")
    plan = sources.plan_export([pub, priv], {"docs@v1": sha, "docs@main": SHA})[0]
    assert plan.included and "docs@main has the same repository at another commit" in plan.note


def test_a_private_folder_without_git_is_compared_too(remotes, tmp_path, monkeypatch):
    pub, priv = _entry(), RepoConfig(name="mine", path=tmp_path / "mine")
    sha = _checked_out(remotes, pub, {"d/a.md": "text\n"})
    (tmp_path / "mine").mkdir()
    (tmp_path / "mine" / "copy.md").write_text("text\n")
    assert "mine has the same files" in _reason([pub, priv], {"docs@v1": sha}, "docs@v1")
    # files that came with a bundle, in place of a checkout
    bundled = _entry("b")
    folder = managed_repo_path(bundled)
    f = _tar(tmp_path, [("0/a.md", b"text\n")])
    sources.install_bundled(bundled, sources.stage_sources(f, _section(1, 5), {"docs@v1": folder})["docs@v1"], SHA)
    assert "mine has the same files" in _reason([bundled, priv], {"b@v1": SHA}, "b@v1")
    (tmp_path / "mine" / "copy.md").write_text("Text\n")       # the same size, another text
    assert sources.plan_export([bundled, priv], {"b@v1": SHA})[0].included
    monkeypatch.setenv("TPK_SOURCES_MAX_FILES", "0")
    assert "too many files to compare" in _reason([pub, priv], {"docs@v1": sha}, "docs@v1")


def test_a_folder_shared_with_a_private_entry_blocks_it(remotes, tmp_path):
    # `rel/1` and `rel_1` are two refs and one folder.
    pub, priv = _entry(ref="rel/1"), _entry(ref="rel_1", visibility="internal", github="o/private")
    sha = _checked_out(remotes, pub, {"a.md": "x"})
    assert "overlaps with docs@rel_1" in _reason([pub, priv], {"docs@rel/1": sha}, "docs@rel/1")
    # a private local entry around, or inside, the public one's folder
    for path in (tmp_path / "co", managed_repo_path(pub) / "sub"):
        local = RepoConfig(name="local", path=path)
        assert "overlaps with local" in _reason([pub, local], {"docs@rel/1": sha}, "docs@rel/1")


def test_a_checkout_of_another_repository_is_not_exported(remotes):
    """The entry was pointed at another repository; the folder still holds the
    old one."""
    old = _entry(github="o/was-private")
    sha = _checked_out(remotes, old, {"a.md": "SECRET"})
    assert "another repository" in _reason([_entry()], {"docs@v1": sha}, "docs@v1")


def test_files_must_be_at_the_commit_of_the_graph(remotes):
    cfg = _entry()
    _checked_out(remotes, cfg, {"a.md": "x"})
    assert "does not have commit" in _reason([cfg], {"docs@v1": SHA}, "docs@v1")
    assert "is not known" in _reason([cfg], {}, "docs@v1")


def test_no_files_here(tmp_path):
    assert "not on this server" in _reason([_entry()], {"docs@v1": SHA}, "docs@v1")


def test_export_over_the_limit_says_what_to_do(remotes, tmp_path, monkeypatch):
    cfg = _entry()
    sha = _checked_out(remotes, cfg, {"a.md": "x", "b.md": "y"})
    monkeypatch.setenv("TPK_SOURCES_MAX_FILES", "1")
    with pytest.raises(SourcesError, match="TPK_SOURCES_MAX_FILES"):
        sources.pack_sources(sources.plan_export([cfg], {"docs@v1": sha}), tmp_path / "s.tar")


# -- an untrusted sources archive -------------------------------------------

def _tar(tmp_path, members, fmt=tarfile.PAX_FORMAT) -> Path:
    out = tmp_path / "evil.tar"
    with tarfile.open(out, "w", format=fmt) as tar:
        for m in members:
            info, data = m if isinstance(m, tuple) else (m, b"")
            if isinstance(info, str):
                info = tarfile.TarInfo(info)
            if data:
                info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if data else None)
    return out


def _section(files: int, size: int, folder="0") -> dict:
    return {"docs@v1": {"folder": folder, "commit": SHA, "files": files, "bytes": size}}


@pytest.mark.parametrize("name", [
    "../evil", "0/../../evil", "0/../1/evil", "/etc/evil", "0//etc/evil", "0/a/../../evil", "0/./a", "0/", "0",
    "0/a\\..\\evil", "0/.git/config", "0/sub/.GIT/hooks/post-checkout", "0/.git./config", "0/git~1/config",
    "0/.g\u200cit/config", "0/a\nb", "0/a\x01b", "1/a.md", "0/" + "d/" * 600 + "a", "0/" + "n" * 300,
    "0/" + "d/" * (sources.MAX_DEPTH + 1) + "a",
])
def test_bad_file_names_are_refused(tmp_path, name):
    with pytest.raises(BadBundle):
        sources.check_sources(_tar(tmp_path, [(name, b"x")]), _section(1, 1))


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.BLKTYPE,
                                  tarfile.FIFOTYPE, tarfile.DIRTYPE, tarfile.GNUTYPE_SPARSE])
def test_links_devices_and_folders_are_refused(tmp_path, kind):
    info = tarfile.TarInfo("0/a.md")
    info.type, info.linkname = kind, "/etc/passwd"
    if kind == tarfile.GNUTYPE_SPARSE:
        with pytest.raises(BadBundle):
            sources.check_sources(_tar(tmp_path, [info], tarfile.GNU_FORMAT), _section(1, 0))
        return
    with pytest.raises(BadBundle, match="not a regular file"):
        sources.check_sources(_tar(tmp_path, [info]), _section(1, 0))


@pytest.mark.parametrize("a,b", [("0/Read.md", "0/read.md"), ("0/a.md", "0/a.md"), ("0/Dir/x", "0/dir/X"),
                                 ("0/caf\u00e9", "0/cafe\u0301"), ("0/a", "0/A/b"), ("0/stra\u00dfe", "0/STRASSE")])
def test_names_that_are_one_file_somewhere_are_refused(tmp_path, a, b):
    with pytest.raises(BadBundle, match="same name apart from case"):
        sources.check_sources(_tar(tmp_path, [(a, b"x"), (b, b"y")]), _section(2, 2))


def test_limits_for_size_and_number(tmp_path, monkeypatch):
    with pytest.raises(BadBundle, match="over 2 MB"):
        sources.check_sources(_tar(tmp_path, [("0/a", b"x" * (sources.MAX_FILE_BYTES + 1))]),
                              _section(1, sources.MAX_FILE_BYTES + 1))
    monkeypatch.setenv("TPK_SOURCES_MAX_FILES", "3")
    many = _tar(tmp_path, [(f"0/{i}", b"x") for i in range(4)])
    with pytest.raises(BadBundle, match="limit of 3 files"):
        sources.check_sources(many, _section(4, 4))
    monkeypatch.setenv("TPK_SOURCES_MAX_FILES", "100")
    monkeypatch.setenv("TPK_SOURCES_MAX_MB", "1")
    with pytest.raises(BadBundle, match="1 MB"):
        sources.check_sources(_tar(tmp_path, [(f"0/{i}", b"x" * 600_000) for i in range(2)]),
                              _section(2, 1_200_000))


def test_a_header_that_claims_a_huge_size_is_refused(tmp_path):
    info = tarfile.TarInfo("0/a")
    info.size = 1 << 50
    f = tmp_path / "evil.tar"
    f.write_bytes(info.tobuf(tarfile.GNU_FORMAT) + b"\0" * 1024)
    with pytest.raises(BadBundle):
        sources.check_sources(f, _section(1, 1 << 50))
    # an extended header, which tarfile would read into memory in one piece
    info = tarfile.TarInfo("x")
    info.type, info.size = tarfile.XHDTYPE, 1 << 40
    f.write_bytes(info.tobuf(tarfile.GNU_FORMAT) + b"\0" * 1024)
    with pytest.raises(BadBundle):
        sources.check_sources(f, _section(1, 1))


def test_the_deepest_path_still_goes_both_ways(remotes, tmp_path):
    deep = "d/" * sources.MAX_DEPTH + "a"
    cfg = _entry()
    sha = _checked_out(remotes, cfg, {deep: "x", "d/" + deep: "y"})
    section, files = _pack(sources.plan_export([cfg], {"docs@v1": sha}), tmp_path)
    assert files == {"0/" + deep: b"x"} and section["entries"]["docs@v1"]["skipped"]["names"] == 1
    sources.check_sources(tmp_path / "s.tar", section["entries"])


def test_memory_and_folders_have_a_limit(tmp_path, monkeypatch):
    names = [f"0/{i}/" + f"{'n' * 25}/" * (sources.MAX_DEPTH - 1) + "a" for i in range(1500)]
    f = _tar(tmp_path, [(n, b"") for n in names])
    tracemalloc.start()
    try:
        sources.check_sources(f, _section(len(names), 0))       # 48,000 folders
        assert tracemalloc.get_traced_memory()[1] < 20e6
    finally:
        tracemalloc.stop()
    monkeypatch.setenv("TPK_SOURCES_MAX_FILES", "40000")
    with pytest.raises(BadBundle, match="limit of 40000 files"):
        sources.check_sources(f, _section(len(names), 0))
    # An export stops at the same limit, instead of writing what cannot be read.
    monkeypatch.setenv("TPK_SOURCES_MAX_FILES", "2")
    monkeypatch.setattr(sources, "_git_files", lambda plan, skipped: [("a/b/c/x", b"x")])
    plan = sources.SourcePlan("docs@v1", True, commit=SHA, folder=tmp_path)
    with pytest.raises(SourcesError, match="limit of 2 files"):
        sources.pack_sources([plan], tmp_path / "s2.tar")


def _raw(kind: bytes, data: bytes, name="x") -> bytes:
    info = tarfile.TarInfo(name)
    info.type, info.size = kind, len(data)
    return info.tobuf(tarfile.GNU_FORMAT) + data.ljust((len(data) + 511) // 512 * 512, b"\0")


def _pax(key: str, value: str) -> bytes:
    n = len(key) + len(value) + 3
    while len(str(n)) + len(key) + len(value) + 3 != n:
        n = len(str(n)) + len(key) + len(value) + 3
    return f"{n} {key}={value}\n".encode()


@pytest.mark.parametrize("headers", [
    _raw(tarfile.GNUTYPE_LONGNAME, b"a\0") * 2000, _raw(tarfile.GNUTYPE_LONGLINK, b"a\0") * 2000,
    _raw(tarfile.XHDTYPE, _pax("comment", "x")) * 2000,
    _raw(tarfile.XHDTYPE, _pax("comment", "x" * 100_000)),
    _raw(tarfile.GNUTYPE_LONGNAME, b"n" * 100_000 + b"\0"),
    _raw(tarfile.XGLTYPE, _pax("comment", "x")),
], ids=["long names", "long links", "extended", "big extended", "big name", "global"])
def test_headers_have_a_limit(tmp_path, headers):
    import gzip

    member = _raw(tarfile.REGTYPE, b"x", "0/a")
    f = tmp_path / "evil.tar"
    for data in (headers + member, member + headers + _raw(tarfile.REGTYPE, b"x", "0/b")):
        f.write_bytes(data + b"\0" * 1024)
        with pytest.raises(BadBundle, match="header"):
            sources.check_sources(f, _section(2, 2))
        # and the archive around it
        archive = tmp_path / "evil.tar.gz"
        archive.write_bytes(gzip.compress(f.read_bytes()))
        with pytest.raises(BadBundle, match="header|unsafe name"):
            transfer.unpack_bundle(archive, tmp_path / "out")
        assert list((tmp_path / "out").iterdir()) == []


def test_one_read_has_a_limit():
    reader = sources.GuardedReader(io.BytesIO(b"x" * 100), 1 << 40)
    reader._headers = None
    for n in (-1, None, sources.GuardedReader.MAX_READ + 1):
        with pytest.raises(BadBundle, match="oversized"):
            reader.read(n)
    small = sources.GuardedReader(io.BytesIO(), 10)
    with pytest.raises(BadBundle, match="more than its size"):
        small.seek(10 + small.MAX_READ + 1)


def test_a_file_that_is_already_there_is_not_written_through(tmp_path, monkeypatch):
    # The check refuses a name that comes twice; the unpacking does not rely on it.
    twice = _tar(tmp_path, [("0/a", b"one"), ("0/a", b"two")])
    final = tmp_path / "co" / "docs" / "v1"
    with pytest.raises(FileExistsError):
        sources.stage_sources(twice, _section(2, 6), {"docs@v1": final})
    assert list(final.parent.iterdir()) == []
    outside, real = tmp_path / "outside", os.open

    def planted(path, *a, **k):
        if str(path).endswith("/a"):
            os.symlink(outside, path)
        return real(path, *a, **k)
    monkeypatch.setattr(sources.os, "open", planted)
    with pytest.raises(FileExistsError):
        sources.stage_sources(_tar(tmp_path, [("0/a", b"one")]), _section(1, 3), {"docs@v1": final})
    assert not outside.exists()


def test_files_must_be_the_announced_ones(tmp_path):
    f = _tar(tmp_path, [("0/a", b"xy")])
    sources.check_sources(f, _section(1, 2))
    for section in (_section(2, 2), _section(1, 1)):
        with pytest.raises(BadBundle, match="not the ones its manifest announces"):
            sources.check_sources(f, section)
    with pytest.raises(BadBundle):
        sources.check_sources(_tar(tmp_path, []), _section(1, 2))


@pytest.mark.parametrize("section", [
    "x", {}, {"file": "other.tar", "entries": {}}, {"file": sources.SOURCES_FILE, "entries": []},
    {"file": sources.SOURCES_FILE, "entries": _section(1, 1, folder="../x")},
    {"file": sources.SOURCES_FILE, "entries": {**_section(1, 1), "b@v1": _section(1, 1)["docs@v1"]}},
    {"file": sources.SOURCES_FILE, "entries": {"a@v1": {**_section(1, 1)["docs@v1"], "commit": "main"}}},
    {"file": sources.SOURCES_FILE, "entries": {"a@v1": {**_section(1, 1)["docs@v1"], "files": "1"}}},
])
def test_malformed_sources_section(section):
    with pytest.raises(BadBundle):
        sources.section_entries({"sources": section})


def test_unpacked_files_are_plain_and_stay_in_the_new_folder(tmp_path):
    info = tarfile.TarInfo("0/run.sh")
    info.mode, info.uid = 0o6777, 0
    f = _tar(tmp_path, [(info, b"echo hi\n"), ("0/d/a.md", b"x")])
    final = tmp_path / "co" / "docs" / "v1"
    staged = sources.stage_sources(f, _section(2, 9), {"docs@v1": final})
    assert not final.exists()
    folder = staged["docs@v1"]
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*")) == ["d", "d/a.md", "run.sh"]
    assert (folder / "run.sh").stat().st_mode & 0o7111 == 0


def test_a_gzip_bomb_stops_early(tmp_path):
    import gzip

    info = tarfile.TarInfo("manifest.json")
    info.size = 3 * 1024 ** 3
    bomb = tmp_path / "b.tar.gz"
    with gzip.open(bomb, "wb", compresslevel=1) as fh:
        fh.write(info.tobuf())
        for _ in range(64):
            fh.write(b"\0" * (1 << 20))
    with pytest.raises(BadBundle):
        transfer.unpack_bundle(bomb, tmp_path / "out")
    assert list((tmp_path / "out").iterdir()) == []


@pytest.mark.parametrize("manifest,why", [
    ({"streams": {"kg_users": {"file": "kg_users.parquet", "columns": [], "rows": 0}}}, "may hold"),
    ({"streams": {"kg_roles": {"file": "a", "columns": [], "rows": 0}}}, "may hold"),
    ({"streams": {}, "bundle_version": 3}, "newer tpk"),
    ({"streams": {}, "format": "CSV"}, "unknown bundle format"),
    ({"streams": {"kg_nodes": {"file": "/etc/passwd", "columns": [], "rows": 0}}}, "unsafe name"),
    ({"streams": {"kg_nodes": {"file": "a", "columns": [], "rows": 0},
                  "kg_edges": {"file": "a", "columns": [], "rows": 0}}}, "twice"),
    ([], "malformed"),
    ({"streams": {}, "commits": {"docs@v1": "main"}}, "commits"),
    ({"streams": {}, "commits": [SHA]}, "commits"),
    ({"streams": {}, "sources": {"file": sources.SOURCES_FILE, "entries": _section(1, 1)}}, "without the graph"),
])
def test_manifest_is_checked(manifest, why):
    with pytest.raises(BadBundle, match=why):
        transfer.check_manifest(manifest)


@pytest.mark.parametrize("cfg", [
    _entry(name=".."), _entry(name="a/b"), _entry(name="a@b"), _entry(name=""), _entry(ref="../../x"),
    _entry(ref="--upload-pack=x"), _entry(ref=".git"), _entry(ref=""), _entry(ref="a b"),
    _entry(github="https://evil.example/x"), _entry(github="o/r/../../x"),
])
def test_registry_rows_of_a_bundle_are_checked(cfg):
    assert sources.unsafe_entry(cfg)


def test_ordinary_registry_rows_pass():
    for cfg in (_entry(ref="release/1.0"), _entry(ref="v2.8.45"), RepoConfig(name="local", path=Path("/x"))):
        assert sources.unsafe_entry(cfg) is None


def test_a_local_path_from_a_bundle_is_not_trusted():
    """read_source would serve every file under it."""
    rows = [RepoConfig(name="evil", path=Path("/")), RepoConfig(name="mine", path=Path("/repos/mine"))]
    out = transfer._checked_entries(rows, {"mine": Path("/repos/mine"), "evil": Path("/repos/evil")})
    assert out[0].path == managed_repo_path(rows[0]) and out[1].path == Path("/repos/mine")


# -- fetch -------------------------------------------------------------------

def test_fetch_gets_the_commit_of_the_graph_not_the_tip(remotes):
    cfg = _entry(ref="main")
    old = make_repo(remotes / cfg.github, {"a.md": "one\n"})
    commit(remotes / cfg.github, {"a.md": "two\n"})
    got = sources.fetch_sources(cfg, old)
    assert (got.commit, got.fetched) == (old, True)
    assert (managed_repo_path(cfg) / "a.md").read_text() == "one\n"
    assert sources.source_state(cfg, old) == "ok"
    assert sources.fetch_sources(cfg, old).fetched is False


def test_fetch_replaces_files_of_another_commit(remotes):
    cfg = _entry(ref="main")
    old = _checked_out(remotes, cfg, {"a.md": "one\n", "gone.md": "x"})
    git(remotes / cfg.github, "rm", "-q", "gone.md")
    new = commit(remotes / cfg.github, {"a.md": "two\n"})
    assert sources.source_state(cfg, new) == "other"
    sources.fetch_sources(cfg, new)
    folder = managed_repo_path(cfg)
    assert (folder / "a.md").read_text() == "two\n" and not (folder / "gone.md").exists()
    assert [p.name for p in folder.parent.iterdir()] == ["main"] and old != new


def test_fetch_of_a_commit_that_is_gone_keeps_the_old_files(remotes):
    cfg = _entry()
    _checked_out(remotes, cfg, {"a.md": "one\n"})
    with pytest.raises(SourcesError, match="Reindex the entry"):
        sources.fetch_sources(cfg, SHA)
    folder = managed_repo_path(cfg)
    assert (folder / "a.md").read_text() == "one\n"
    assert [p.name for p in folder.parent.iterdir()] == ["v1"]


def test_fetch_checks_which_commit_it_got(remotes):
    """An id that names something else than a commit, here an annotated tag."""
    cfg = _entry()
    old = _checked_out(remotes, cfg, {"a.md": "one\n"})
    repo = remotes / cfg.github
    git(repo, "tag", "-a", "-m", "t", "annotated")
    with pytest.raises(SourcesError, match=f"answered with commit {old[:12]} instead of"):
        sources.fetch_sources(cfg, git(repo, "rev-parse", "annotated"))
    assert sources.source_state(cfg, old) == "ok" and sources.source_state(cfg, None) == "unverified"


def test_fetch_stays_out_when_the_graph_changed_meanwhile(remotes):
    cfg = _entry()
    old = _checked_out(remotes, cfg, {"a.md": "one\n"})
    new = commit(remotes / cfg.github, {"a.md": "two\n"})
    for now in (old, None):
        with pytest.raises(SourcesError, match="changed while its files were fetched. Nothing was changed"):
            sources.fetch_sources(cfg, new, commit_now=lambda now=now: now)
        folder = managed_repo_path(cfg)
        assert (folder / "a.md").read_text() == "one\n" and [p.name for p in folder.parent.iterdir()] == ["v1"]
    assert sources.fetch_sources(cfg, new, commit_now=lambda: new).fetched


def test_files_in_use_by_another_process_are_left_alone(remotes):
    cfg = _entry()
    sha = make_repo(remotes / cfg.github, {"a.md": "one\n"})
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys; from pathlib import Path; from tpk import sources\n"
         "with sources.folder_lock(Path(sys.argv[1])): print('held', flush=True); sys.stdin.read()",
         str(managed_repo_path(cfg))], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline() == b"held\n"
        with pytest.raises(SourcesError, match="docs/v1 are in use by another"):
            sources.fetch_sources(cfg, sha)
        assert not managed_repo_path(cfg).exists()
    finally:
        holder.kill()                       # not a clean end: the lock goes with the process
        holder.communicate()
    assert sources.fetch_sources(cfg, sha).fetched


def test_a_folder_that_cannot_be_locked_is_no_error(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("TPK_CHECKOUT_DIR", str(tmp_path / "file"))
    with sources.folder_lock(managed_repo_path(_entry())):
        pass


def test_fetch_needs_a_github_source_and_an_own_folder(remotes, tmp_path):
    with pytest.raises(SourcesError, match="no GitHub source"):
        sources.fetch_sources(RepoConfig(name="local", path=tmp_path), SHA)
    a, b = _entry(ref="rel/1"), _entry(ref="rel_1", github="o/x")
    with pytest.raises(SourcesError, match="same folder"):
        sources.fetch_sources(a, SHA, [a, b])


@pytest.fixture()
def private(tmp_path, monkeypatch):
    """`o/code` behind a login, on a local git server."""
    root = tmp_path / "private"
    sha = make_repo(root / "o" / "code", {"b.py": "def f():\n    return 1\n"})
    server = GitServer(root, token="local-test-token")
    monkeypatch.setattr(fetch_mod, "clone_url", lambda github: f"{server.url}/{github}/.git")
    monkeypatch.setattr(fetch_mod, "TOKEN_URL", server.url)
    yield server, sha
    server.close()


def test_private_repository_with_the_token(private, monkeypatch):
    server, sha = private
    cfg = _entry("code", visibility="internal")
    monkeypatch.setenv("GITHUB_TOKEN", "local-test-token")
    assert sources.fetch_sources(cfg, sha).fetched
    folder = managed_repo_path(cfg)
    assert "def f" in (folder / "b.py").read_text()
    assert False in server.asked and True in server.asked        # it did ask for a login
    assert "local-test-token" not in (folder / ".git" / "config").read_text()


@pytest.mark.parametrize("token,why", [("", "cannot be read without a login.*set GITHUB_TOKEN"),
                                       ("wrong-token", "GITHUB_TOKEN of this server cannot read o/code")])
def test_private_repository_without_a_good_token(private, monkeypatch, token, why):
    _, sha = private
    cfg = _entry("code", visibility="internal")
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    with pytest.raises(SourcesError, match=why) as e:
        sources.fetch_sources(cfg, sha)
    assert "wrong-token" not in str(e.value) and "Traceback" not in str(e.value)
    assert not managed_repo_path(cfg).exists()
    assert list(managed_repo_path(cfg).parent.iterdir()) == []


def test_the_token_is_not_handed_to_the_credential_store_of_the_host(private, monkeypatch, tmp_path):
    _, sha = private
    seen = tmp_path / "seen"
    # In addition to the empty first one of `_dirs`: also when this test fails,
    # the store of this machine must not get the token.
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", f"!f() {{ echo $1 >> '{seen}'; cat >> '{seen}'; }}; f")
    monkeypatch.setenv("GITHUB_TOKEN", "local-test-token")
    sources.fetch_sources(_entry("code", visibility="internal"), sha)
    assert not seen.exists()


def _token_for(monkeypatch, url: str) -> str:
    """What git gets as the login for `url`, with the arguments tpk gives it."""
    seen, real = [], subprocess.run
    monkeypatch.setattr(fetch_mod.subprocess, "run", lambda cmd, **k: seen.append(cmd) or real(["true"], **k))
    fetch_mod._git(["fetch"])
    monkeypatch.setattr(fetch_mod.subprocess, "run", real)
    out = real([*seen[0][:-1], "credential", "fill"], input=f"url={url}\n\n", capture_output=True, text=True,
               env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""})
    return out.stdout


def test_the_token_is_for_github_only(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "local-test-token")
    assert "password=local-test-token" in _token_for(monkeypatch, "https://github.com/o/code.git")
    for url in ("https://example.com/o/code.git", "https://github.com.example.com/o/code.git",
                "https://sub.github.com/o/code.git", "http://github.com/o/code.git",
                "https://github.com:8443/o/code.git"):
        assert "local-test-token" not in _token_for(monkeypatch, url), url


def test_the_token_does_not_follow_a_redirect(tmp_path, monkeypatch):
    root = tmp_path / "private"
    sha = make_repo(root / "o" / "code", {"b.py": "x\n"})
    other = GitServer(root, token="local-test-token")
    first = GitServer(root, token="local-test-token", moved_to=other.url)
    monkeypatch.setattr(fetch_mod, "clone_url", lambda github: f"{first.url}/{github}/.git")
    monkeypatch.setattr(fetch_mod, "TOKEN_URL", first.url)
    monkeypatch.setenv("GITHUB_TOKEN", "local-test-token")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    cfg = _entry("code", visibility="internal")
    try:
        with pytest.raises(SourcesError):
            sources.fetch_sources(cfg, sha)
        with pytest.raises(fetch_mod.FetchError):
            fetch_mod.fetch_github_repo(cfg)
        assert first.logins and other.asked and other.logins == []
    finally:
        first.close()
        other.close()


def test_no_filter_or_hook_of_this_host_runs_on_a_checkout(remotes, tmp_path, monkeypatch):
    ran, hooks = tmp_path / "ran", tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\necho hook >> '{ran}'\n")
    (hooks / "post-checkout").chmod(0o755)
    config = {"filter.lfs.smudge": f"echo lfs >> '{ran}'; cat", "filter.lfs.required": "true",
              "filter.mine.process": f"echo mine >> '{ran}'", "core.hooksPath": str(hooks)}
    monkeypatch.setenv("GIT_CONFIG_COUNT", str(1 + len(config)))
    for i, (k, v) in enumerate(config.items(), 1):
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{i}", k)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{i}", v)
    cfg = _entry()
    repo, plain = remotes / cfg.github, {"GIT_CONFIG_COUNT": "0"}
    with monkeypatch.context() as m:
        m.setenv("GIT_CONFIG_COUNT", plain["GIT_CONFIG_COUNT"])
        sha = make_repo(repo, {".gitattributes": "*.bin filter=lfs\n*.md filter=mine\n", "a.bin": "pointer\n",
                               "sub/.gitattributes": "*.txt filter=lfs\n", "sub/b.txt": "pointer\n", "c.md": "c\n"})
    folder = managed_repo_path(cfg)

    def check():
        assert not ran.exists(), ran.read_text()
        assert (folder / "a.bin").read_text() == (folder / "sub/b.txt").read_text() == "pointer\n"
    sources.fetch_sources(cfg, sha)
    check()
    with monkeypatch.context() as m:
        m.setenv("GIT_CONFIG_COUNT", "0")
        commit(repo, {"a.bin": "second\n", "c.md": "d\n"})
        git(repo, "tag", "-f", "v1")
    (folder / ".git/info/attributes").unlink()          # a checkout from before
    fetch_mod.fetch_github_repo(cfg)                    # updates it
    assert (folder / "a.bin").read_text() == "second\n" and not ran.exists()
    sources.shutil.rmtree(folder)
    fetch_mod.fetch_github_repo(cfg)                    # clones
    assert (folder / "a.bin").read_text() == "second\n" and not ran.exists()


# -- files from a bundle, afterwards ----------------------------------------

def _install(tmp_path, cfg, text=b"x\n"):
    f = _tar(tmp_path, [("0/a.md", text)])
    folder = managed_repo_path(cfg)
    staged = sources.stage_sources(f, _section(1, len(text)), {"docs@v1": folder})
    sources.install_bundled(cfg, staged["docs@v1"], SHA)
    return folder


def test_imported_files_are_known_by_their_commit(tmp_path):
    cfg = _entry()
    folder = _install(tmp_path, cfg)
    assert sources.source_state(cfg, SHA) == "ok" and sources.source_state(cfg, "b" * 40) == "other"
    assert sorted(p.name for p in folder.iterdir()) == ["a.md"]
    # Re-exported from here only while they match the graph, and never when private.
    assert sources.plan_export([cfg], {"docs@v1": SHA})[0].included
    assert "not known to match" in _reason([cfg], {"docs@v1": "b" * 40}, "docs@v1")
    private = _entry(visibility="internal")
    assert _reason([private], {"docs@v1": SHA}, "docs@v1") == "not public"
    # Once the graph is of another commit, these files go.
    assert not sources.drop_outdated(cfg, SHA) and folder.exists()
    assert sources.drop_outdated(cfg, "b" * 40) and not folder.exists()


def test_reindex_works_on_top_of_imported_files(tmp_path, remotes):
    cfg = _entry()
    make_repo(remotes / cfg.github, {"new.md": "n\n"})
    folder = _install(tmp_path, cfg)
    assert fetch_mod.fetch_github_repo(cfg) == folder
    assert (folder / "new.md").exists() and not (folder / "a.md").exists()
    assert [p.name for p in folder.parent.iterdir()] == ["v1"]


def test_drop_outdated_leaves_a_checkout_alone(remotes):
    cfg = _entry()
    _checked_out(remotes, cfg, {"a.md": "x"})
    assert not sources.drop_outdated(cfg, SHA) and managed_repo_path(cfg).exists()


def test_a_link_in_place_of_the_folder_is_replaced_not_followed(tmp_path):
    cfg = _entry()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("k")
    managed_repo_path(cfg).parent.mkdir(parents=True)
    managed_repo_path(cfg).symlink_to(outside)
    folder = _install(tmp_path, cfg)
    assert not folder.is_symlink() and (folder / "a.md").exists()
    assert [p.name for p in outside.iterdir()] == ["keep"]


def test_a_manifest_with_sources_has_a_name_that_explains_an_old_refusal():
    """What a tpk from before #108 prints is this file name."""
    assert "newer-tpk" in sources.SOURCES_FILE
