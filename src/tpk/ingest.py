"""Per-repo ingest: graphify -> parse -> upsert -> stale-delete -> log."""

import subprocess
import time
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tpk import corpus, db, sources
from tpk.config import RepoConfig, entry_key, managed_repo_path
from tpk.fetch import fetch_github_repo
from tpk.graphify_runner import parse_graph_json, run_graphify
from tpk.sources import parse_commit
from tpk.model import EDGE_COLUMNS, NODE_COLUMNS, Edge, Node, edge_rows, node_rows


@dataclass(frozen=True)
class IngestResult:
    repo: str
    run_id: str
    nodes: int
    edges: int
    status: str  # "ok" | "failed"


@dataclass(frozen=True)
class IngestProgress:
    phase: str            # "fetch" | "extract" | "parse" | "upsert" | "done"
    message: str = ""
    nodes: int = 0
    edges: int = 0


ProgressFn = Callable[[IngestProgress], None]


def upsert_graph(
    client,
    prefix: str,
    nodes: list[Node],
    edges: list[Edge],
    run_started_at: datetime,
    repos: set[str] | None = None,
) -> None:
    if repos is None:
        # Derived from the batch: callers seeding multi-repo test data rely on
        # this. Note this means a repo whose parse yielded zero nodes/edges
        # would derive to an empty set here and its stale rows would never be
        # deleted -- ingest_repo avoids that by always passing `repos`
        # explicitly.
        repos = {n.repo for n in nodes} | {e.repo for e in edges}
    # Later than every row of these entries here: the old rows are those before it.
    run_started_at, run = db.next_moment(client, prefix, run_started_at, repos)
    if nodes:
        client.insert(db.qualified("kg_nodes", prefix), node_rows(nodes, run_started_at), column_names=NODE_COLUMNS)
    if edges:
        client.insert(db.qualified("kg_edges", prefix), edge_rows(edges, run_started_at), column_names=EDGE_COLUMNS)
    if db.db_backend() == "proton":
        # A deletion there reads which rows are old, and must see the new ones.
        _wait_readable(client, db.qualified("kg_nodes", prefix), {n.repo for n in nodes}, run, len({n.id for n in nodes}))
        _wait_readable(client, db.qualified("kg_edges", prefix), {e.repo for e in edges}, run,
                       len({(e.src, e.dst, e.rel) for e in edges}))
    for repo in repos:
        params = {"r": repo}
        where = f"repo = %(r)s AND updated_at < {run}"
        db.delete(client, db.qualified("kg_nodes", prefix), where, params, ("id",))
        db.delete(client, db.qualified("kg_edges", prefix), where, params, ("src", "dst", "rel"))


def _wait_readable(client, stream: str, repos: set[str], run: str, rows: int, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while rows and client.query(f"SELECT count() FROM {db.latest(stream)} WHERE has(%(r)s, repo) AND updated_at >= {run}",
                                parameters={"r": sorted(repos)}).result_rows[0][0] < rows:
        if time.monotonic() > deadline:
            raise RuntimeError(f"the new rows of {stream} cannot be read after {timeout:.0f} seconds; "
                               "the old ones are still there. Reindex the entry again")
        time.sleep(0.2)


def _git_sha(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "HEAD"], capture_output=True, text=True
        )
    except FileNotFoundError:  # no git binary (e.g. minimal container)
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 else "unknown"


def _log(client, prefix: str, result: IngestResult, git_sha: str, error: str = "") -> None:
    client.insert(
        db.qualified("kg_ingest_log", prefix),
        [[result.repo, result.run_id, result.nodes, result.edges, git_sha, result.status, error[:2000]]],
        column_names=["repo", "run_id", "nodes", "edges", "git_sha", "status", "error"],
    )


def ingest_repo(
    client,
    repo_cfg: RepoConfig,
    prefix: str = "",
    out_root: Path = Path(".graphify_out"),
    backend: str | None = None,
    model: str | None = None,
    token_budget: int = 0,
    stream: bool = False,
    on_progress: ProgressFn | None = None,
) -> IngestResult:
    run_id = uuid.uuid4().hex[:12]
    run_started_at = datetime.now(timezone.utc)
    key = entry_key(repo_cfg)

    def _report(phase: str, message: str = "", nodes: int = 0, edges: int = 0) -> None:
        if on_progress is not None:
            on_progress(IngestProgress(phase, message, nodes, edges))

    # A `started` row makes the run visible (UI ingest history, #15) while it
    # runs -- including CLI / kubectl runs the API's JobManager never sees. Its
    # ok/failed twin below shares the run_id. Best effort: a log failure must
    # not stop the ingest.
    try:
        _log(client, prefix, IngestResult(key, run_id, 0, 0, "started"), "")
    except Exception as exc:  # noqa: BLE001
        print(f"[tpk] could not log ingest start for {key}: {exc}")
    # Files and graph change together: nobody else touches this entry's folder
    # until the graph's commit is recorded.
    lock = sources.folder_lock(managed_repo_path(repo_cfg), wait=True) if repo_cfg.github else nullcontext()
    with lock:
        return _run_ingest(client, repo_cfg, prefix, out_root, backend, model, token_budget, stream,
                           _report, run_id, run_started_at)


def _run_ingest(client, repo_cfg, prefix, out_root, backend, model, token_budget, stream,
                _report, run_id, run_started_at) -> IngestResult:
    key, repo_path, error, before = entry_key(repo_cfg), repo_cfg.path, "", ""
    try:
        if repo_cfg.github:
            _report("fetch")
            repo_path = fetch_github_repo(repo_cfg)
        before = _git_sha(repo_path)
        _report("extract")
        graph_json = run_graphify(
            repo_path,
            # `key` (name@ref) can contain '/' for branch/tag-style refs
            # (e.g. "helm@release/1.0") -- sanitize the same way
            # `resolved_repo_path` sanitizes the checkout dir, so a ref with
            # '/' doesn't create nested graphify-out directories.
            out_root / key.replace("/", "_"),
            extraction=repo_cfg.extraction,
            backend=backend,
            model=model,
            token_budget=token_budget,
            stream=stream,
            on_line=lambda line: _report("extract", message=line),
        )
        _report("parse")
        nodes, edges = parse_graph_json(graph_json, key, repo_cfg.visibility)
        _report("upsert", nodes=len(nodes), edges=len(edges))
        # `repos` is a set literal of {key, repo_cfg.name}: when a repo carries
        # a ref, this is two distinct values, and the bare-name member cleans
        # up any legacy rows written before entry keys existed.
        mark_writing(client, prefix, [key], run_id)
        upsert_graph(client, prefix, nodes, edges, run_started_at, repos={key, repo_cfg.name})
        # A local folder can be switched to another commit during a long run:
        # then it is not known which one was read.
        commit = parse_commit(before) if _git_sha(repo_path) == before else None
        mark_ok(client, prefix, {key: commit}, run_id)
        result = IngestResult(key, run_id, len(nodes), len(edges), "ok")
        _report("done", nodes=len(nodes), edges=len(edges))
    except Exception as exc:  # per-repo isolation: never propagate, never touch prior rows
        print(f"[tpk] ingest failed for {key}: {exc}")
        result = IngestResult(key, run_id, 0, 0, "failed")
        error = f"{type(exc).__name__}: {exc}"
    sha = _git_sha(repo_path) if repo_path else "unknown"
    if repo_cfg.ref:
        sha = f"{sha} ({repo_cfg.ref})"
    _log(client, prefix, result, sha, error)
    return result


# -- which commit the graph is from (#108) ----------------------------------
#
# Source files must be those of the commit the graph in use was made from. One
# rule for everything that writes a graph (ingest, import) and everything that
# needs the commit (fetch, export, the Manage tab):
#
#   `kg_graph_state` says "writing" for an entry, readable by everybody, BEFORE
#   the first row of its graph changes, and "ok" with the commit after the last.
#
# So a reader sees the commit of the graph or that it is not certain, however
# long a write takes to become readable, and a run that stopped halfway stays
# "writing" until the next one is complete. An entry without a row was last
# written by a tpk from before the stream: its ingest log says the commit. So it
# does when the log has a successful run that is later than the row and that the
# row does not know: such a version has written the graph after this one.

def _states(client, prefix: str = "") -> dict[str, tuple[str, str, str]]:
    return {key: tuple(row[:3]) for key, row in _state_rows(client, prefix).items()}


def _state_rows(client, prefix: str = "") -> dict[str, tuple]:
    # `_tp_time` is by the server's clock, as in the log, so the two can be compared.
    return {key: rest for key, *rest in client.query(
        "SELECT entry_key, status, commit, run_id, _tp_time"
        f" FROM {db.latest(db.qualified('kg_graph_state', prefix))}").result_rows}


def _current(client, prefix: str = "") -> tuple[dict[str, dict], dict[str, tuple[str, str]]]:
    """(last successful runs, {entry key: (status, commit)} without the rows a
    later run has overtaken). The log is read first: a run of this version is
    in the state before it is in the log."""
    runs = graph_runs(client, prefix)
    states = {}
    for key, (status, commit, run_id, at) in _state_rows(client, prefix).items():
        run = runs.get(key)
        if run is None or run["run_id"] == run_id or run["at"] <= at:
            states[key] = (status, commit)
    return runs, states


def _put_states(client, prefix: str, status: str, commits: dict[str, str | None], run_id: str) -> None:
    """Later than all there is about the entry, whatever the clock says: a run
    that was made with the clock ahead must not count for more than this one."""
    [(now,)] = client.query("SELECT now64(3, 'UTC')").result_rows
    before = {key: row[-1] for key, row in _state_rows(client, prefix).items()}
    runs = {key: run["at"] for key, run in graph_runs(client, prefix).items()}

    def at(key):
        known = [t for t in (before.get(key), runs.get(key)) if t is not None]
        return max([now.replace(tzinfo=None), *(t.replace(tzinfo=None) + timedelta(milliseconds=1) for t in known)]
                   ).replace(tzinfo=timezone.utc)
    client.insert(db.qualified("kg_graph_state", prefix),
                  [[key, status, commit or "", run_id, datetime.now(timezone.utc), at(key)]
                   for key, commit in commits.items()],
                  column_names=["entry_key", "status", "commit", "run_id", "updated_at", "_tp_time"])


def mark_writing(client, prefix: str, keys, run_id: str, timeout: float = 60.0) -> None:
    """Call before the graph of `keys` changes. Returns when it can be read;
    raises TimeoutError, and the caller must not write, when that fails."""
    keys = set(keys)
    if not keys:
        return
    _put_states(client, prefix, "writing", dict.fromkeys(keys), run_id)
    deadline = time.monotonic() + timeout
    while keys - {k for k, (status, _, run) in _states(client, prefix).items()
                  if (status, run) == ("writing", run_id)}:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"could not record within {timeout:.0f}s that the graph is about to change; "
                               "it was not changed")
        time.sleep(0.1)


def mark_ok(client, prefix: str, commits: dict[str, str | None], run_id: str) -> None:
    """The graphs of these entries are complete, from these commits (None: not
    known, for example a folder without git)."""
    if commits:
        _put_states(client, prefix, "ok", commits, run_id)


def forget_state(client, prefix: str, keys) -> None:
    if keys:
        db.delete(client, db.qualified("kg_graph_state", prefix), "has(%(keys)s, entry_key)",
                  {"keys": sorted(keys)}, ("entry_key",))


def graph_commits(client, prefix: str = "") -> dict[str, str]:
    """{entry key: commit of its graph}, only where that is certain."""
    runs, states = _current(client, prefix)
    out = {k: r["commit"] for k, r in runs.items()}
    for key, (status, commit) in states.items():
        out[key] = parse_commit(commit) if status == "ok" else None
    return {k: c for k, c in out.items() if c}


def unfinished(client, prefix: str = "") -> set[str]:
    """Entries whose graph is being written, or was left half-written."""
    return {k for k, (status, _) in _current(client, prefix)[1].items() if status != "ok"}


def fetch_entry_sources(client, cfg: RepoConfig, prefix: str = "", wait: float = 20.0) -> sources.FetchResult:
    """The source files of `cfg` at the commit of its graph. Waits a moment for
    a run that is just finishing. Raises SourcesError, with nothing changed,
    when the commit is not certain."""
    key = entry_key(cfg)
    entries = corpus.list_entries(client, prefix=prefix)
    sources.check_fetchable(cfg, entries)
    deadline = time.monotonic() + wait
    while (commit := graph_commits(client, prefix).get(key)) is None:
        if key not in unfinished(client, prefix):
            # Asked again: "ok" may have become readable between the two.
            if (commit := graph_commits(client, prefix).get(key)) is not None:
                break
            raise sources.SourcesError(
                f"the graph of {key} does not record which commit it was made from, so the files that "
                "fit it are not known. Nothing was changed. Reindex the entry")
        if time.monotonic() >= deadline:
            raise sources.SourcesError(
                f"the graph of {key} is being written, or an ingest or import of it stopped halfway, so "
                "the files that fit it are not certain. Nothing was changed. Try again when the ingest or "
                "import has finished; if none is running, reindex the entry or import it again")
        time.sleep(0.2)
    return sources.fetch_sources(cfg, commit, entries, lambda: graph_commits(client, prefix).get(key))


# -- ingest history (#15) ---------------------------------------------------
# A `started` row with no ok/failed twin older than this is treated as
# abandoned: the process died mid-run (OOM-kill, pod restart) and will never
# write the end row.
STALE_AFTER = timedelta(hours=2)
_LOG_COLUMNS = ["repo", "run_id", "nodes", "edges", "git_sha", "status", "error", "_tp_time"]


def _iso(dt) -> str | None:
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt is not None else None


def list_runs(client, prefix: str = "", limit: int = 50, entry: str | None = None,
              now: datetime | None = None) -> list[dict]:
    """Ingest runs, newest first, folding each run's `started` and ok/failed
    rows (same run_id) into one record. Rows written before #15 have no
    `started` twin: they come back with started_at / duration_s = None."""
    now = now or datetime.now(timezone.utc)
    clauses, params = [], {}
    if entry:
        clauses.append("repo = %(repo)s")
        params["repo"] = entry
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    # Newest rows first; a run's two rows are seconds-to-minutes apart, so a
    # generous window (4x the page) is enough to see both for every run on the
    # page -- a truncated run at the very end just lacks its start time.
    rows = client.query(
        f"SELECT {', '.join(_LOG_COLUMNS)} FROM table({db.qualified('kg_ingest_log', prefix)})"
        f"{where} ORDER BY _tp_time DESC LIMIT %(n)s",
        parameters={**params, "n": max(limit * 4, 200)},
    ).result_rows
    runs: dict[str, dict] = {}
    order: list[str] = []
    for repo, run_id, nodes, edges, sha, status, error, at in rows:
        at = at.replace(tzinfo=timezone.utc)
        rec = runs.get(run_id)
        if rec is None:
            rec = runs[run_id] = {"run_id": run_id, "entry_key": repo, "status": None, "nodes": 0,
                                  "edges": 0, "git_sha": "", "error": "", "started_at": None,
                                  "finished_at": None, "duration_s": None, "_sort": at}
            order.append(run_id)
        if status == "started":
            rec["started_at"] = at
        else:
            rec.update(status=status, nodes=nodes, edges=edges, git_sha=sha, error=error or "",
                       finished_at=at)
    out = []
    for run_id in order[:limit]:
        rec = runs[run_id]
        if rec["status"] is None:                   # only a `started` row
            age = now - rec["started_at"]
            if age > STALE_AFTER:
                rec["status"] = "stale"
                mins = int(age.total_seconds() // 60)
                ago = f"{mins // 60}h {mins % 60}m" if mins >= 120 else f"{mins} min"
                rec["error"] = f"started {ago} ago and did not finish (no end row)"
            else:
                rec["status"] = "running"
        if rec["started_at"] and rec["finished_at"]:
            rec["duration_s"] = round((rec["finished_at"] - rec["started_at"]).total_seconds(), 1)
        rec["started_at"], rec["finished_at"] = _iso(rec["started_at"]), _iso(rec["finished_at"])
        rec.pop("_sort")
        out.append(rec)
    return out


def graph_runs(client, prefix: str = "") -> dict[str, dict]:
    """Per entry key: the last SUCCESSFUL run in the ingest log. `commit` is
    None when the log does not record one. Rows can be read only a moment after
    they were written: `graph_commits` says what the graph in use is from."""
    out: dict[str, dict] = {}
    for repo, sha, run_id, nodes, edges, t in client.query(
        f"SELECT repo, arg_max(git_sha, _tp_time), arg_max(run_id, _tp_time),"
        f" arg_max(nodes, _tp_time), arg_max(edges, _tp_time), max(_tp_time)"
        f" FROM table({db.qualified('kg_ingest_log', prefix)}) WHERE status = 'ok' GROUP BY repo"
    ).result_rows:
        out[repo] = {"commit": parse_commit(sha), "git_sha": sha, "run_id": run_id,
                     "nodes": nodes, "edges": edges, "at": t}
    return out


def latest_status(client, prefix: str = "", now: datetime | None = None) -> dict[str, tuple]:
    """Per entry key: (git_sha, status, time) of the most recent row, with an
    abandoned `started` reported as "stale" (same rule as list_runs)."""
    now = now or datetime.now(timezone.utc)
    out: dict[str, tuple] = {}
    for repo, sha, status, t in client.query(
        f"SELECT repo, arg_max(git_sha, _tp_time), arg_max(status, _tp_time),"
        f" max(_tp_time) FROM table({db.qualified('kg_ingest_log', prefix)}) GROUP BY repo"
    ).result_rows:
        if status == "started" and now - t.replace(tzinfo=timezone.utc) > STALE_AFTER:
            status = "stale"
        out[repo] = (sha, status, t)
    return out

