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
kg_repos), so an export is a WHERE on each stream's dump. An import stages the
bundle in throwaway streams, checks it there, and copies the matching rows.

One rule for both, also for a whole corpus: only rows of entries that the
registry (`kg_repos`) lists. A graph can outlive its entry ("Delete" keeps it
unless told otherwise), and the ingest log always does.

A bundle also carries the source files of the PUBLIC entries it holds (#108,
`tpk.sources`), as one more file. For every other entry it never holds source
files, but it does hold the whole graph: names, comments and docstrings.
"""

import gzip
import json
import shutil
import tarfile
import time
import uuid
import zlib
from contextlib import ExitStack, contextmanager
from dataclasses import replace as replace_fields
from datetime import datetime, timedelta, timezone
from pathlib import Path

from timeplus_connect.driver.exceptions import DatabaseError, OperationalError

from tpk import corpus, db, ingest, sources, staging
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
    # A failed run's error can hold a line of the file it stopped at. Left out
    # for every entry: a log row does not say if its entry was public then.
    ("kg_ingest_log", "error"): "if(error = '', '', 'not exported') AS error",
}


def _select_expr(stream: str, column: str) -> str:
    return _EXPORT_EXPR.get((stream, column), column)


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

    Holds rows of registered entries only. `entries` (#104): only of these. The
    manifest always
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
    keep = sorted(asked)
    commits = ingest.graph_commits(client, prefix)
    if half := asked & ingest.unfinished(client, prefix):
        raise ExportChanged(
            f"the graph of {', '.join(sorted(half))} is not complete: an ingest or import is running, or "
            "stopped halfway. Try again when it has finished, reindex the entry, or leave it out of the export")
    public = {entry_key(e) for e in registry if e.visibility == "public"}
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
        # Counted before the dump: the log can get rows in between, and an
        # import refuses a file that holds fewer than announced.
        rows = _row_count(client, stream, prefix=prefix, entries=keep)
        # raw_stream returns the engine's serialized bytes as a file-like
        # object; copy it out in chunks so a 300k-row stream never lands
        # wholly in memory.
        where, params = _entry_filter(stream, keep)
        src = client.raw_stream(
            f"SELECT {', '.join(_select_expr(stream, c) for c in cols)}"
            f" FROM table({db.qualified(stream, prefix)}){where}",
            parameters=params, fmt=fmt)
        with open(out / fname, "wb") as fh:
            shutil.copyfileobj(src, fh)
        manifest["streams"][stream] = {
            "file": fname,
            "columns": cols,
            "rows": rows,
        }
    if "kg_repos" in streams:
        keys = list_entry_keys(client, prefix=prefix)
        manifest["entries"] = [k for k in keys if k in asked]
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
        # The bundle marks these public, and an import would open them up.
        gone = (public & asked) - still_public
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
    try:
        return json.loads((Path(in_dir) / MANIFEST_NAME).read_text())
    except (OSError, ValueError) as exc:
        raise BadBundle(f"no readable {MANIFEST_NAME} in {in_dir}: {exc}") from exc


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


def _wait_rows(client, stream: str, prefix: str, want: int, timeout: float = 60.0) -> int:
    """Wait until `table(stream)` shows at least `want` rows; the number it
    shows. Keyed streams have a sub-second write->read lag and the append-only
    log a ~2s one; a staged load must be fully visible before it is checked."""
    deadline = time.monotonic() + timeout
    while (have := _row_count(client, stream, prefix=prefix)) < want and time.monotonic() < deadline:
        time.sleep(0.2)
    return have


def _stage(client, src: Path, manifest: dict, stage: str) -> None:
    """Load every file of the bundle into the streams under `stage` and see that
    all of it arrived. Raises BadBundle for a file that is damaged."""
    fmt = manifest.get("format", "Parquet")
    for stream, info in manifest["streams"].items():
        name, want = info["file"], info["rows"]
        try:
            with open(src / name, "rb") as fh:
                done = client.raw_insert(table=db.qualified(stream, stage),
                                         column_names=info["columns"], insert_block=fh, fmt=fmt)
        except OperationalError:
            raise                   # no answer from the engine: says nothing about the file
        except DatabaseError as exc:
            why = next((ln.strip() for ln in str(exc).splitlines() if "DB::" in ln), "")[:300]
            raise BadBundle(f"{name} could not be loaded, probably because it is damaged. "
                            f"Nothing here was changed. {why}".rstrip()) from exc
        # What the engine read counts, not only what the manifest announces:
        # the checks that follow must see every row.
        read = int((getattr(done, "summary", None) or {}).get("read_rows") or 0)
        have = read
        if not (0 < read < want or want > 0 == (src / name).stat().st_size):
            have = _wait_rows(client, stream, stage, max(read, want))
        if not read <= have == want:
            raise BadBundle(f"{name} does not fit {MANIFEST_NAME}, which says {want} rows: {have} can be loaded. "
                            "The file is damaged, or the corpus was changed while it was exported. "
                            "Nothing here was changed. Export the bundle again")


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


@contextmanager
def _engine_errors_explained():
    """For the person who started the import: what the engine said, and what now."""
    try:
        yield
    except DatabaseError as exc:
        lines = [ln.strip() for ln in str(exc).splitlines() if ln.strip()] or [type(exc).__name__]
        why = next((ln for ln in lines if "DB::" in ln), lines[0])[:300]
        said = "does not answer" if isinstance(exc, OperationalError) else "ended the import with an error"
        raise SourcesError(f"the engine {said}: {why}. Entries that are now marked \"graph not complete\" are "
                           "completed by the same import; if there are none, nothing was changed") from exc


@_engine_errors_explained()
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

    `entries` (#104): load only rows of these entry keys. With it, `replace`
    means "replace THOSE entries" (as far as the bundle has them): their old
    nodes and edges go; the other entries are left alone.

    Only entries of the bundle's registry are loaded. `left_out` in the result
    is {entry key: rows} of a whole load for the others.

    Only one import at a time (`staging.ImportRun`); a second one is refused.

    The bundle is untrusted. All of it is loaded into staging streams under a
    throwaway prefix and checked there, and its source files are checked in full
    and unpacked into new folders, before anything in the target changes. From
    there on the entries count as half-written (`ingest.mark_writing`) until all
    is loaded, and old rows go only when the new ones are in (`_switch`). Also
    rejects a bundle whose columns aren't all present in the target stream
    (schema drift between the exporting and importing versions)."""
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
    streams = manifest["streams"]
    if "kg_repos" not in streams:
        raise BadBundle("the bundle has no registry (kg_repos), so it does not say which entries it holds")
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
    with staging.ImportRun(client, prefix) as run:
        loaded, done, kept_private, left_out = _import(client, src, manifest, prefix, replace, selected, section, run)
    # Report what was actually copied, not the bundle's totals: a job or CLI
    # run that loaded one entry of a ten-entry bundle should say so.
    out = dict(manifest, loaded_sources=done, kept_private=kept_private, left_out=left_out)
    if selected is not None:
        out["loaded_entries"] = selected
    out["streams"] = {stream: dict(info, rows=loaded[stream]) for stream, info in streams.items()}
    return out


def _import(client, src: Path, manifest: dict, prefix: str, replace: bool, selected, section: dict,
            run: staging.ImportRun):
    """(rows per stream, entries that got files, kept private, left out)"""
    streams, stage = manifest["streams"], run.stage
    staged_files: dict[str, Path] = {}
    run_id = f"import-{uuid.uuid4().hex[:8]}"
    locks = ExitStack()
    try:
        _stage(client, src, manifest, stage)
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
        # People were told that these stay (the dialog and the command go by the manifest).
        gone = {entry_key(e) for e in here} & set(manifest.get("entries") or ()) - loaded_keys
        if everything and gone:
            raise BadBundle(f"the manifest lists {', '.join(sorted(gone))}, but the registry of the bundle "
                            "does not. Nothing here was changed. Export the bundle again")
        left_out = {} if selected is not None else _unlisted(client, stage, streams, loaded_keys)
        _check_foreign_rows(client, stage, prefix, streams, loaded_keys, left_out,
                            {entry_key(e) for e in others})
        # `read_source` and the next ingest or fetch use the folder, whether or
        # not this bundle brings files for it.
        own = [c for c in registry if c.github or c.path == managed_repo_path(c)]
        for cfg in own:
            if other := sources.shares_folder_with(cfg, [*others, *registry]):
                raise BadBundle(f"{entry_key(cfg)} and {other} would use the same folder on this server. "
                                "Import only one of them, or delete the one that is here first")
        leaving = [e for e in here if everything and entry_key(e) not in loaded_keys
                   and sources.is_managed(e) and sources.shares_folder_with(e, here)]
        for folder in sorted({managed_repo_path(c) for c in [*own, *leaving]}):
            locks.enter_context(sources.folder_lock(folder))
        staged_files = sources.stage_sources(
            src / sources.SOURCES_FILE, section,
            {entry_key(c): managed_repo_path(c) for c in wanted}) if wanted else {}

        changing = set()
        if streams.keys() & {"kg_nodes", "kg_edges"}:
            changing = set(loaded_keys)
            if everything:
                changing |= {entry_key(e) for e in here}
        run.check()
        # Before an entry is registered, its folder has no files but its own.
        for cfg in leaving:
            sources.leave_folder(cfg, here)
        shared = sources.shared_folders(here)
        named = {entry_key(e) for e in here if not e.github and sources.is_managed(e)}
        commits_here = ingest.graph_commits(client, prefix)
        for cfg in own:
            key = entry_key(cfg)
            sources.drop_foreign_files(cfg, commits_here.get(key), key in shared, named=key in named)
        ingest.mark_writing(client, prefix, changing, run_id)
        # Before the rows: an entry that is private in the bundle must be so
        # here when they can be read.
        for cfg in registry:
            if entry_key(cfg) in kept_private:
                cfg = replace_fields(cfg, visibility="internal")
            corpus.upsert_entry(client, cfg, prefix=prefix)
        loaded = _switch(client, manifest, run, prefix, sorted(loaded_keys), replace, everything)
        _record_loaded_runs(client, prefix, registry, bundle_runs, here_before)
        run.check()
        ingest.mark_ok(client, prefix, {k: bundle_commits.get(k) for k in changing & loaded_keys}, run_id)
        ingest.forget_state(client, prefix, changing - loaded_keys)
        done = _install_sources([c for c in registry if entry_key(c) in changing], bundle_commits,
                                staged_files)
    finally:
        sources.discard(staged_files)
        locks.close()
    return loaded, done, kept_private, left_out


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


# Primary keys of the two streams that hold the graph.
_GRAPH_KEYS = {"kg_nodes": ("id",), "kg_edges": ("src", "dst", "rel")}


def _staged(stream: str, stage: str) -> str:
    """The staged rows. Keyed streams read through latest() (hides proton
    tombstones); the append-only log reads table() so `_tp_time` comes through
    with the row."""
    name = db.qualified(stream, stage)
    return f"table({name})" if stream in TIME_ORDERED_STREAMS else db.latest(name)


def _unlisted(client, stage: str, streams, listed: set[str]) -> dict[str, int]:
    """{entry key: number of staged rows} of entries the bundle's registry does
    not list. They are never loaded."""
    out: dict[str, int] = {}
    for stream in streams:
        if stream == "kg_repos":
            continue
        for key, n in client.query(f"SELECT repo, count() FROM {_staged(stream, stage)} GROUP BY repo").result_rows:
            if key not in listed:
                out[key] = out.get(key, 0) + int(n)
    return dict(sorted(out.items()))


def left_out_text(left_out: dict[str, int]) -> str:
    return ("left out: " + ", ".join(f"{n} {'row' if n == 1 else 'rows'} of {key or '(no entry)'}"
                                     for key, n in left_out.items())
            + " (not in the registry of the bundle)")


def _check_foreign_rows(client, stage: str, prefix: str, streams, loaded: set[str], left_out: dict[str, int],
                        others: set[str]) -> None:
    """Raises BadBundle when the bundle brings a graph for one of `others`, the
    entries here that this import is not about, or would write over a row of one."""
    if not others:
        return
    way_out = "Nothing here was changed. Pick the entries to import, or export the bundle again"
    graph = [s for s in _GRAPH_KEYS if s in streams]
    found = {r[0] for s in graph if left_out for r in client.query(
        f"SELECT DISTINCT repo FROM {_staged(s, stage)}").result_rows} & left_out.keys() & others
    if found:
        raise BadBundle(f"the bundle holds graph rows of {', '.join(sorted(found))}, which its registry does not "
                        f"list and which {'is an entry' if len(found) == 1 else 'are entries'} here. {way_out}")
    for stream in graph:
        pk = ", ".join(_GRAPH_KEYS[stream])
        where, params = _entry_filter(stream, loaded)
        taken = {r[0] for r in client.query(
            f"SELECT DISTINCT repo FROM {db.latest(db.qualified(stream, prefix))}"
            f" WHERE ({pk}) IN (SELECT {pk} FROM {_staged(stream, stage)}{where})", parameters=params).result_rows}
        if taken & others:
            raise BadBundle(f"{stream} of the bundle has rows with the keys of rows of "
                            f"{', '.join(sorted(taken & others))} here, and would write over them. "
                            "Nothing here was changed")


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


def _switch(client, manifest: dict, run: staging.ImportRun, prefix: str, keys: list[str], replace: bool,
            everything: bool) -> dict[str, int]:
    """Copy the staged rows of the entries `keys` into the targets, engine-side.
    Returns the number of rows per stream.

    With `replace`, old rows go only after the new ones are in: those of `keys`
    that the bundle does not have, or (`everything`) of all entries. So at no
    point is a graph missing; if the engine fails in between, new and old rows
    are there together, the entries stay "writing" and the same import
    completes them.

    The new rows of the graph all get one `updated_at`, later than any here, and
    the old ones are those before it. The engine carries out a DELETE a moment after it has
    answered, and tries for ever if it cannot: so the condition must not need
    anything besides the row itself, least of all a staging stream. Then it does
    not matter where the wait for it ends. New rows can be read a moment later
    too: each step waits for the one before it. The ingest log has no DELETE: a
    whole replace has to make it anew. It comes last, when the graph is complete."""
    streams, stage = manifest["streams"], run.stage
    loaded = {"kg_repos": len(keys)}

    def copy(stream: str, column=lambda c: c, more=()) -> None:
        run.check()
        cols = [*(c for c in streams[stream]["columns"] if c not in more), *more]
        where, params = _entry_filter(stream, keys)
        client.command(
            f"INSERT INTO {db.qualified(stream, prefix)} ({', '.join(cols)}) "
            f"SELECT {', '.join(column(c) for c in cols)} FROM {_staged(stream, stage)}{where}", parameters=params)
        loaded[stream] = int(client.query(
            f"SELECT count() FROM {_staged(stream, stage)}{where}", parameters=params).result_rows[0][0])

    def delete(stream: str, old: str, params: dict, pk: tuple[str, ...]) -> None:
        run.check()
        target = db.qualified(stream, prefix)
        db.delete(client, target, old, params, pk)
        _wait_until(client, f"SELECT count() = 0 FROM {db.latest(target)} WHERE {old}", params,
                    f"deleted the old rows of {stream}")

    graph = [s for s in _GRAPH_KEYS if s in streams]
    now = db.next_moment(client, prefix)[1] if graph else ""
    for stream in graph:
        copy(stream, lambda c: now if c == "updated_at" else c, more=("updated_at",))
    for stream in graph:
        _wait_until(client, f"SELECT count() >= {loaded[stream]} FROM {db.latest(db.qualified(stream, prefix))}"
                            f" WHERE updated_at >= {now}", {}, f"stored the new rows of {stream}")
    if replace:
        for stream in graph:
            where, params = ("", {}) if everything else _entry_filter(stream, keys)
            delete(stream, f"{where.removeprefix(' WHERE ')}{' AND ' if where else ''}updated_at < {now}",
                   params, _GRAPH_KEYS[stream])
    if everything:
        where, params = _entry_filter("kg_repos", keys)
        delete("kg_repos", f"NOT ({where.removeprefix(' WHERE ')})", params, ("name", "ref"))
    if "kg_ingest_log" in streams:
        loaded["kg_ingest_log"] = 0
        if graph:           # else its runs are not those of the graph that is here
            run.check()
            if everything:
                client.command(f"DROP STREAM IF EXISTS {db.qualified('kg_ingest_log', prefix)}")
                db.ensure_graph_streams(client, prefix)
            copy("kg_ingest_log", _not_in_the_future(client, stage))
    return loaded


def _wait_until(client, query: str, params: dict, what: str, timeout: float = 300.0) -> None:
    """Wait until `query` answers yes."""
    deadline = time.monotonic() + timeout
    while not client.query(query, parameters=params).result_rows[0][0]:
        if time.monotonic() > deadline:
            raise SourcesError(f"the engine has not {what} in {timeout:.0f} seconds. The entries are not "
                               "complete; run the same import again")
        time.sleep(0.2)


def _not_in_the_future(client, stage: str):
    """The log's order is that of `_tp_time`. Rows from a server whose clock is
    ahead would stay the newest here, whatever runs later: move them all back by
    the same time, so that the last one is from now."""
    newest, now = client.query(
        f"SELECT max(_tp_time), now64(3, 'UTC') FROM {_staged('kg_ingest_log', stage)}").result_rows[0]
    ahead = max(-((now - newest) // timedelta(milliseconds=1)), 0)
    return lambda c: f"_tp_time - INTERVAL {ahead} MILLISECOND" if ahead and c == "_tp_time" else c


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
