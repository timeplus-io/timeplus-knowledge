"""Fetch GitHub-sourced repos at a pinned ref into the checkout cache.

Auth: if GITHUB_TOKEN is set, git receives it through an in-process
credential helper (the token never appears in argv or error output), for
TOKEN_URL and no other host; otherwise plain https is used (public repos, or
a host git credential helper such as gh/osxkeychain).

A checkout holds the files as they are committed: no filter (Git LFS among
them) and no hook of this host runs on it.
"""

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from tpk.config import RepoConfig, resolved_repo_path


class FetchError(RuntimeError):
    pass


TOKEN_URL = "https://github.com"
_HELPER = '!f() { echo "username=x-access-token"; echo "password=$GITHUB_TOKEN"; }; f'


def _git(args: list[str], cwd: Path | None = None, env: dict | None = None) -> str:
    cmd = ["git", "-c", f"core.hooksPath={os.devnull}"]
    if os.environ.get("GITHUB_TOKEN"):
        # The empty value first drops the helpers of the host (Apple's git comes
        # with osxkeychain): one of them could answer in place of the token, and
        # git would hand the token to all of them to store. git asks per URL,
        # after a redirect for the new one, so no other host gets the token.
        cmd += ["-c", "credential.helper=", "-c", f"credential.{TOKEN_URL}.helper={_HELPER}"]
    cmd += args
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, **env} if env else None)
    if proc.returncode != 0:
        verb = next(a for a in args if not a.startswith("-") and "=" not in a)
        raise FetchError(f"git {verb} failed: {proc.stderr[-500:]}")
    return proc.stdout


def clone_url(github: str) -> str:
    return f"https://github.com/{github}.git"


def _no_filters(repo: Path) -> None:
    """Before the first file is written: `info/attributes` goes before every
    .gitattributes of the repository, whatever filters the host has set up."""
    info = repo / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("* -filter\n")


def same_remote(a: str, b: str) -> bool:
    """Do two remote URLs name the same repository? (https / ssh form, with or
    without `.git`)"""
    def plain(url: str) -> str:
        url = re.sub(r"^(?:ssh://)?git@github\.com[:/]", "https://github.com/", url.strip())
        url = re.sub(r"^https://[^/@]*@", "https://", url)
        return url.rstrip("/").removesuffix(".git").casefold()
    return plain(a) == plain(b)


def _explain(cfg: RepoConfig, stderr: str) -> str:
    """git's reason as something the person can act on."""
    low = stderr.lower()
    if any(t in low for t in ("could not read username", "could not read password",
                              "authentication failed", "repository not found", "returned error: 403",
                              "returned error: 401", "terminal prompts disabled")):
        if os.environ.get("GITHUB_TOKEN"):
            return (f"the GITHUB_TOKEN of this server cannot read {cfg.github} "
                    "(or the repository does not exist). Give the token read access and try again")
        return (f"{cfg.github} cannot be read without a login. If it is private, set GITHUB_TOKEN "
                "(read access) on this server and try again")
    return stderr.strip()[-500:]


def checkout_commit(cfg: RepoConfig, commit: str, dest: Path) -> None:
    """Check out `commit` of cfg.github into the new folder `dest`. Asks for the
    commit itself, so a branch that has moved on since does not matter. Never
    prompts for a login."""
    env = {"GIT_TERMINAL_PROMPT": "0"}
    try:
        _git(["init", "-q", str(dest)], env=env)
        _no_filters(dest)
        _git(["remote", "add", "origin", clone_url(cfg.github)], cwd=dest, env=env)
        _git(["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60",
              "fetch", "-q", "--no-tags", "--depth", "1", "origin", "--", commit], cwd=dest, env=env)
        _git(["checkout", "-q", "--detach", "FETCH_HEAD"], cwd=dest, env=env)
        got = _git(["rev-parse", "HEAD"], cwd=dest, env=env).strip()
    except FetchError as exc:
        low = str(exc).lower()
        if any(t in low for t in ("not our ref", "unadvertised object", "remote ref",
                                             "not a valid object")):
            raise FetchError(
                f"commit {commit[:12]}, which the graph was made from, is not in {cfg.github} "
                "any more. Reindex the entry to get a graph and files that match") from exc
        raise FetchError(_explain(cfg, str(exc))) from exc
    if got != commit:
        raise FetchError(f"{cfg.github} answered with commit {got[:12]} instead of {commit[:12]}")


def fetch_github_repo(cfg: RepoConfig) -> Path:
    """Clone (or update) cfg.github at cfg.ref; returns the checkout path.

    Tag refs are effectively immutable: an existing checkout is refreshed
    with a cheap shallow fetch + reset, which is a no-op for unchanged tags
    and picks up new commits for branch refs.
    """
    # Defense in depth: the API route validates `ref` already, but a
    # leading '-' would otherwise let git parse the ref as an option (e.g.
    # `--upload-pack=...`). CLI/repos.toml callers go through this too.
    if cfg.ref.startswith("-"):
        raise ValueError(f"invalid ref {cfg.ref!r}: must not start with '-'")
    from tpk.sources import install, is_own, record_checkout

    dest = resolved_repo_path(cfg)
    if (dest / ".git").is_dir() and is_own(cfg):
        # `--` stops git from parsing `cfg.ref` as an option even if the
        # leading-'-' guard above were ever bypassed (e.g. a future caller).
        # The same repository, maybe by another form of its URL.
        _git(["remote", "set-url", "origin", clone_url(cfg.github)], cwd=dest)
        _no_filters(dest)
        _git(["fetch", "--depth", "1", "origin", "--", cfg.ref], cwd=dest)
        _git(["reset", "--hard", "FETCH_HEAD"], cwd=dest)
        record_checkout(cfg, dest)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)

    def clone(into: Path) -> None:
        _git(["clone", "--no-checkout", "--depth", "1", "--branch", cfg.ref, "--",
              clone_url(cfg.github), str(into)])
        _no_filters(into)
        _git(["reset", "-q", "--hard"], cwd=into)
        record_checkout(cfg, into)

    if not dest.is_dir() or not any(dest.iterdir()):
        clone(dest)
        return dest
    # Files from an imported bundle (#108), or a checkout that is not known to be
    # of this entry: clone beside it and swap, so nothing of it is left.
    new = dest.with_name(f"{dest.name}@new-{uuid.uuid4().hex[:8]}")
    try:
        clone(new)
        install(new, dest, None)
    finally:
        shutil.rmtree(new, ignore_errors=True)
    return dest
