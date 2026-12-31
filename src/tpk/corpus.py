"""The corpus store: kg_repos is the source of truth for what the graph
indexes. repos.toml seeds it; the management API and CLI mutate it."""

import logging
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from tpk import db, sources
from tpk.config import RepoConfig, entry_key, load_repos, managed_repo_path, resolved_repo_path

logger = logging.getLogger(__name__)

_COLUMNS = [
    "name", "ref", "github", "path", "enabled", "visibility",
    "extraction", "description", "updated_at",
]


def _row(cfg: RepoConfig) -> list:
    return [
        cfg.name, cfg.ref, cfg.github, str(cfg.path) if cfg.path else "",
        cfg.enabled, cfg.visibility, cfg.extraction, cfg.description,
        datetime.now(timezone.utc),
    ]


def _to_cfg(row) -> RepoConfig:
    name, ref, github, path, enabled, visibility, extraction, description, _ = row
    return RepoConfig(
        name=name, ref=ref, github=github, path=Path(path) if path else None,
        enabled=bool(enabled), visibility=visibility, extraction=extraction,
        description=description,
    )


def upsert_entry(client, cfg: RepoConfig, prefix: str = "") -> None:
    client.insert(db.qualified("kg_repos", prefix), [_row(cfg)], column_names=_COLUMNS)


# One entry at a time: the next one must see the one before it.
_adding = threading.Lock()


def add_entry(client, cfg: RepoConfig, prefix: str = "") -> None:
    """Add an entry, or change one: for every way but an import, which does the
    same checks for all of its entries together. Raises SourcesError, with
    nothing changed, when the entry would not have a folder of its own."""
    from tpk import ingest

    key = entry_key(cfg)
    with _adding:
        entries = list_entries(client, prefix=prefix)
        if other := sources.shares_folder_with(cfg, entries):
            raise sources.SourcesError(
                f"{key} would use the same folder on this server as {other}. It was not added or changed. "
                f"Delete {other} first, or use another name or ref")
        had_folder = {entry_key(e) for e in entries if sources.is_managed(e)}
        if sources.is_managed(cfg) and key not in had_folder and managed_repo_path(cfg).exists():
            with sources.folder_lock(managed_repo_path(cfg)):
                sources.drop_unknown_files(cfg, ingest.graph_commits(client, prefix).get(key))
        upsert_entry(client, cfg, prefix=prefix)
        deadline = time.monotonic() + 5
        while find_entry(client, cfg.name, cfg.ref, prefix=prefix) is None and time.monotonic() < deadline:
            time.sleep(0.05)


def list_entries(client, prefix: str = "") -> list[RepoConfig]:
    rows = client.query(
        f"SELECT {', '.join(_COLUMNS)} FROM {db.latest(db.qualified('kg_repos', prefix))}"
        " ORDER BY name, ref"
    ).result_rows
    return [_to_cfg(r) for r in rows]


def find_entry(client, name: str, ref: str, prefix: str = "") -> RepoConfig | None:
    rows = client.query(
        f"SELECT {', '.join(_COLUMNS)} FROM {db.latest(db.qualified('kg_repos', prefix))}"
        " WHERE name = %(n)s AND ref = %(r)s",
        parameters={"n": name, "r": ref},
    ).result_rows
    return _to_cfg(rows[0]) if rows else None


def set_enabled(client, name: str, ref: str, enabled: bool, prefix: str = "") -> bool:
    cfg = find_entry(client, name, ref, prefix=prefix)
    if cfg is None:
        return False
    upsert_entry(client, replace(cfg, enabled=enabled), prefix=prefix)
    return True


def delete_entry(
    client, name: str, ref: str, prefix: str = "", purge: bool = False
) -> bool:
    """Raises SourcesError, with nothing changed, when the files have to go
    and a job is using them."""
    entries = list_entries(client, prefix=prefix)
    cfg = next((e for e in entries if (e.name, e.ref) == (name, ref)), None)
    if cfg is None:
        return False
    if sources.is_managed(cfg) and sources.shares_folder_with(cfg, entries):
        # The folder goes with this entry; the one that stays gets its files anew.
        folder = managed_repo_path(cfg)
        with sources.folder_lock(folder):
            if folder.exists():
                sources.remove_folder(folder)
    db.delete(client, db.qualified("kg_repos", prefix), "name = %(n)s AND ref = %(r)s",
              {"n": name, "r": ref}, ("name", "ref"))
    if purge:
        key = entry_key(cfg)
        db.delete(client, db.qualified("kg_nodes", prefix), "repo = %(k)s", {"k": key}, ("id",))
        db.delete(client, db.qualified("kg_edges", prefix), "repo = %(k)s", {"k": key},
                  ("src", "dst", "rel"))
    return True


def enabled_keys(client, prefix: str = "") -> list[str]:
    rows = client.query(
        f"SELECT name, ref FROM {db.latest(db.qualified('kg_repos', prefix))} WHERE enabled"
        " ORDER BY name, ref"
    ).result_rows
    return [f"{n}@{r}" if r else n for n, r in rows]


def seed_from_toml(client, toml_path: Path, prefix: str = "") -> int:
    """Entries of the file that are not in the store yet. One that cannot be
    added is left out with a warning: the server must start without it."""
    existing = {(e.name, e.ref) for e in list_entries(client, prefix=prefix)}
    added = 0
    for cfg in load_repos(toml_path).values():
        if (cfg.name, cfg.ref) not in existing:
            try:
                add_entry(client, cfg, prefix=prefix)
                added += 1
            except sources.SourcesError as exc:
                logger.warning("%s: %s", toml_path.name, exc)
    return added


def entry_paths(entries: list[RepoConfig]) -> dict[str, Path]:
    return {entry_key(e): resolved_repo_path(e) for e in entries}


def enabled_keys_from(entries: list[RepoConfig]) -> list[str]:
    return [entry_key(e) for e in entries if e.enabled]
