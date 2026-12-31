"""Corpus export/import (issue #29): dump an ingested graph to a portable
bundle and load it into another environment, skipping re-ingest.

Leverages proton/ClickHouse's own `FORMAT Parquet` (or `Native`) serialization
through the client's raw stream/insert — the engine encodes/decodes the
files, so there is no Python-side type juggling and no extra dependency.

A bundle is a directory: one file per stream plus a `manifest.json`. For
transport through the web UI (#102) a bundle is packed into a single flat
`.tar.gz` (`pack_bundle` / `unpack_bundle`); the on-disk layout is the same
either way, so `tpk import` reads an unpacked archive unchanged.

Both directions take an optional entry filter (#104): a list of entry keys
(`name@ref`, or bare `name` for local-path entries). Every graph stream
carries the key (`repo` on nodes/edges/ingest_log, `name`+`ref` on
kg_repos), so a partial export is a WHERE on each stream's dump and a partial
import stages the bundle in throwaway streams and copies the matching rows.

A bundle also carries the source files of the PUBLIC entries it holds (#108,
`tpk.sources`), as one more file. For every other entry it holds neither
source files nor the graph fields that can quote them (`_REDACTED`).
"""

import gzip
import json
import shutil
import tarfile
import time
import uuid
import zlib
from contextlib import ExitStack
from dataclasses import replace as replace_fields
from datetime import datetime, timezone
from pathlib import Path

from tpk import corpus, db, ingest, sources
from tpk.config import RepoConfig, config_path, entry_key, load_repos, managed_repo_path
from tpk.sources import BadBundle, SourcesError

# The expensive-to-produce, portable streams. Auth streams
# (kg_users/kg_roles/kg_sessions) are environment-specific and secret-bearing,
# so they are deliberately excluded.
GRAPH_STREAMS = ["kg_nodes", "kg_edges", "kg_repos", "kg_ingest_log"]

MANIFEST_NAME = "manifest.json"
# 2 = carries source files. Without them a bundle stays version 1, which every
# tpk can load. (A tpk from before #108 does not read the version; it refuses
# an archive with sources because of the extra file, see sources.SOURCES_FILE.)
BUNDLE_VERSION = 1
BUNDLE_VERSION_SOURCES = 2
_EXT = {"Parquet": "parquet", "Native": "native"}
FORMATS = tuple(_EXT)
ARCHIVE_SUFFIX = ".tar.gz"

# A `path` in `kg_repos` is a checkout on the EXPORTING host's filesystem and
# means nothing after a cross-environment import (#102). When the entry also
# names a GitHub source the target can re-fetch from, the bundle carries an
# empty path so the Manage tab doesn't show a dead local path.
_EXPORT_EXPR = {
    ("kg_repos", "path"): "if(github != '', '', path) AS path",
}

# Fields that can quote the source text. graphify makes a `rationale` node of
# every docstring and NOTE/WHY comment, with the text itself as the node's name;
# `summary` can hold a docstring; a failed run's `error` can hold a line of the
# file the extractor stopped at. Outside public entries these are replaced by
# where the text is. A name over 120 bytes is prose, not a name.
_IS_TEXT = "(kind = 'rationale' OR length(name) > 120 OR position(name, '\\n') > 0)"
_REDACTED = {
    ("kg_nodes", "name"): f"if({_IS_TEXT}, concat(kind, ' at line ', to_string(line_start)), name)",
    ("kg_nodes", "qualified_name"): f"if({_IS_TEXT}, concat(file_path, '::', kind, '_', id), qualified_name)",
    ("kg_nodes", "summary"): "''",
    ("kg_nodes", "visibility"): "'internal'",
    # Of no entry: a log row does not say if its entry was public at the time.
    ("kg_ingest_log", "error"): "if(error = '', '', 'not exported')",
}
# A row is public when its entry is marked public NOW and, for a node, was when
# it was ingested: a node of an entry that was made public later was made from
# what was not public yet.
_PUBLIC_ROW = {"kg_nodes": "(has(%(public)s, repo) AND visibility = 'public')"}


def _export_select(stream: str, columns: list[str], table: str, where: str, public: list[str]) -> str:
    """The SELECT an export dumps. Two levels, because an alias that is also a
    column name replaces that column in every other expression of its SELECT."""
    inner = [_select_expr(stream, c, public) for c in columns]
    outer = [f"out_{c} AS {c}" if (stream, c) in _REDACTED else c for c in columns]
    return f"SELECT {', '.join(outer)} FROM (SELECT {', '.join(inner)} FROM table({table}){where})"


def _select_expr(stream: str, column: str, public: list[str]) -> str:
    hidden = _REDACTED.get((stream, column))
    if hidden is None:
        return _EXPORT_EXPR.get((stream, column), column)
    # `[]` has no element type for has(); with nothing public every row is hidden.
    expr = f"if({_PUBLIC_ROW[stream]}, {column}, {hidden})" if public and stream in _PUBLIC_ROW else hidden
    return f"{expr} AS out_{column}"


# SQL for a row's entry key, per stream -- the same identity
# `config.entry_key` computes in Python (`name@ref`, or `name` alone when the
# entry has no ref).
_KEY_EXPR = {"kg_repos": "if(ref != '', concat(name, '@', ref), name)"}


def _key_expr(stream: str) -> str:
    return _KEY_EXPR.get(stream, "repo")


def _entry_filter(stream: str, entries) -> tuple[str, dict]:
    """(`WHERE ...` clause, query parameters) selecting rows of `entries`;
    ('', {}) when `entries` is None (no filter)."""
    if entries is None:
        return "", {}
    keys = list(entries)
    if not keys:
        # `has([], x)` has no element type to infer; an empty selection is
        # simply no rows.
        return " WHERE 0", {}
    return f" WHERE has(%(entries)s, {_key_expr(stream)})", {"entries": keys}


def list_entry_keys(client, prefix: str = "") -> list[str]:
    """Every entry key the corpus registry currently holds, sorted."""
    rows = client.query(
        f"SELECT {_key_expr('kg_repos')} FROM {db.latest(db.qualified('kg_repos', prefix))}"
    ).result_rows
    return sorted(r[0] for r in rows)


# Append-only streams have no key: their row ORDER is the data (ingest.py
# picks the newest `kg_ingest_log` row per entry by `_tp_time`). Insert time
# is the only ordering, so the bundle must carry `_tp_time` for these, or
# every imported row lands on one timestamp and `started`/`ok` become
# indistinguishable (an imported entry then shows "started", later "stale").
# Keyed streams are upserted by primary key and need no such column.
TIME_ORDERED_STREAMS = frozenset({"kg_ingest_log"})


def _stream_columns(client, stream: str, prefix: str = "") -> list[str]:
    """Real, insertable columns of a stream — excludes proton's internal
    `_tp_*` pseudo-columns (except `_tp_time` on time-ordered streams, which
    is insertable and carries the row order) and any ALIAS/MATERIALIZED
    columns."""
    rows = client.query(f"DESCRIBE {db.qualified(stream, prefix)}").result_rows
    keep_time = stream in TIME_ORDERED_STREAMS
    cols = []
    for row in rows:
        name = row[0]
        default_type = row[2] if len(row) > 2 else ""
        if name == "_tp_time" and keep_time:
            cols.append(name)
            continue
        if name.startswith("_tp") or default_type in ("ALIAS", "MATERIALIZED"):
            continue
        cols.append(name)
    return cols


def _row_count(client, stream: str, prefix: str = "", entries=None) -> int:
    where, params = _entry_filter(stream, entries)
    r = client.query(f"SELECT count() FROM table({db.qualified(stream, prefix)}){where}",
                     parameters=params).result_rows
    return int(r[0][0]) if r else 0


class ExportChanged(RuntimeError):
    """An entry stopped being public, or its graph is not complete or changed,
    while the export ran."""


def plan_sources(client, prefix: str = "", entries=None) -> list[sources.SourcePlan]:
    """What an export of `entries` (None = all) would carry, entry by entry."""
    return sources.plan_export(corpus.list_entries(client, prefix=prefix),
                               ingest.graph_commits(client, prefix), entries)


def export_bundle(client, out_dir, streams=None, prefix: str = "",
                  fmt: str = "Parquet", entries=None, include_sources: bool = True,
                  only_sources=None) -> dict:
    """Stream each graph/corpus stream to `<out_dir>/<stream>.<ext>` in the
    engine's `fmt` serialization and write a manifest. Returns the manifest.

    `entries` (#104): keep only rows of these entry keys. The manifest always
    records which entries the bundle holds (`entries`, from the registry
    rows it carries) and whether it was filtered (`partial`).

    Source files (#108) of the public entries go in unless `include_sources`
    is false; `only_sources` narrows that to the entries the person was shown.
    Neither can add an entry: what is public is read here, from the registry,
    and once more when everything is written. Raises ExportChanged, with the
    written files removed, if an entry was made private in between."""
    streams = list(streams) if streams is not None else list(GRAPH_STREAMS)
    ext = _EXT.get(fmt, fmt.lower())
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    # Left over from an earlier export into this folder.
    for name in (sources.SOURCES_FILE, MANIFEST_NAME):
        (out / name).unlink(missing_ok=True)
    if entries is not None:
        entries = sorted(set(entries))
    registry = corpus.list_entries(client, prefix=prefix)
    asked = {entry_key(e) for e in registry if entries is None or entry_key(e) in entries}
    commits = ingest.graph_commits(client, prefix)
    if half := asked & ingest.unfinished(client, prefix):
        raise ExportChanged(
            f"the graph of {', '.join(sorted(half))} is not complete: an ingest or import is running, or "
            "stopped halfway. Try again when it has finished, reindex the entry, or leave it out of the export")
    public = sorted(entry_key(e) for e in registry if e.visibility == "public")
    manifest = {
        "bundle_version": BUNDLE_VERSION,
        "format": fmt,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "partial": entries is not None,
        "entries": [],
        # What each graph is from. The log rows in the bundle cannot say it: the
        # last one can be read only a moment after the graph is complete.
        "commits": {k: commits.get(k) for k in sorted(asked)},
        "streams": {},
    }
    for stream in streams:
        cols = _stream_columns(client, stream, prefix=prefix)
        fname = f"{stream}.{ext}"
        # raw_stream returns the engine's serialized bytes as a file-like
        # object; copy it out in chunks so a 300k-row stream never lands
        # wholly in memory.
        where, params = _entry_filter(stream, entries)
        if public and stream in _PUBLIC_ROW:
            params = {**params, "public": public}
        src = client.raw_stream(
            _export_select(stream, cols, db.qualified(stream, prefix), where, public),
            parameters=params, fmt=fmt)
        with open(out / fname, "wb") as fh:
            shutil.copyfileobj(src, fh)
        manifest["streams"][stream] = {
            "file": fname,
            "columns": cols,
            "rows": _row_count(client, stream, prefix=prefix, entries=entries),
        }
    if "kg_repos" in streams:
        keys = list_entry_keys(client, prefix=prefix)
        manifest["entries"] = [k for k in keys if entries is None or k in entries]
    carried: set[str] = set()
    try:
        if include_sources and {"kg_repos", "kg_nodes"} <= set(streams):
            plans = [p for p in sources.plan_export(registry, commits, entries)
                     if only_sources is None or p.entry_key in only_sources]
            section = sources.pack_sources(plans, out / sources.SOURCES_FILE)
            if section:
                manifest["bundle_version"] = BUNDLE_VERSION_SOURCES
                manifest["sources"] = section
                carried = set(section["entries"])
        # The registry may have changed while this ran.
        now = plan_sources(client, prefix, carried)
        still_public = {entry_key(e) for e in corpus.list_entries(client, prefix=prefix)
                        if e.visibility == "public"}
        exported = set(public) if entries is None else set(public) & set(entries)
        gone = exported - still_public
        gone |= {k for k in carried
                 if not any(p.entry_key == k and p.included and p.commit == commits.get(k) for p in now)}
        after = ingest.graph_commits(client, prefix)
        gone |= {k for k in asked if after.get(k) != commits.get(k)} | \
            (asked & ingest.unfinished(client, prefix))
        if gone:
            raise ExportChanged(
                f"{', '.join(sorted(gone))} changed while the export was running (not public any more, "
                "or reindexed). Nothing was exported; try again")
    except Exception:
        # Only what this export wrote: `out` can be a folder of the caller's.
        for name in [sources.SOURCES_FILE, *(i["file"] for i in manifest["streams"].values())]:
            (out / name).unlink(missing_ok=True)
        raise
    (out / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2))
    return manifest


def load_manifest(in_dir) -> dict:
    return json.loads((Path(in_dir) / MANIFEST_NAME).read_text())


def check_manifest(manifest) -> list[str]:
    """Everything in a manifest that reaches SQL or a file path, checked.
    Returns the names of the files it lists. Raises BadBundle."""
    try:
        version = manifest.get("bundle_version", 1)
        streams = manifest["streams"]
        if type(version) is not int or version > BUNDLE_VERSION_SOURCES:
            raise BadBundle(f"bundle version {version} needs a newer tpk")
        if manifest.get("format", "Parquet") not in FORMATS:
            raise BadBundle(f"unknown bundle format {manifest.get('format')!r}")
        files = []
        for stream, info in streams.items():
            # Only the graph: a bundle must not be able to bring users or roles.
            if stream not in GRAPH_STREAMS:
                raise BadBundle(f"{stream!r} is not a stream a bundle may hold")
            name = info["file"]
            if not isinstance(name, str) or not _is_flat_name(name):
                raise BadBundle(f"bundle file {name!r} has an unsafe name")
            files.append(name)
            if type(info["rows"]) is not int or not isinstance(info["columns"], list):
                raise BadBundle(f"malformed {MANIFEST_NAME}: {stream}")
        listed = manifest.get("entries")
        if listed is not None and not (isinstance(listed, list) and all(isinstance(k, str) for k in listed)):
            raise BadBundle(f"malformed {MANIFEST_NAME}: entries")
        commits = manifest.get("commits")
        if commits is not None and not (isinstance(commits, dict) and all(
                c is None or isinstance(c, str) and sources.parse_commit(c) == c for c in commits.values())):
            raise BadBundle(f"malformed {MANIFEST_NAME}: commits")
    except (KeyError, TypeError, AttributeError) as exc:
        raise BadBundle(f"malformed {MANIFEST_NAME}: {exc}") from exc
    if sources.section_entries(manifest):
        if "kg_nodes" not in streams:
            raise BadBundle("source files without the graph they belong to")
        files.append(sources.SOURCES_FILE)
    if len(set(files)) != len(files):
        raise BadBundle(f"{MANIFEST_NAME} lists a file twice")
    return files


def purge_entries(client, entries, prefix: str = "") -> None:
    """Delete the registry row, nodes and edges of each entry key (what the
    Manage tab's delete-with-purge does, for a list of keys). The append-only
    ingest log keeps its history rows: there is no DELETE on it."""
    keys = list(entries)
    if not keys:
        return
    params = {"entries": keys}
    db.delete(client, db.qualified("kg_repos", prefix),
              f"has(%(entries)s, {_key_expr('kg_repos')})", params, ("name", "ref"))
    db.delete(client, db.qualified("kg_nodes", prefix), "has(%(entries)s, repo)", params, ("id",))
    db.delete(client, db.qualified("kg_edges", prefix), "has(%(entries)s, repo)", params,
              ("src", "dst", "rel"))


def _wait_rows(client, stream: str, prefix: str, want: int, timeout: float = 60.0) -> None:
    """Block until `table(stream)` shows at least `want` rows. Keyed streams
    have a sub-second write->read lag and the append-only log a ~2s one; a
    staged load must be fully visible before it is copied out."""
    deadline = time.monotonic() + timeout
    while True:
        have = _row_count(client, stream, prefix=prefix)
        if have >= want:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"{stream}: staged {have} of {want} bundle rows became visible within {timeout:.0f}s")
        time.sleep(0.2)


def _read_registry(client, prefix: str, entries=None) -> list[RepoConfig]:
    rows = corpus.list_entries(client, prefix=prefix)
    return [e for e in rows if entries is None or entry_key(e) in entries]


def _known_paths(client, prefix: str) -> dict[str, Path]:
    """Local folders this deployment already uses, per entry key."""
    known = {entry_key(e): e.path for e in corpus.list_entries(client, prefix=prefix)
             if e.path and not e.github}
    try:
        configured = load_repos(config_path())
    except (OSError, ValueError, KeyError):
        configured = {}
    for cfg in configured.values():
        if cfg.path:
            known.setdefault(entry_key(cfg), cfg.path)
    return known


def _checked_entries(rows: list[RepoConfig], known: dict[str, Path]) -> list[RepoConfig]:
    """Registry rows from a bundle, made safe to load. A row names a folder
    `read_source` serves files from, so a local path is kept only when this
    deployment already uses that very folder for that entry; otherwise the
    entry gets its own folder in the checkout cache."""
    out = []
    for cfg in rows:
        if why := sources.unsafe_entry(cfg):
            raise BadBundle(why)
        path = None
        if not cfg.github:
            path = cfg.path if cfg.path and known.get(entry_key(cfg)) == cfg.path \
                else managed_repo_path(cfg)
        visibility = "public" if cfg.visibility == "public" else "internal"
        out.append(replace_fields(cfg, path=path, visibility=visibility))
    return out


def import_bundle(client, in_dir, prefix: str = "", replace: bool = False,
                  entries=None) -> dict:
    """Load a bundle into the current environment. Runs `ensure_schema` first
    (so a fresh env gets the streams). Returns the manifest, plus
    `loaded_sources`: the entries whose source files were installed (#108), and
    `kept_private`: entries the bundle marks public that stay private here,
    because they already were (delete the entry first to change that).

    Idempotency: `kg_nodes`/`kg_edges`/`kg_repos` are mutable, primary-keyed
    streams, so a plain load is an idempotent upsert. `kg_ingest_log` is
    append-only (no key), so a plain re-import APPENDS its provenance rows --
    harmless for `tpk status` (which takes arg_max per repo) but not deduped.
    Use `replace` to reset every target stream to exactly the bundle's rows.

    `entries` (#104): load only rows of these entry keys. The bundle files
    are then loaded into staging streams under a throwaway prefix and the
    matching rows copied into the targets engine-side, so no Python-side
    Parquet decoding is needed. With `entries`, `replace` means "replace
    THOSE entries": their existing registry row, nodes and edges are purged
    first; the other entries, and all streams, are left alone.

    The bundle is untrusted. Its registry and ingest log are always staged and
    checked first, and its source files are checked in full and unpacked into
    new folders, before anything in the target changes. From there on the
    entries count as half-written (`ingest.mark_writing`) until all is loaded.
    Also rejects a bundle
    whose columns aren't all present in the target stream (schema drift between
    the exporting and importing versions)."""
    src = Path(in_dir)
    manifest = load_manifest(src)
    for name in check_manifest(manifest):
        if not (src / name).is_file():
            raise FileNotFoundError(f"bundle file missing: {src / name}")
        if (src / name).is_symlink():
            raise BadBundle(f"bundle file {name!r} is a link")
    section = sources.section_entries(manifest)
    if section:
        sources.check_sources(src / sources.SOURCES_FILE, section)
    fmt = manifest.get("format", "Parquet")
    streams = manifest["streams"]
    db.ensure_schema(client, prefix)

    # Validate every bundled stream against the target BEFORE writing anything,
    # so a mismatch fails cleanly with nothing partially loaded.
    for stream, info in streams.items():
        target_cols = set(_stream_columns(client, stream, prefix=prefix))
        missing = [c for c in info["columns"] if c not in target_cols]
        if missing:
            raise ValueError(
                f"{stream}: target stream is missing column(s) {missing} -- "
                f"schema mismatch between the bundle and this deployment")

    selected = None if entries is None else sorted(set(entries))
    stage = f"{prefix}imp{uuid.uuid4().hex[:8]}_"
    staged_files: dict[str, Path] = {}
    run_id = f"import-{uuid.uuid4().hex[:8]}"
    locks = ExitStack()
    db.ensure_graph_streams(client, stage)
    try:
        for stream, info in streams.items():
            if selected is None and stream not in _CHECKED_STREAMS:
                continue
            with open(src / info["file"], "rb") as fh:
                client.raw_insert(table=db.qualified(stream, stage),
                                  column_names=info["columns"], insert_block=fh, fmt=fmt)
            _wait_rows(client, stream, stage, info["rows"])

        registry = _checked_entries(_read_registry(client, stage, selected),
                                    _known_paths(client, prefix))
        # A bundle must not open up an entry that is private HERE: its checkout,
        # made with this deployment's token, would become readable by anonymous
        # users and go into the next export.
        private_here = {entry_key(e) for e in corpus.list_entries(client, prefix=prefix)
                        if e.visibility != "public"}
        kept_private = sorted(entry_key(c) for c in registry
                              if c.visibility == "public" and entry_key(c) in private_here)
        bundle_runs = ingest.graph_runs(client, stage)
        # A bundle from before `commits` has only the log.
        bundle_commits = manifest.get("commits")
        if bundle_commits is None:
            bundle_commits = {k: run["commit"] for k, run in bundle_runs.items()}
        everything = replace and selected is None
        here_before = {} if everything else ingest.graph_runs(client, prefix)
        wanted = _check_source_entries(section, registry, bundle_commits, selected)
        loaded_keys = {entry_key(c) for c in registry}
        here = corpus.list_entries(client, prefix=prefix)
        others = [] if everything else [e for e in here if entry_key(e) not in loaded_keys]
        # `read_source` and the next ingest or fetch use the folder, whether or
        # not this bundle brings files for it.
        own = [c for c in registry if c.github or c.path == managed_repo_path(c)]
        for cfg in own:
            if other := sources.shares_folder_with(cfg, [*others, *registry]):
                raise BadBundle(f"{entry_key(cfg)} and {other} would use the same folder on this server. "
                                "Import only one of them, or delete the one that is here first")
        for cfg in own:
            locks.enter_context(sources.folder_lock(managed_repo_path(cfg)))
        staged_files = sources.stage_sources(
            src / sources.SOURCES_FILE, section,
            {entry_key(c): managed_repo_path(c) for c in wanted}) if wanted else {}

        changing = set()
        if streams.keys() & {"kg_nodes", "kg_edges"}:
            changing = loaded_keys | set(selected or ())
            if everything:
                changing |= {entry_key(e) for e in here}
        ingest.mark_writing(client, prefix, changing, run_id)
        if selected is None:
            _load_streams(client, src, manifest, prefix, replace)
            loaded = {stream: info["rows"] for stream, info in streams.items()}
        else:
            loaded = _copy_entries(client, manifest, stage, prefix, replace, selected)
        if "kg_repos" in streams:
            for cfg in registry:
                if entry_key(cfg) in kept_private:
                    cfg = replace_fields(cfg, visibility="internal")
                corpus.upsert_entry(client, cfg, prefix=prefix)
            if selected is not None:
                loaded["kg_repos"] = len(registry)
        _record_loaded_runs(client, prefix, registry, bundle_runs, here_before)
        ingest.mark_ok(client, prefix, {k: bundle_commits.get(k) for k in changing & loaded_keys}, run_id)
        ingest.forget_state(client, prefix, changing - loaded_keys)
        done = _install_sources([c for c in registry if entry_key(c) in changing], bundle_commits,
                                staged_files)
    finally:
        sources.discard(staged_files)
        locks.close()
        db.drop_graph_streams(client, stage)
    # Report what was actually copied, not the bundle's totals: a job or CLI
    # run that loaded one entry of a ten-entry bundle should say so.
    out = dict(manifest, loaded_sources=done, kept_private=kept_private)
    if selected is not None:
        out["loaded_entries"] = selected
        out["streams"] = {stream: dict(info, rows=loaded[stream]) for stream, info in streams.items()}
    return out


def _install_sources(registry, commits: dict, staged_files: dict[str, Path]) -> list[str]:
    """Put the unpacked files in place; the entries that got theirs."""
    done, failed = [], []
    for cfg in registry:
        key = entry_key(cfg)
        try:
            if key in staged_files:
                sources.install_bundled(cfg, staged_files.pop(key), commits[key])
                done.append(key)
            else:
                sources.drop_outdated(cfg, commits.get(key))
        except OSError as exc:
            failed.append(f"{key}: {exc.strerror or exc}")
    if failed:
        raise SourcesError("the graph was loaded, but source files could not be put in place: "
                           + "; ".join(failed))
    return done


# Staged and checked on every import, also a whole one.
_CHECKED_STREAMS = ("kg_repos", "kg_ingest_log")


def _check_source_entries(section: dict, registry: list[RepoConfig], commits: dict,
                          selected) -> list[RepoConfig]:
    """The entries whose files are to be installed. Raises BadBundle when the
    bundle's files do not fit its own graph, or belong to an entry it does not
    mark public (no tpk writes such a bundle)."""
    by_key = {entry_key(c): c for c in registry}
    wanted = []
    for key, info in section.items():
        if selected is not None and key not in selected:
            continue
        cfg = by_key.get(key)
        if cfg is None:
            raise BadBundle(f"source files of {key!r}, which is not an entry of the bundle")
        if cfg.visibility != "public":
            raise BadBundle(f"source files of {key!r}, which is not public")
        if commits.get(key) != info["commit"]:
            raise BadBundle(f"source files of {key!r} are not at the commit of its graph")
        if cfg.github or cfg.path == managed_repo_path(cfg):
            wanted.append(cfg)      # else: this deployment reads its own local folder
    return wanted


def _record_loaded_runs(client, prefix: str, registry, bundle_runs: dict, before: dict) -> None:
    """The newest `ok` row of the ingest log says which commit an entry's graph
    is from. Bundle rows keep their original time, so when this deployment had a
    LATER run of its own, that one would still win although the bundle's graph
    has just been loaded: repeat the bundle's run at the current time."""
    for cfg in registry:
        key = entry_key(cfg)
        new, old = bundle_runs.get(key), before.get(key)
        if new and old and old["at"] > new["at"] and old["commit"] != new["commit"]:
            client.insert(db.qualified("kg_ingest_log", prefix),
                          [[key, f"import-{uuid.uuid4().hex[:8]}", new["nodes"], new["edges"],
                            new["git_sha"], "ok"]],
                          column_names=["repo", "run_id", "nodes", "edges", "git_sha", "status"])


def _load_streams(client, src: Path, manifest: dict, prefix: str, replace: bool) -> None:
    """Whole load: straight from the bundle's files. `kg_repos` is only reset
    here; its rows go in one by one, checked."""
    fmt = manifest.get("format", "Parquet")
    for stream, info in manifest["streams"].items():
        if replace:
            # `replace` clears stale rows not present in the bundle. Drop +
            # recreate (synchronous DDL) rather than TRUNCATE, whose async
            # apply on a mutable stream can race -- and wipe -- the load that
            # follows. Done per stream, immediately before its load, so a
            # mid-run failure only affects the stream in flight rather than
            # leaving every earlier-dropped stream empty.
            client.command(f"DROP STREAM IF EXISTS {db.qualified(stream, prefix)}")
            db.ensure_schema(client, prefix)
        if stream == "kg_repos":
            continue
        with open(src / info["file"], "rb") as fh:
            client.raw_insert(table=db.qualified(stream, prefix),
                              column_names=info["columns"],
                              insert_block=fh, fmt=fmt)


def _copy_entries(client, manifest: dict, stage: str, prefix: str, replace: bool,
                  entries: list[str]) -> dict[str, int]:
    """Partial load (#104): copy the selected entries' rows from the staged
    streams into the targets, which are not touched before all staging has
    succeeded. Returns the number of rows copied per stream."""
    loaded: dict[str, int] = {}
    if replace:
        purge_entries(client, entries, prefix=prefix)
    for stream, info in manifest["streams"].items():
        if stream == "kg_repos":
            continue
        cols = ", ".join(info["columns"])
        # Keyed staging streams read through latest() (hides proton
        # tombstones); the append-only log reads table() so `_tp_time`
        # comes through with the row.
        source = (f"table({db.qualified(stream, stage)})" if stream in TIME_ORDERED_STREAMS
                  else db.latest(db.qualified(stream, stage)))
        where, params = _entry_filter(stream, entries)
        client.command(
            f"INSERT INTO {db.qualified(stream, prefix)} ({cols}) "
            f"SELECT {cols} FROM {source}{where}", parameters=params)
        loaded[stream] = int(client.query(
            f"SELECT count() FROM {source}{where}", parameters=params).result_rows[0][0])
    return loaded


# -- single-file transport (#102) -------------------------------------------

def pack_bundle(bundle_dir, archive_path) -> Path:
    """Tar+gzip a bundle directory into one flat archive (manifest first,
    then exactly the files the manifest lists). Returns the archive path."""
    src = Path(bundle_dir)
    manifest = load_manifest(src)
    out = Path(archive_path)
    with tarfile.open(out, "w:gz") as tar:
        tar.add(src / MANIFEST_NAME, arcname=MANIFEST_NAME)
        for name in check_manifest(manifest):
            tar.add(src / name, arcname=name)
    return out


def _is_flat_name(name: str) -> bool:
    return name == Path(name).name and not name.startswith(".") and "\\" not in name


def _check_member(m: tarfile.TarInfo):
    # Flat archive of regular files only: no directories, links, devices,
    # nested paths or `..` -- every member lands directly in the dest dir.
    if not sources.is_plain_file(m):
        raise BadBundle(f"archive member {m.name!r} is not a regular file")
    if not _is_flat_name(m.name):
        raise BadBundle(f"archive member {m.name!r} has an unsafe name")


def unpack_bundle(archive_path, dest_dir, max_members: int = 64) -> dict:
    """Extract a `pack_bundle` archive into `dest_dir`, validating every
    member BEFORE writing anything: flat regular files only, a readable
    `manifest.json`, and no file the manifest doesn't list. The source files
    inside (#108) are then checked too, still packed. Returns the manifest.
    Raises `BadBundle` on anything else."""
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    # Bundle files are compressed already, apart from the source texts and
    # `Native` dumps: 1 GB, or 20 times the archive, is plenty for a real one.
    limit = max(1024 ** 3, 20 * Path(archive_path).stat().st_size)
    members: list[tarfile.TarInfo] = []
    try:
        with gzip.open(archive_path, "rb") as gz, \
                tarfile.open(fileobj=(reader := sources.GuardedReader(gz, limit)), mode="r:") as tar:
            total = 0
            while (m := reader.next_member(tar)) is not None:
                members.append(m)
                total += max(m.size, 0)
                if len(members) > max_members:
                    raise BadBundle(f"archive has more than {max_members} members")
                _check_member(m)
                if total > limit:
                    raise BadBundle("archive unpacks to more than its size allows")
            names = [m.name for m in members]
            if len({n.casefold() for n in names}) != len(names):
                raise BadBundle("archive holds a file twice")
            if MANIFEST_NAME not in names:
                raise BadBundle(f"archive has no {MANIFEST_NAME}")
            head = members[names.index(MANIFEST_NAME)]
            if head.size > sources.GuardedReader.MAX_READ:
                raise BadBundle(f"{MANIFEST_NAME} is too large")
            try:
                manifest = json.loads(tar.extractfile(head).read())
            except (ValueError, RecursionError) as exc:
                raise BadBundle(f"malformed {MANIFEST_NAME}: {exc}") from exc
            listed = set(check_manifest(manifest))
            extra = sorted(set(names) - listed - {MANIFEST_NAME})
            if extra:
                raise BadBundle(f"archive contains files the manifest does not list: {extra}")
            missing = sorted(listed - set(names))
            if missing:
                raise BadBundle(f"manifest lists files missing from the archive: {missing}")
            for m in members:
                with tar.extractfile(m) as src, open(dest / m.name, "wb") as fh:
                    shutil.copyfileobj(src, fh)
    except (tarfile.TarError, OSError, EOFError, RecursionError, zlib.error) as exc:
        raise BadBundle(f"not a gzipped tar archive: {exc}") from exc
    if section := sources.section_entries(manifest):
        sources.check_sources(dest / sources.SOURCES_FILE, section)
    return manifest
