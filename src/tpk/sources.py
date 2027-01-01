"""Source files that travel with a corpus, or are fetched for it (#108).

A corpus bundle holds the graph. `read_source` also needs the text, at the
commit the graph was made from (its start lines are wrong for any other). A
deployment that only imported a corpus gets the text in one of two ways:

* the export carries the text files of PUBLIC entries (`plan_export`,
  `pack_sources` here; `check_sources`, `stage_sources` on import);
* `fetch_sources` gets an entry's checkout from GitHub with this deployment's
  own access, without a new ingest.

Three rules shape this module:

* The sources of an entry that is not public never go into a bundle. There is
  no option for it, and in doubt an entry is left out, with a reason.
* A bundle is untrusted. Its files are checked in full before the first one is
  written, are written as plain non-executable files into a new folder, and
  never include anything git would read as configuration.
* The files of an entry are replaced only by those of the commit its graph is
  known to be from (`ingest.graph_commits`), and only under `folder_lock`.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import unicodedata
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from tpk import fetch
from tpk.config import (
    RepoConfig, checkout_root, entry_key, managed_repo_path, resolved_repo_path, sources_max_bytes,
    sources_max_files,
)

# The name is the message a tpk from before #108 shows when it refuses an
# archive with sources: "archive contains files the manifest does not list:
# ['sources-need-a-newer-tpk.tar']".
SOURCES_FILE = "sources-need-a-newer-tpk.tar"
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PATH_BYTES = 1024
MAX_NAME_BYTES = 255
MAX_DEPTH = 32                  # folders above a file
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_GITHUB_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


class BadBundle(ValueError):
    """The archive is not a bundle this version will load."""


class SourcesError(RuntimeError):
    """Written for the person who started the export or the fetch."""


# -- names ------------------------------------------------------------------

def _is_git_dir_name(part: str) -> bool:
    """`.git`, also in the spellings a file system may fold onto it."""
    plain = "".join(c for c in unicodedata.normalize("NFKC", part) if unicodedata.category(c) != "Cf")
    return plain.rstrip(" .").casefold() in (".git", "git~1")


def unsafe_path(path: str) -> str | None:
    """Why `path` may not be a file inside an entry's folder; None if it may."""
    if not isinstance(path, str) or not path:
        return "is empty"
    if path.startswith("/"):
        return "is absolute"
    if any(unicodedata.category(c) in ("Cc", "Cs") for c in path) or "\\" in path:
        return "has characters that are not allowed"
    raw = path.encode()
    if len(raw) > MAX_PATH_BYTES:
        return "is too long"
    if path.count("/") > MAX_DEPTH:
        return f"is more than {MAX_DEPTH} folders deep"
    for part in path.split("/"):
        if part in ("", ".", ".."):
            return "leaves its folder"
        if _is_git_dir_name(part):
            return "names a git folder"
        if len(part.encode()) > MAX_NAME_BYTES:
            return "is too long"
    return None


def _fold(path: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


class PathSet:
    """The paths of one entry, to find those that are one file on a file system
    that ignores case (or Unicode form), and a file where another path needs a
    folder. Keeps 16 bytes per file and per folder, never the paths: how much
    memory a bundle takes depends on their number alone."""

    def __init__(self):
        self.files: set[bytes] = set()
        self.folders: set[bytes] = set()

    @staticmethod
    def _key(folded: str) -> bytes:
        return hashlib.blake2b(folded.encode(), digest_size=16).digest()

    def add(self, path: str) -> bool:
        """False: `path` collides with one added before."""
        folded = _fold(path)
        key, free = self._key(folded), True
        if key in self.files or key in self.folders:
            free = False
        self.files.add(key)
        while "/" in folded:
            folded = folded.rpartition("/")[0]
            parent = self._key(folded)
            if parent in self.files:
                free = False
            if parent in self.folders:
                break               # and so are all above it
            self.folders.add(parent)
        return free


def colliding(paths) -> set[str]:
    """Every path of a pair that collides (see PathSet)."""
    by_key: dict[bytes, list[str]] = {}
    seen = PathSet()
    for p in paths:
        by_key.setdefault(PathSet._key(_fold(p)), []).append(p)
        seen.add(p)
    return {p for key, ps in by_key.items() if len(ps) > 1 or key in seen.folders for p in ps}


def unsafe_entry(cfg: RepoConfig) -> str | None:
    """Why a registry row from a bundle may not be loaded; None if it may.
    `name` and `ref` become folder names, `github` becomes a URL that is asked
    for with this deployment's token."""
    name, ref = cfg.name, cfg.ref
    if not name or name in (".", "..") or "/" in name or "@" in name or unsafe_path(name):
        return f"entry name {name!r} is not allowed"
    if ref and (ref.startswith("-") or unsafe_path(ref) or any(c.isspace() for c in ref)
                or any(p.startswith(".") for p in ref.split("/"))):
        return f"ref {ref!r} of {name!r} is not allowed"
    if cfg.github and not _GITHUB_RE.match(cfg.github):
        return f"GitHub source {cfg.github!r} of {name!r} is not org/repo"
    if cfg.github and not ref:
        return f"{name!r} has a GitHub source but no ref"
    return None


# -- which commit is on disk ------------------------------------------------

def parse_commit(git_sha: str | None) -> str | None:
    """The commit in a `kg_ingest_log.git_sha` value ("<sha> (<ref>)")."""
    first = (git_sha or "").split(" ", 1)[0]
    return first if _COMMIT_RE.match(first) else None


def _marker_path(folder: Path) -> Path:
    # Beside the folder, not in it. "@" is not allowed in a ref, so no entry's
    # folder can have this name.
    return folder.with_name(folder.name + "@source.json")


def _read_json(file: Path) -> dict:
    try:
        data = json.loads(file.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_marker(folder: Path) -> dict:
    return _read_json(_marker_path(folder))


def folder_commit(folder: Path) -> str | None:
    """The commit of the files in `folder`, without starting git (the Manage
    tab asks for every entry every few seconds). None: not known."""
    git = folder / ".git"
    if not git.exists():
        commit = _read_marker(folder).get("commit")
        return parse_commit(commit) if isinstance(commit, str) else None
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return parse_commit(head)
        ref = head[5:]
        if (git / ref).is_file():
            return parse_commit((git / ref).read_text().strip())
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return parse_commit(line)
    except (OSError, UnicodeDecodeError):
        pass
    return None


def has_files(folder) -> bool:
    """A checkout is there. Docker creates an EMPTY directory for a missing
    bind-mount source and a failed fetch can leave only `.git`, so neither
    counts."""
    try:
        return any(not p.name.startswith(".") for p in Path(folder).iterdir())
    except OSError:
        return False


def source_state(cfg: RepoConfig, graph_commit: str | None) -> str:
    """missing | ok | other (files of another commit than the graph) |
    unverified (files are there, one of the two commits is not known) |
    foreign (files that are not known to be of this entry: they are not used)."""
    folder = resolved_repo_path(cfg)
    if not has_files(folder):
        return "missing"
    if not is_own(cfg, lambda: graph_commit):
        return "foreign"
    on_disk = folder_commit(folder)
    if not on_disk or not graph_commit:
        return "unverified"
    return "ok" if on_disk == graph_commit else "other"


# -- whose files they are ---------------------------------------------------
#
# Every checkout and every set of files from a bundle records its entry. Before
# files are read from a folder (`read_source`, an export), `is_own` compares that
# with the entry.

def _record_path(checkout: Path) -> Path:
    # In `.git`, so that it comes and goes with the files in one step.
    return checkout / ".git" / "tpk-source.json"


def record_checkout(cfg: RepoConfig, checkout: Path) -> None:
    """Whose checkout this is. The commit goes in too: the record does not count
    for files that something else puts there later."""
    _record_path(checkout).write_text(json.dumps(
        {"entry": entry_key(cfg), "github": cfg.github, "commit": folder_commit(checkout)}))


def _origin(checkout: Path) -> str:
    """The URL of `origin`, without starting git."""
    try:
        lines = (checkout / ".git" / "config").read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    here = False
    for line in map(str.strip, lines):
        if line.startswith("["):
            here = line.replace(" ", "") == '[remote"origin"]'
        elif here and (m := re.match(r"url\s*=\s*(.*)", line)):
            return m[1].strip('"')
    return ""


def is_own(cfg: RepoConfig, graph_commit: Callable[[], str | None] = lambda: None, shared: bool = False,
           named: bool = True) -> bool:
    """Are the files in the folder of `cfg` known to be those of this entry?

    A checkout from before there were records shows its repository. Where the
    folder name fits more than one ref, or the folder is `shared`, the files
    count at the commit of this entry's graph (`graph_commit`, asked only when
    needed). An entry without a
    repository whose files have no record: `named`, whether somebody has pointed
    it at this folder."""
    if not is_managed(cfg):
        return True                 # a local folder somebody named
    folder = managed_repo_path(cfg)
    git = (folder / ".git").is_dir()
    record = _read_json(_record_path(folder)) if git else _read_marker(folder)
    if record.get("commit") != folder_commit(folder):
        record = {}
    if "entry" in record:
        return (record["entry"], str(record.get("github")).casefold()) == (entry_key(cfg), cfg.github.casefold())
    if git and cfg.github:
        if not fetch.same_remote(_origin(folder), fetch.clone_url(cfg.github)):
            return False
    elif record:
        if str(record.get("github", "")).casefold() != cfg.github.casefold():
            return False
    else:
        return named and not cfg.github
    try:
        unique = not (shared or "/" in cfg.ref or "_" in cfg.ref) and folder.name in os.listdir(folder.parent)
    except OSError:
        unique = False
    if unique:
        return True
    commit = graph_commit()
    return bool(commit) and folder_commit(folder) == commit


def _places(folder: Path) -> tuple[set, set]:
    """(names of this folder, those plus the names of every folder above it).
    A name is the path or the number the file system gives it, so that two
    spellings of one folder are found too."""
    def names(p: Path) -> set:
        try:
            st = os.stat(p)
        except OSError:
            return {str(p)}
        return {str(p), (st.st_dev, st.st_ino)}
    folder = folder.resolve()
    own = names(folder)
    return own, own.union(*(names(p) for p in folder.parents))


def _overlap(a: Path, b: Path) -> bool:
    (a_own, a_all), (b_own, b_all) = _places(a), _places(b)
    return bool(a_own & b_all or b_own & a_all)


def is_of_another(root: Path, target: Path, folders=()) -> bool:
    """Is `target`, a path under `root`, in a folder of the checkout cache that
    is not the one of `root`? `folders`: those of all entries."""
    chain = [target, *target.parents]
    places = [_places(p)[0] for p in chain]
    above = _places(root)[1]
    for folder in folders:
        own = _places(folder)[0]
        if not own & above and any(own & p for p in places):
            return True
    cache = _places(checkout_root())[0]
    at = next((i for i, p in enumerate(places) if p & cache), None)
    if at is None or at < 2 or places[at - 2] & above:
        return False
    # <cache>/<name>/<folder>: one that tpk made, or somebody's own?
    name, folder = chain[at - 1], chain[at - 2]
    return "@" in name.name + folder.name or not (name / ".git").exists() and (
        (folder / ".git").is_dir() or _marker_path(folder).exists())


def is_managed(cfg: RepoConfig) -> bool:
    """Its folder is one tpk gives out, not a local one somebody named."""
    return resolved_repo_path(cfg) == managed_repo_path(cfg)


def _folder_users(entries) -> list[tuple[str, bool, set, set]]:
    return [(entry_key(e), is_managed(e), *_places(resolved_repo_path(e))) for e in entries]


def _share(a, b) -> bool:
    """THE rule for "two entries, one folder": the folder tpk gives to one of
    them is also that of the other, or holds it. `a/b` and `a_b` are different
    refs and one folder name. Two entries that both name a local folder do not
    count: that folder is the source of each, and nothing in it is mixed up."""
    (key, managed, own, above), (key2, managed2, own2, above2) = a, b
    return key != key2 and bool(managed and own & above2 or managed2 and own2 & above)


def shares_folder_with(cfg: RepoConfig, entries) -> str | None:
    """Another entry that uses the folder of `cfg`."""
    [mine] = _folder_users([cfg])
    return next((other[0] for other in _folder_users(entries) if _share(mine, other)), None)


def shared_folders(entries) -> dict[str, str]:
    """{entry key: the other entry in its folder}, for the entries of a
    registry that have no folder of their own. No files are read for them. A
    local folder changes nothing in the folder of the other, so then only the
    local one is in here."""
    users = _folder_users(entries)
    out: dict[str, str] = {}
    for i, a in enumerate(users):
        for b in users[i + 1:]:
            if _share(a, b):
                if b[1] or not a[1]:
                    out.setdefault(a[0], b[0])
                if a[1] or not b[1]:
                    out.setdefault(b[0], a[0])
    return out


def drop_foreign_files(cfg: RepoConfig, graph_commit: str | None, shared: bool = False, named: bool = True) -> bool:
    """Before `cfg` is registered: remove files in its folder that are not known
    to be its own (`is_own`). Call under `folder_lock`."""
    folder = managed_repo_path(cfg)
    try:
        # An empty one says nothing, and can be a place where something is mounted.
        if not is_managed(cfg) or not any(folder.iterdir()) or is_own(cfg, lambda: graph_commit, shared, named):
            return False
    except OSError:
        if not folder.is_symlink():
            return False
    try:
        remove_folder(folder)
    except OSError as exc:
        raise SourcesError(f"the folder of {entry_key(cfg)} on this server has files that are not known to be its "
                           f"own, and they cannot be removed: {exc.strerror or exc}. Nothing was changed") from exc
    return True


def leave_folder(cfg: RepoConfig, entries) -> bool:
    """`cfg` goes away. A folder it shares with another entry goes with it: the
    one that stays gets its files anew. Any other folder stays, for when the
    entry comes back. Call under `folder_lock`."""
    folder = managed_repo_path(cfg)
    if not is_managed(cfg) or not folder.exists() or not shares_folder_with(cfg, entries):
        return False
    remove_folder(folder)
    return True


def remove_folder(folder: Path) -> None:
    """Out of sight in one step, then away."""
    old = _sibling(folder, "old")
    os.rename(folder, old)
    _marker_path(folder).unlink(missing_ok=True)
    old.unlink() if old.is_symlink() else shutil.rmtree(old, ignore_errors=True)


@contextmanager
def folder_lock(folder: Path, wait: bool = False):
    """Held by whoever changes the files in `folder` or the graph made from
    them, also in another process (`tpk ingest` next to the server). Raises
    SourcesError when it is taken, unless `wait`. The system frees it when the
    process ends."""
    name = hashlib.sha256(str(folder).encode()).hexdigest()[:32]
    try:
        # "@" is not allowed in an entry name, so no entry has this folder.
        locks = checkout_root() / "@locks"
        locks.mkdir(parents=True, exist_ok=True)
        fd = os.open(locks / name, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        fd = None                   # no checkout folder to write to: no files to change
    try:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                raise SourcesError(
                    f"the source files in {folder.parent.name}/{folder.name} are in use by another "
                    "ingest, import or fetch. Nothing was changed; try again when it has finished") from None
            except OSError:
                pass                # a file system without locks
        yield
    finally:
        if fd is not None:
            os.close(fd)


# -- export -----------------------------------------------------------------

@dataclass(frozen=True)
class SourcePlan:
    """Whether an export carries one entry's sources, and why not. `note`: what
    to know about files that do go in."""
    entry_key: str
    included: bool
    reason: str = ""
    commit: str = ""
    note: str = ""
    folder: Path | None = field(default=None, repr=False)
    from_git: bool = True


def _git(folder: Path, *args: str, **kw) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_OPTIONAL_LOCKS": "0"}
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, env=env, **kw)


def _head(folder: Path) -> str | None:
    out = _git(folder, "rev-parse", "HEAD")
    return parse_commit(out.stdout.decode(errors="replace").strip()) if out.returncode == 0 else None


def _tree(folder: Path, commit: str) -> dict[str, int] | None:
    """{git's id of the content: size} of the files at `commit`; empty files say
    nothing and are left out. None: that commit is not there."""
    out = _git(folder, "ls-tree", "-r", "-l", "-z", commit)
    if out.returncode != 0:
        return None
    files = {}
    for rec in out.stdout.split(b"\0"):
        meta = rec.split(b"\t", 1)[0].split()
        if len(meta) == 4 and meta[1] == b"blob" and meta[3] != b"0":
            files[meta[2].decode()] = int(meta[3])
    return files


def _loose(folder: Path, sizes: set[int]) -> dict[str, int] | None:
    """The same for a folder without git. A file of a size that is not in
    `sizes` has no equal there and is not read. None: too many files."""
    files: dict[str, int] = {}
    count = 0
    for root, dirs, names in os.walk(folder):
        dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            p = Path(root) / name
            count += 1
            if count > sources_max_files():
                return None
            try:
                if p.is_symlink() or not p.is_file() or not (size := p.stat().st_size):
                    continue
                if size in sizes:
                    data = p.read_bytes()
                    files[hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()] = size
                else:
                    files[f"other {count}"] = size
            except OSError:
                files[f"unreadable {count}"] = 0
    return files


def _same_files(cfg: RepoConfig, plan: SourcePlan, other: RepoConfig,
                other_commit: str | None) -> tuple[str, str]:
    """(why the files of `plan` are those of `other`, which is not public, or "";
    a note when only some are). One commit has one content, in any clone and
    under any ref. Different commits are compared file by file: they are the
    same when all files of one side are also on the other."""
    key, folder = entry_key(other), resolved_repo_path(other)
    here = has_files(folder)
    commits = {c for c in (other_commit, _head(folder) if here else None) if c}
    if plan.commit in commits:
        return f"{key} is at the same commit and is not public", ""
    ours = (_tree(plan.folder, plan.commit) if plan.from_git else _loose(plan.folder, set())) or {}
    if not plan.from_git:
        ours = _loose(plan.folder, set(ours.values())) or {}
    # An empty tree: `folder` only lies inside some other repository.
    trees = [t for c in commits if here and (t := _tree(folder, c))]
    if here and not trees:
        found = _loose(folder, set(ours.values()))
        if found is None:
            return f"{key} is not public and has too many files to compare", ""
        trees = [found]
    shared = 0
    for theirs in trees:
        both = len(ours.keys() & theirs.keys())
        if both and both in (len(ours), len(theirs)):
            return f"{key} has the same files and is not public", ""
        shared = max(shared, both)
    if shared:
        return "", f"{shared} of these files {'is' if shared == 1 else 'are'} also in {key}, which is not public"
    if not here and cfg.github and other.github.casefold() == cfg.github.casefold():
        if not commits:
            return f"{key} has the same repository, at a commit that is not known, and is not public", ""
        return "", f"{key} has the same repository at another commit and is not public; what is the same in both goes out"
    return "", ""


def _plan_one(cfg: RepoConfig, all_entries, commits: dict[str, str], shared: dict[str, str]) -> SourcePlan:
    key = entry_key(cfg)
    commit = commits.get(key)

    def no(reason: str) -> SourcePlan:
        return SourcePlan(key, False, reason)

    if cfg.visibility != "public":
        return no("not public")
    folder = resolved_repo_path(cfg)
    hidden = [e for e in all_entries if e.visibility != "public"]
    for other in hidden:
        if cfg.github and (other.github.casefold(), other.ref) == (cfg.github.casefold(), cfg.ref):
            return no(f"{entry_key(other)} has the same source and is not public")
        if _overlap(folder, resolved_repo_path(other)):
            return no(f"its folder overlaps with {entry_key(other)}, which is not public")
    if key in shared:
        return no(f"it has the same folder on this server as {shared[key]}")
    if not has_files(folder):
        return no("its source files are not on this server")
    if commit is None:
        return no("the commit of its graph is not known (not recorded, or an ingest or import did not finish)")
    plan = SourcePlan(key, True, "", commit, folder=folder)
    try:
        if cfg.github and not (folder / ".git").exists():
            # Came with a bundle itself: plain files plus a marker.
            marker = _read_marker(folder)
            if marker.get("github") != cfg.github or marker.get("commit") != commit \
                    or not is_own(cfg, lambda: commit):
                return no("its files are not known to match the graph")
            plan = replace(plan, from_git=False)
        else:
            if cfg.github:
                url = _git(folder, "config", "--get", "remote.origin.url").stdout.decode().strip()
                if not fetch.same_remote(url, fetch.clone_url(cfg.github)):
                    return no("its folder is a checkout of another repository")
            if not is_own(cfg, lambda: commit):
                return no("the files in its folder are not known to be its own; fetch its source files or reindex it")
            if _git(folder, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
                return no(f"the checkout does not have commit {commit[:12]} of its graph; reindex the entry")
        notes = []
        for other in hidden:
            why, note = _same_files(cfg, plan, other, commits.get(entry_key(other)))
            if why:
                return no(why)
            if note:
                notes.append(note)
    except OSError as exc:
        return no(f"git is not available: {exc}")
    return replace(plan, note="; ".join(notes))


def plan_export(entries, commits: dict[str, str], selected=None) -> list[SourcePlan]:
    """One plan per entry (of `selected`, when given), in registry order.
    `entries` is always the WHOLE registry: an entry outside the selection can
    still be the private owner of a folder."""
    wanted = None if selected is None else set(selected)
    shared = shared_folders(entries)
    return [_plan_one(e, entries, commits, shared) for e in entries
            if wanted is None or entry_key(e) in wanted]


def _git_files(plan: SourcePlan, skipped: dict[str, int]):
    """(path, content) of the regular files in the COMMIT, not in the working
    tree: local edits and untracked files (an .env) are never read."""
    out = _git(plan.folder, "ls-tree", "-r", "-l", "-z", plan.commit)
    if out.returncode != 0:
        raise SourcesError(f"{plan.entry_key}: git ls-tree failed: {out.stderr.decode(errors='replace')[-300:]}")
    blobs: list[tuple[str, str]] = []
    for rec in out.stdout.split(b"\0"):
        if not rec:
            continue
        meta, raw = rec.split(b"\t", 1)
        mode, _, oid, size = meta.split()
        if mode not in (b"100644", b"100755"):
            skipped["links"] += 1          # symbolic links and submodules
            continue
        try:
            path = raw.decode()
        except UnicodeDecodeError:
            path = ""
        if unsafe_path(path):
            skipped["names"] += 1
        elif int(size) > MAX_FILE_BYTES:
            skipped["too_large"] += 1
        else:
            blobs.append((path, oid.decode()))
    clash = colliding(p for p, _ in blobs)
    skipped["names"] += len(clash)
    blobs = [b for b in blobs if b[0] not in clash]
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"}
    proc = subprocess.Popen(["git", "-C", str(plan.folder), "cat-file", "--batch"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=env)
    try:
        for path, oid in blobs:
            proc.stdin.write(oid.encode() + b"\n")
            proc.stdin.flush()
            head = proc.stdout.readline().split()
            if len(head) != 3 or head[1] != b"blob":
                raise SourcesError(f"{plan.entry_key}: git could not read {path}")
            data = proc.stdout.read(int(head[2]))
            proc.stdout.read(1)
            yield path, data
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.wait()


def _folder_files(plan: SourcePlan, skipped: dict[str, int]):
    """(path, content) of files that came with a bundle (no git here)."""
    found = []
    for root, dirs, names in os.walk(plan.folder):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
        for name in sorted(names):
            p = Path(root) / name
            rel = p.relative_to(plan.folder).as_posix()
            if p.is_symlink() or not p.is_file():
                skipped["links"] += 1
            elif unsafe_path(rel):
                skipped["names"] += 1
            elif p.stat().st_size > MAX_FILE_BYTES:
                skipped["too_large"] += 1
            else:
                found.append((rel, p))
    clash = colliding(r for r, _ in found)
    skipped["names"] += len(clash)
    for rel, p in found:
        if rel not in clash:
            yield rel, p.read_bytes()


def pack_sources(plans, out_file: Path) -> dict | None:
    """Write the text files of every included plan into one tar; returns the
    manifest's `sources` section, or None (and no file) when there are none."""
    max_bytes, max_files = sources_max_bytes(), sources_max_files()
    total_files = total_bytes = total_folders = 0
    section: dict[str, dict] = {}
    with tarfile.open(out_file, "w", format=tarfile.PAX_FORMAT) as tar:
        for plan in plans:
            if not plan.included:
                continue
            skipped = {"binary": 0, "too_large": 0, "links": 0, "names": 0}
            folder, files, size, names = str(len(section)), 0, 0, PathSet()
            for path, data in (_git_files if plan.from_git else _folder_files)(plan, skipped):
                if b"\0" in data:
                    skipped["binary"] += 1
                    continue
                files, size = files + 1, size + len(data)
                names.add(path)
                if max(total_files + files, total_folders + len(names.folders)) > max_files \
                        or total_bytes + size > max_bytes:
                    raise SourcesError(
                        f"the source files are over the limit of {max_files} files (or folders) / "
                        f"{max_bytes // (1024 * 1024)} MB (reached at {plan.entry_key}). Export fewer "
                        "entries, leave the sources out, or raise TPK_SOURCES_MAX_FILES / "
                        "TPK_SOURCES_MAX_MB here and on the importing side")
                info = tarfile.TarInfo(f"{folder}/{path}")
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, _Bytes(data))
            if files:
                total_files, total_bytes = total_files + files, total_bytes + size
                total_folders += len(names.folders)
                section[plan.entry_key] = {"folder": folder, "commit": plan.commit, "files": files,
                                           "bytes": size, "skipped": skipped}
    if not section:
        out_file.unlink()
        return None
    return {"file": SOURCES_FILE, "entries": section}


class _Bytes:
    def __init__(self, data: bytes):
        self._data, self._at = memoryview(data), 0

    def read(self, n: int = -1) -> bytes:
        end = len(self._data) if n < 0 else self._at + n
        out = self._data[self._at:end]
        self._at += len(out)
        return bytes(out)


# -- import -----------------------------------------------------------------

class GuardedReader:
    """File object for `tarfile` with limits it does not have: the whole file,
    a single read, and what the headers of ONE member may take. tarfile reads an
    extended header in one piece, whatever size it claims, and follows a chain
    of them by calling itself."""

    MAX_READ = 16 * 1024 * 1024
    MAX_HEADERS = 64 * 1024         # a real one: a long path, under 4 KB

    def __init__(self, fh, max_bytes: int):
        self._fh, self._max = fh, max_bytes
        self._headers: int | None = self.MAX_HEADERS     # opening a tar reads the first one

    def next_member(self, tar: tarfile.TarFile) -> tarfile.TarInfo | None:
        """`tar.next()` within the limit for headers."""
        self._headers = self.MAX_HEADERS
        m = tar.next()
        self._headers = None
        if tar.pax_headers:
            raise BadBundle("archive has a header for all members")     # they would add up
        return m

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0 or n > self.MAX_READ:
            raise BadBundle("archive has an oversized header")
        if self._headers is not None:
            self._headers -= n
            if self._headers < 0:
                raise BadBundle("archive has an oversized header, or too many for one member")
        if self._fh.tell() + n > self._max + self.MAX_READ:
            raise BadBundle("archive unpacks to more than its size allows")
        return self._fh.read(n)

    def seek(self, pos: int, whence: int = 0) -> int:
        if whence == 0 and pos > self._max + self.MAX_READ:
            raise BadBundle("archive unpacks to more than its size allows")
        return self._fh.seek(pos, whence)

    def tell(self) -> int:
        return self._fh.tell()

    def close(self) -> None:
        self._fh.close()


def is_plain_file(m: tarfile.TarInfo) -> bool:
    return m.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not m.issparse()


def section_entries(manifest: dict) -> dict[str, dict]:
    """The manifest's `sources` entries, with their types checked."""
    section = manifest.get("sources")
    if section is None:
        return {}
    ok = isinstance(section, dict) and section.get("file") == SOURCES_FILE \
        and isinstance(section.get("entries"), dict)
    entries = section["entries"] if ok else {}
    for info in entries.values():
        ok = ok and isinstance(info, dict) and isinstance(info.get("folder"), str) \
            and re.fullmatch(r"[0-9]{1,6}", info["folder"]) is not None \
            and isinstance(info.get("commit"), str) and parse_commit(info["commit"]) is not None \
            and type(info.get("files")) is int and type(info.get("bytes")) is int
    if not ok or len({i["folder"] for i in entries.values()}) != len(entries):
        raise BadBundle("malformed manifest: sources")
    return entries


def _members(tar_file: Path):
    """(tar, member) one by one, without keeping the ones before."""
    with open(tar_file, "rb") as fh:
        reader = GuardedReader(fh, tar_file.stat().st_size)
        with tarfile.open(fileobj=reader, mode="r:") as tar:
            while (m := reader.next_member(tar)) is not None:
                tar.members = []
                yield tar, m


def check_sources(tar_file: Path, entries: dict[str, dict]) -> None:
    """Check every file in the bundle's sources tar; raises BadBundle. Nothing
    is written, and nothing may be written before this has passed."""
    max_bytes, max_files = sources_max_bytes(), sources_max_files()
    keys = {info["folder"]: key for key, info in entries.items()}
    paths = {f: PathSet() for f in keys}
    counts, sizes = dict.fromkeys(keys, 0), dict.fromkeys(keys, 0)
    count = total = folders = 0
    try:
        for _, m in _members(tar_file):
            count, total = count + 1, total + max(m.size, 0)
            if not is_plain_file(m):
                raise BadBundle(f"source file {m.name!r} is not a regular file")
            folder, _, path = m.name.partition("/")
            if folder not in keys:
                raise BadBundle(f"source file {m.name!r} belongs to no entry")
            if why := unsafe_path(path):
                raise BadBundle(f"source file {m.name!r} {why}")
            if m.size > MAX_FILE_BYTES:
                raise BadBundle(f"source file {m.name!r} is over {MAX_FILE_BYTES // (1024 * 1024)} MB")
            before = len(paths[folder].folders)
            if not paths[folder].add(path):
                raise BadBundle(f"source files of {keys[folder]} have the same name apart from case: {path}")
            folders += len(paths[folder].folders) - before
            if max(count, folders) > max_files or total > max_bytes:
                raise BadBundle(
                    f"source files are over the limit of {max_files} files (or folders) / "
                    f"{max_bytes // (1024 * 1024)} MB (TPK_SOURCES_MAX_FILES, TPK_SOURCES_MAX_MB)")
            counts[folder] += 1
            sizes[folder] += m.size
    except (tarfile.TarError, OSError, EOFError, UnicodeError, RecursionError) as exc:
        raise BadBundle(f"cannot read the source files: {exc}") from exc
    for folder, key in keys.items():
        if (counts[folder], sizes[folder]) != (entries[key]["files"], entries[key]["bytes"]):
            raise BadBundle(f"source files of {key} are not the ones its manifest announces")


def _sibling(folder: Path, what: str) -> Path:
    return folder.with_name(f"{folder.name}@{what}-{uuid.uuid4().hex[:8]}")


def stage_sources(tar_file: Path, entries: dict[str, dict], folders: dict[str, Path]) -> dict[str, Path]:
    """Unpack the files of the entries in `folders` ({key: final folder}) into
    new folders beside them. Call after `check_sources`."""
    by_folder = {info["folder"]: key for key, info in entries.items() if key in folders}
    staged: dict[str, Path] = {}
    try:
        for key in by_folder.values():
            staged[key] = _sibling(folders[key], "new")
            staged[key].mkdir(parents=True)
        for tar, m in _members(tar_file):
            folder, _, path = m.name.partition("/")
            if folder not in by_folder:
                continue
            target = staged[by_folder[folder]] / path
            target.parent.mkdir(parents=True, exist_ok=True)
            # O_EXCL: never through something that is already there, a link
            # to nowhere included.
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "wb") as out, tar.extractfile(m) as src:
                shutil.copyfileobj(src, out)
    except BaseException:
        discard(staged)
        raise
    return staged


def discard(staged: dict[str, Path]) -> None:
    for folder in staged.values():
        shutil.rmtree(folder, ignore_errors=True)


def install(new: Path, folder: Path, marker: dict | None) -> None:
    """Put `new` in the place of `folder`; on failure `folder` stays as it was."""
    old = None
    if folder.exists() or folder.is_symlink():
        old = _sibling(folder, "old")
        os.rename(folder, old)
    before = _read_marker(folder)
    # First, so that it never stands beside files it is not about.
    _marker_path(folder).unlink(missing_ok=True)
    try:
        os.rename(new, folder)
    except OSError:
        if old is not None:
            os.rename(old, folder)
            if before:
                _marker_path(folder).write_text(json.dumps(before))
        raise
    if marker is not None:
        _marker_path(folder).write_text(json.dumps(marker))
    if old is not None:
        old.unlink() if old.is_symlink() else shutil.rmtree(old, ignore_errors=True)


def install_bundled(cfg: RepoConfig, new: Path, commit: str) -> None:
    folder = managed_repo_path(cfg)
    if folder_commit(folder) == commit and (folder / ".git").exists() and is_own(cfg, lambda: commit):
        shutil.rmtree(new, ignore_errors=True)   # a full checkout of the same commit is better
        return
    install(new, folder, {"commit": commit, "github": cfg.github, "from": "bundle", "entry": entry_key(cfg)})


def drop_outdated(cfg: RepoConfig, commit: str | None) -> bool:
    """Remove files an EARLIER bundle brought once the graph is of another
    commit: their lines no longer match. A git checkout is left alone."""
    folder = managed_repo_path(cfg)
    on_disk = _read_marker(folder).get("commit")
    if on_disk is None or on_disk == commit or (folder / ".git").exists():
        return False
    shutil.rmtree(folder, ignore_errors=True)
    _marker_path(folder).unlink(missing_ok=True)
    return True


# -- fetch ------------------------------------------------------------------

@dataclass(frozen=True)
class FetchResult:
    entry_key: str
    commit: str
    fetched: bool      # False: the right files were already here

    def summary(self) -> str:
        if not self.fetched:
            return f"source files were already here (commit {self.commit[:12]})"
        return f"source files fetched (commit {self.commit[:12]})"


def check_fetchable(cfg: RepoConfig, entries) -> None:
    """Raises SourcesError when `cfg` has nothing to fetch, or no folder of its own."""
    key = entry_key(cfg)
    if not cfg.github:
        raise SourcesError(f"{key} has no GitHub source to fetch from; it was indexed from a local folder")
    if why := unsafe_entry(cfg):
        raise SourcesError(why)
    if other := shares_folder_with(cfg, entries):
        raise SourcesError(f"{key} and {other} would use the same folder on this server")


def fetch_sources(cfg: RepoConfig, commit: str, entries=(),
                  commit_now: Callable[[], str | None] | None = None) -> FetchResult:
    """Get the files of `cfg` at `commit`, the one its graph was made from, with
    this deployment's own GitHub access. The graph is not touched. `commit_now`
    is asked again before the files are put in place: when the graph is of
    another commit by then, they stay out. Raises SourcesError with a message
    for the person who asked. `ingest.fetch_entry_sources` is this with the
    commit looked up."""
    check_fetchable(cfg, entries)
    key, folder = entry_key(cfg), managed_repo_path(cfg)
    with folder_lock(folder):
        if (folder / ".git").exists() and has_files(folder) and folder_commit(folder) == commit \
                and is_own(cfg, lambda: commit):
            return FetchResult(key, commit, fetched=False)
        folder.parent.mkdir(parents=True, exist_ok=True)
        new = _sibling(folder, "new")
        try:
            fetch.checkout_commit(cfg, commit, new)
            if commit_now is not None and commit_now() != commit:
                raise SourcesError(f"the graph of {key} changed while its files were fetched. "
                                   "Nothing was changed; try again")
            record_checkout(cfg, new)
            install(new, folder, None)
        except fetch.FetchError as exc:
            raise SourcesError(f"could not fetch {key}: {exc}") from exc
        finally:
            shutil.rmtree(new, ignore_errors=True)
    return FetchResult(key, commit, fetched=True)
