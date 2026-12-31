"""KnowledgeGraph: the single read path over the kg_* streams.

Consumed by the MCP server (this plan) and the LangGraph agent (follow-up plan).
"""

import math
import threading
import time
from contextvars import ContextVar
from pathlib import Path

from tpk import db
from tpk.config import entry_key, resolved_repo_path
from tpk.limits import BUDGET, ToolTimeout, run_with_deadline  # noqa: F401 (re-exported)
from tpk.sources import has_files, is_managed, is_of_another, is_own

# Per-request cap on which corpus entry keys are queryable. `None` means
# unrestricted (admin chat, MCP server, CLI). Set/reset by the /chat
# handler for non-admin users; langchain-core's executor copies the
# contextvars context into tool threads, so tool calls observe it.
ROLE_SCOPE: ContextVar[frozenset[str] | None] = ContextVar("ROLE_SCOPE", default=None)


class SourceUnavailable(ValueError):
    """The graph covers this repo, but its files are not on this server -- the
    normal state of a deployment that only imported a corpus bundle (#106).
    `str()` is written for the model that called read_source; `short` for a
    person looking at the UI."""

    def __init__(self, repo: str, known: str = "", shared: bool = False, foreign: bool = False):
        self.short = f"The source files of {repo} are not on this server; only its knowledge graph is."
        if shared:      # does not say with which: the reader may not know that one
            self.short = (f"The source files of {repo} are not used on this server: another entry has the same "
                          "folder, and whoever manages the corpus has to delete one of the two. "
                          "Its knowledge graph works.")
        elif foreign:
            self.short = (f"The source files of {repo} are not used on this server: they are not known to be of "
                          "this entry. Whoever manages the corpus can fetch them or reindex the entry. "
                          "Its knowledge graph works.")
        super().__init__(
            f"SOURCE_UNAVAILABLE: {self.short} Do not call read_source for {repo} again, with "
            "this or any other path. Work from the graph: search_entities (file names and paths "
            "match too), get_entity, neighbors. If the answer needs the text of the file, say so "
            "and name the file; do not guess what it contains." + known)


NODE_FIELDS = [
    "id", "repo", "kind", "name", "qualified_name", "file_path",
    "line_start", "line_end", "summary", "community", "visibility",
]
EDGE_FIELDS = ["src", "dst", "rel", "confidence", "repo"]


class _LockedRows:
    """Mimics timeplus_connect's `client.query(...)` return value (just the
    `.result_rows` attribute `tpk.corpus`'s helpers read)."""

    __slots__ = ("result_rows",)

    def __init__(self, rows: list[tuple]):
        self.result_rows = rows


class _LockedClientProxy:
    """Adapts `KnowledgeGraph._query_rows` to the `client.query(...)
    .result_rows` shape so `tpk.corpus` functions (written against a plain
    timeplus_connect client) can be reused from inside KnowledgeGraph
    without opening a second, unlocked path to `self.client`."""

    def __init__(self, kg: "KnowledgeGraph"):
        self._kg = kg

    def query(self, sql: str, parameters: dict | None = None) -> _LockedRows:
        return _LockedRows(self._kg._query_rows(sql, parameters=parameters))


class KnowledgeGraph:
    MAX_DEPTH = 3
    MAX_NODES_PER_HOP = 200
    # A path needs more headroom than a neighborhood-depth query -- the two
    # endpoints can be much further apart than a local BFS neighborhood.
    MAX_PATH_DEPTH = 12
    # path_between explores from BOTH ends and stops at a total-visited budget,
    # instead of cutting each hop to an arbitrary `sorted(frontier)[:200]` --
    # that cut hid real paths behind any wide fan-out (#17).
    MAX_PATH_VISITED = 5000
    PATH_HINTS = 15
    # "How does A reach B" is a CALL chain: directed, call relations only.
    CALL_RELS = ("calls", "indirect_call")
    # May be the endpoint of a related-path, never the bridge: two files that
    # include the same header, or two functions that mention `String`, are not
    # thereby related. These are also the graph's biggest hubs.
    CONNECTOR_KINDS = ("symbol", "file")
    _IN_CHUNK = 1000
    MAX_SOURCE_LINES = 400
    # Output bounds (#76): every tool result lands in an LLM context -- the
    # chat agent's or a remote MCP client's -- so none may be unbounded. The
    # search ceiling matches the Explorer API's own (graph_api: le=200).
    MAX_SEARCH_RESULTS = 200
    DEFAULT_COMMUNITIES = 50
    MAX_COMMUNITIES = 200
    COMMUNITY_LABEL_SIZE = 3
    # What read_source lists from the graph when it has no file to read.
    MAX_OUTLINE = 40
    MAX_SAME_NAME_PATHS = 10

    def __init__(self, client, stream_prefix: str = "",
                 repo_paths: dict[str, Path] | None = None,
                 corpus_ttl: float = 5.0, repos: dict | None = None):
        self.client = client
        self.prefix = stream_prefix
        self.repo_paths = repo_paths or {}
        self._static = repos or {}      # the entries behind `repo_paths`
        # timeplus_connect forbids concurrent queries within one session
        # ("Attempt to execute concurrent queries within the same session").
        # KnowledgeGraph's single client is shared across LangGraph's
        # thread-pooled parallel tool calls and across concurrent /chat
        # requests (both the MCP server and the FastAPI app cache one
        # KnowledgeGraph per process), so every call into `self.client` must
        # be serialized through this lock.
        self._lock = threading.Lock()
        self._corpus_ttl = corpus_ttl
        self._corpus_cached_at = 0.0
        self._corpus_keys: list[str] | None = None
        self._corpus_paths: dict[str, Path] = {}
        self._entries: dict = {}
        # Entries without a folder of their own, and those folders.
        self._shared: dict[str, Path] = {}

    # -- internals ---------------------------------------------------------

    def _query_rows(self, sql: str, parameters: dict | None = None) -> list[tuple]:
        """The single choke point for talking to `self.client` -- holds
        `self._lock` for the duration of the call so overlapping tool calls
        (parallel LangGraph tool dispatch, concurrent /chat requests, the MCP
        server) never issue concurrent queries on the shared session."""
        budget = BUDGET.get()
        if budget is None:
            with self._lock:
                return self.client.query(sql, parameters=parameters).result_rows
        with budget.hold(self._lock):
            left = budget.check()
            try:
                # The engine gives up too, so an abandoned call frees the session.
                return self.client.query(
                    sql, parameters=parameters,
                    settings={"max_execution_time": math.ceil(left)},
                ).result_rows
            except Exception as exc:
                try:
                    budget.check()
                except ToolTimeout as timeout:
                    raise timeout from exc
                raise

    def corpus_entries(self) -> list:
        """Every registry entry, enabled or not. Raises when it cannot be read."""
        from tpk import corpus

        return corpus.list_entries(_LockedClientProxy(self), prefix=self.prefix)

    def _corpus_state(self) -> tuple[list[str] | None, dict[str, Path]]:
        """Enabled entry keys + their resolved paths, cached for
        `corpus_ttl` seconds. `(None, {})` means the kg_repos store is
        absent/empty (or unreadable) -> no filtering, static repo_paths
        only. An empty-but-present list (`[]`, store non-empty but every
        entry disabled) is a real "match nothing" state, distinct from
        `None` -- callers must not treat it as unfiltered."""
        now = time.monotonic()
        if self._corpus_cached_at and now - self._corpus_cached_at < self._corpus_ttl:
            return self._corpus_keys, self._corpus_paths
        keys: list[str] | None = None
        paths: dict[str, Path] = {}
        shared: dict[str, Path] = {}
        try:
            from tpk import corpus, sources

            entries = self.corpus_entries()
            if entries:
                self._entries = {entry_key(e): e for e in entries}
                keys = corpus.enabled_keys_from(entries)
                paths = corpus.entry_paths([e for e in entries if e.enabled])
                # Of all entries: one that is switched off has its files there too.
                two = sources.shared_folders(entries)
                shared = {k: p for k, p in corpus.entry_paths(entries).items() if k in two}
        except ToolTimeout:
            raise  # never cache "no filtering" because one call ran out of time
        except Exception:
            keys, paths = None, {}
            shared = self._shared       # what is known to be shared stays so
        # Intentionally written without `self._lock`. This is a benign race
        # under the GIL: two threads refreshing concurrently at worst both
        # recompute and each write the (same-shaped) result -- a redundant
        # `list_entries` round-trip, never a torn read (each assignment here
        # is a single reference swap) or inconsistent data. Leave it
        # unlocked: `self._lock` is a plain (non-reentrant) `threading.Lock`,
        # and the fetch just above already goes through `_query_rows`, which
        # itself takes `self._lock` -- wrapping this whole method in
        # `self._lock` too would self-deadlock the thread that refreshes the
        # cache.
        self._shared = shared
        self._corpus_keys, self._corpus_paths = keys, paths
        self._corpus_cached_at = now
        return keys, paths

    def _scoped_corpus_state(self) -> tuple[list[str] | None, dict[str, Path]]:
        """`_corpus_state()` with the per-request role scope applied.
        Semantics: corpus None + scope None -> no filter; corpus None +
        scope set -> filter to scope; corpus list + scope None -> corpus
        list; both set -> intersection (possibly empty)."""
        keys, paths = self._corpus_state()
        scope = ROLE_SCOPE.get()
        if scope is None:
            return keys, paths
        if keys is None:
            return sorted(scope), {k: p for k, p in paths.items() if k in scope}
        return ([k for k in keys if k in scope],
                {k: p for k, p in paths.items() if k in scope})

    def _nodes_by_ids(self, ids: list[str]) -> list[dict]:
        if not ids:
            return []
        clauses, params = ["id IN %(ids)s"], {"ids": ids}
        active, _ = self._scoped_corpus_state()
        if active is not None:
            clauses.append("repo IN %(active_repos)s")
            params["active_repos"] = active or ["__none__"]
        rows = self._query_rows(
            f"SELECT {', '.join(NODE_FIELDS)} FROM {db.latest(db.qualified('kg_nodes', self.prefix))}"
            f" WHERE {' AND '.join(clauses)}",
            parameters=params,
        )
        return [dict(zip(NODE_FIELDS, r)) for r in rows]

    def _edges_touching(self, ids: list[str], rels, direction: str, confidence) -> list[dict]:
        clauses, params = [], {"ids": ids}
        if direction == "out":
            clauses.append("src IN %(ids)s")
        elif direction == "in":
            clauses.append("dst IN %(ids)s")
        else:
            clauses.append("(src IN %(ids)s OR dst IN %(ids)s)")
        if rels:
            clauses.append("rel IN %(rels)s")
            params["rels"] = rels
        if confidence:
            clauses.append("confidence = %(conf)s")
            params["conf"] = confidence
        active, _ = self._scoped_corpus_state()
        if active is not None:
            clauses.append("repo IN %(active_repos)s")
            params["active_repos"] = active or ["__none__"]
        rows = self._query_rows(
            f"SELECT {', '.join(EDGE_FIELDS)} FROM {db.latest(db.qualified('kg_edges', self.prefix))}"
            f" WHERE {' AND '.join(clauses)}",
            parameters=params,
        )
        return [dict(zip(EDGE_FIELDS, r)) for r in rows]

    # -- public tools ------------------------------------------------------

    def search_entities(self, query, kinds=None, repos=None, limit=20):
        tokens = [t for t in query.split() if t]
        if not tokens:
            return []
        limit = min(max(int(limit), 1), self.MAX_SEARCH_RESULTS)
        token_exprs, params = [], {"q": query.lower(), "limit": limit}
        for i, tok in enumerate(tokens):
            params[f"t{i}"] = f"%{tok.lower()}%"
            token_exprs.append(
                f"(lower(name) LIKE %(t{i})s OR lower(qualified_name) LIKE %(t{i})s"
                f" OR lower(summary) LIKE %(t{i})s)"
            )
        filters = []
        if kinds:
            filters.append("kind IN %(kinds)s")
            params["kinds"] = kinds
        if repos:
            # Accept either the full entry key (name@ref) or the bare repo
            # name: the chat agent and Explorer UI often pass just
            # "proton-enterprise" while nodes are keyed "proton-enterprise@ref".
            # Match the full `repo` OR its name part (before the first '@'), so
            # an agent that drops the ref still filters to the right corpus.
            filters.append(
                "(repo IN %(repos)s OR splitByChar('@', repo)[1] IN %(repos)s)"
            )
            params["repos"] = repos
        active, _ = self._scoped_corpus_state()
        if active is not None:
            filters.append("repo IN %(active_repos)s")
            params["active_repos"] = active or ["__none__"]

        def _run(where_clauses, order):
            return self._query_rows(
                f"SELECT {', '.join(NODE_FIELDS)} FROM {db.latest(db.qualified('kg_nodes', self.prefix))}"
                f" WHERE {' AND '.join(where_clauses)}"
                f" ORDER BY {order} LIMIT %(limit)s",
                parameters=params,
            )

        rows = _run(
            token_exprs + filters,
            "(lower(name) = %(q)s) DESC, length(name) ASC",
        )
        if not rows and len(tokens) > 1:
            # Strict all-tokens match found nothing; fall back to any-token
            # matching ranked by how many tokens matched, so phrase-like
            # queries still surface the closest entities.
            score = " + ".join(f"({e})" for e in token_exprs)
            params["score_min"] = 0
            rows = _run(
                [f"({score}) > %(score_min)s"] + filters,
                f"({score}) DESC, length(name) ASC",
            )
        return [dict(zip(NODE_FIELDS, r)) for r in rows]

    def get_entity(self, entity_id: str):
        hits = self._nodes_by_ids([entity_id])
        return hits[0] if hits else None

    def neighbors(self, entity_id, rels=None, direction="both", depth=1, confidence=None):
        depth_used = min(max(depth, 1), self.MAX_DEPTH)
        seen = {entity_id}
        frontier = [entity_id]
        all_edges: dict[tuple, dict] = {}
        for _ in range(depth_used):
            if not frontier:
                break
            edges = self._edges_touching(frontier, rels, direction, confidence)
            next_frontier = set()
            for e in edges:
                all_edges[(e["src"], e["dst"], e["rel"])] = e
                for endpoint in (e["src"], e["dst"]):
                    if endpoint not in seen:
                        next_frontier.add(endpoint)
            frontier = sorted(next_frontier)[: self.MAX_NODES_PER_HOP]
            seen.update(frontier)
        # Truncating the frontier to MAX_NODES_PER_HOP can leave `all_edges`
        # referencing endpoints that never made it into `seen` (and thus
        # never into the returned nodes) -- filter against the node rows we
        # actually fetched (not just `seen`) so a dangling edge whose
        # endpoint row is missing from kg_nodes (e.g. partial ingest
        # failure) can't leak into the returned edge list either.
        nodes = self._nodes_by_ids(sorted(seen))
        returned_ids = {n["id"] for n in nodes}
        edges = [e for e in all_edges.values() if e["src"] in returned_ids and e["dst"] in returned_ids]
        return {
            "nodes": nodes,
            "edges": edges,
            "depth_used": depth_used,
        }

    def path_between(self, id_a, id_b, max_depth: int = 8, mode: str = "auto"):
        """How are A and B connected?

        mode="calls":   a DIRECTED call chain (CALL_RELS), tried A->B then B->A;
                        the path is always listed caller-first and `direction`
                        says which way it runs.
        mode="related": an undirected path over every relation, never routed
                        THROUGH a connector node (CONNECTOR_KINDS).
        mode="auto":    calls first, then related -- and the result says which
                        one it is, because a related path is NOT a call chain.

        Always returns a dict. When nothing is found it carries `note` (why) and
        the direct `callees_of_a` / `callers_of_b`, so the caller has a next step
        -- a thin result usually means the graph doesn't record the hop (virtual
        dispatch, a member call graphify could not type), not that it isn't there.
        """
        if mode not in ("auto", "calls", "related"):
            raise ValueError("mode must be one of: auto, calls, related")
        depth = min(max(int(max_depth), 1), self.MAX_PATH_DEPTH)
        out = {"found": False, "mode": None, "direction": None, "path": [], "note": ""}
        if id_a == id_b:
            nodes = self._nodes_by_ids([id_a])
            return {**out, "found": bool(nodes), "path": nodes, "note": "same entity"}

        reasons = []
        if mode in ("auto", "calls"):
            for direction, (src, dst) in (("a_to_b", (id_a, id_b)), ("b_to_a", (id_b, id_a))):
                hops, why = self._search(src, dst, depth, self.CALL_RELS, directed=True)
                path = self._materialize_path(src, hops) if hops else None
                if path:
                    note = ("call chain, caller first" if direction == "a_to_b" else
                            "call chain runs from B to A (B calls A, transitively); listed caller first")
                    return {**out, "found": True, "mode": "calls", "direction": direction,
                            "path": path, "note": note}
                reasons.append(why)
        if mode in ("auto", "related"):
            hops, why = self._search(id_a, id_b, depth, None, directed=False,
                                     skip_kinds=self.CONNECTOR_KINDS)
            path = self._materialize_path(id_a, hops) if hops else None
            if path:
                return {**out, "found": True, "mode": "related", "direction": None, "path": path,
                        "note": "related through other relations -- this is NOT a call chain"}
            reasons.append(why)

        why = "budget" if "budget" in reasons else "depth" if "depth" in reasons else "exhausted"
        note = {
            "budget": f"search budget exhausted ({self.MAX_PATH_VISITED} entities visited)",
            "depth": f"no path within max depth {depth}",
            "exhausted": "no path: the graph records no connection between them",
        }[why]
        bridge = " and use read_source to bridge a missing hop" if self.has_any_source() else ""
        return {
            **out,
            "note": note + ". The extracted call graph is incomplete (virtual dispatch and "
                    "untyped member calls are missing): walk neighbors() from the hints "
                    f"below{bridge}.",
            "callees_of_a": self._call_hints(id_a, "out"),
            "callers_of_b": self._call_hints(id_b, "in"),
        }

    def _edges_chunked(self, ids, rels, direction) -> list[dict]:
        ids = sorted(ids)
        edges: list[dict] = []
        for i in range(0, len(ids), self._IN_CHUNK):
            edges.extend(self._edges_touching(ids[i:i + self._IN_CHUNK], rels, direction, None))
        return edges

    def _connector_ids(self, ids, kinds) -> set[str]:
        if not ids or not kinds:
            return set()
        ids, found = sorted(ids), set()
        for i in range(0, len(ids), self._IN_CHUNK):
            rows = self._query_rows(
                f"SELECT id FROM {db.latest(db.qualified('kg_nodes', self.prefix))}"
                " WHERE id IN %(ids)s AND kind IN %(kinds)s",
                parameters={"ids": ids[i:i + self._IN_CHUNK], "kinds": list(kinds)},
            )
            found.update(r[0] for r in rows)
        return found

    def _call_hints(self, entity_id, direction) -> list[dict]:
        edges = self._edges_touching([entity_id], list(self.CALL_RELS), direction, None)
        other = "dst" if direction == "out" else "src"
        ids = sorted({e[other] for e in edges})[: self.PATH_HINTS]
        return [{k: n[k] for k in ("id", "name", "kind", "file_path")}
                for n in self._nodes_by_ids(ids)]

    def _search(self, src, dst, depth, rels, directed, skip_kinds=()):
        """Bidirectional BFS. Returns (hops, "") or (None, why) with why one of
        depth | budget | exhausted. `hops` is [(next_node_id, edge), ...] from src."""
        rels = list(rels) if rels else None
        fwd = {src: None}   # node -> (previous node, edge) walking away from src
        bwd = {dst: None}   # node -> (next node, edge) walking towards dst
        frontier_f, frontier_b = {src}, {dst}
        for _ in range(depth):
            if not frontier_f or not frontier_b:
                return None, "exhausted"
            forward = len(frontier_f) <= len(frontier_b)
            frontier, seen, other = (frontier_f, fwd, bwd) if forward else (frontier_b, bwd, fwd)
            direction = "both" if not directed else ("out" if forward else "in")
            fresh: set[str] = set()
            for e in self._edges_chunked(frontier, rels, direction):
                for cur, nxt in ((e["src"], e["dst"]), (e["dst"], e["src"])):
                    if directed and (cur, nxt) != ((e["src"], e["dst"]) if forward else (e["dst"], e["src"])):
                        continue
                    if cur in frontier and nxt not in seen:
                        seen[nxt] = (cur, e)
                        fresh.add(nxt)
            # A connector may BE an endpoint, but is never a bridge: it is not
            # expanded, and the two sides meeting AT one (both reached `String`)
            # is not a path either.
            bridges = fresh - (self._connector_ids(fresh, skip_kinds) - {src, dst})
            met = sorted(bridges & other.keys())
            if met:
                return self._join(met[0], fwd, bwd), ""
            if len(fwd) + len(bwd) > self.MAX_PATH_VISITED:
                return None, "budget"
            fresh = bridges - {src, dst}
            if forward:
                frontier_f = fresh
            else:
                frontier_b = fresh
        return None, "depth"

    @staticmethod
    def _join(meet, fwd, bwd):
        left, node = [], meet
        while fwd[node] is not None:
            prev, edge = fwd[node]
            left.append((node, edge))
            node = prev
        left.reverse()
        right, node = [], meet
        while bwd[node] is not None:
            nxt, edge = bwd[node]
            right.append((nxt, edge))
            node = nxt
        return left + right

    def _materialize_path(self, start_id, hops):
        node_ids = [start_id] + [n for n, _ in hops]
        node_map = {n["id"]: n for n in self._nodes_by_ids(node_ids)}
        if any(nid not in node_map for nid in node_ids):
            # A dangling edge (an endpoint's node row is missing, e.g. a
            # partial ingest) or an out-of-scope node: a path through a node we
            # can't present isn't presentable either.
            return None
        path: list[dict] = [node_map[start_id]]
        for nid, edge in hops:
            path.append(edge)
            path.append(node_map[nid])
        return path

    def list_communities(self, repo=None, limit=None, min_nodes=1):
        """Cluster overview, largest first, BOUNDED (#76): at most `limit`
        communities (default DEFAULT_COMMUNITIES, capped at MAX_COMMUNITIES)
        with at least `min_nodes` nodes. `total`/`truncated` tell the caller
        what was cut off. A community id is an opaque integer from graphify's
        clustering, unique only within one repo@ref, so each row is labelled
        with its dominant directories and files. Without `repo`, a small
        per-repo summary (`by_repo`) says where to drill in next."""
        limit = self.DEFAULT_COMMUNITIES if limit is None else int(limit)
        limit = min(max(limit, 1), self.MAX_COMMUNITIES)
        clauses, params = [], {"min_nodes": max(int(min_nodes), 1), "limit": limit}
        if repo:
            clauses.append("repo = %(repo)s")
            params["repo"] = repo
        active, _ = self._scoped_corpus_state()
        if active is not None:
            clauses.append("repo IN %(active_repos)s")
            params["active_repos"] = active or ["__none__"]
        clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        nodes = db.latest(db.qualified("kg_nodes", self.prefix))
        grouped = (
            f"SELECT repo, community, count() AS node_count FROM {nodes}{clause}"
            " GROUP BY repo, community HAVING node_count >= %(min_nodes)s"
        )
        # repo/community tie-breakers keep the page deterministic.
        rows = self._query_rows(
            f"{grouped} ORDER BY node_count DESC, repo, community LIMIT %(limit)s",
            parameters=params,
        )
        communities = [dict(zip(["repo", "community", "node_count"], r)) for r in rows]
        total = self._query_rows(f"SELECT count() FROM ({grouped})", parameters=params)[0][0]
        self._label_communities(communities)
        out = {
            "communities": communities,
            "total": total,
            "returned": len(communities),
            "truncated": total > len(communities),
        }
        if not repo:
            by_repo = self._query_rows(
                f"SELECT repo, count() AS communities, sum(node_count) AS nodes"
                f" FROM ({grouped}) GROUP BY repo ORDER BY nodes DESC, repo",
                parameters=params,
            )
            out["by_repo"] = [dict(zip(["repo", "communities", "nodes"], r)) for r in by_repo]
        return out

    def _label_communities(self, communities: list[dict]) -> None:
        """Add `top_dirs` / `top_files` to each row, in place. One query over
        just the returned (<= MAX_COMMUNITIES) communities -- aggregating
        labels for every community before LIMIT took ~10s on a real corpus,
        this takes ~0.2s. top_k is approximate, which is fine for a label."""
        for c in communities:
            c["top_dirs"], c["top_files"] = [], []
        if not communities:
            return
        k = self.COMMUNITY_LABEL_SIZE
        rows = self._query_rows(
            f"SELECT repo, community,"
            f" top_k_if({k})(replace_regex(file_path, '/[^/]*$', ''), position(file_path, '/') > 0),"
            f" top_k_if({k})(replace_regex(file_path, '^.*/', ''), file_path != '')"
            f" FROM {db.latest(db.qualified('kg_nodes', self.prefix))}"
            f" WHERE (repo, community) IN %(pairs)s GROUP BY repo, community",
            parameters={"pairs": [(c["repo"], c["community"]) for c in communities]},
        )
        labels = {(r[0], r[1]): (list(r[2]), list(r[3])) for r in rows}
        for c in communities:
            c["top_dirs"], c["top_files"] = labels.get((c["repo"], c["community"]), ([], []))

    @staticmethod
    def _resolve_repo_key(repo, corpus_paths, static_paths) -> str | None:
        """Resolve a repo argument to a known key, accepting either the full
        entry key (name@ref) or the bare repo name. An exact live key wins,
        then the live entries with that name, and only then the static
        repos.toml paths: those are keyed by bare name and may still point at
        an older ref than the registry (#107). A bare name with several live
        refs (helm-charts@v13 vs @v12) returns None and the caller raises,
        prompting the agent to retry with an explicit key."""
        if repo in corpus_paths:
            return repo
        for paths in (corpus_paths, static_paths):
            matches = [k for k in paths if k.split("@", 1)[0] == repo]
            if matches:
                return matches[0] if len(matches) == 1 else None
        return repo if repo in static_paths else None

    def source_status(self) -> dict[str, bool]:
        """{entry key: are its source files on this server}, for the entries the
        caller may see."""
        scope = ROLE_SCOPE.get()
        keys, paths = self._corpus_state()
        if keys is None:
            paths = self.repo_paths
        return {k: has_files(p) and not self._is_shared(k, p) and self._is_own(k, keys is not None)
                for k, p in paths.items() if scope is None or k in scope}

    def _is_own(self, key: str, live: bool) -> bool:
        """Are the files there those of the entry? (sources.is_own)"""
        cfg = (self._entries if live else self._static).get(key)
        if cfg is None:
            return True             # a folder the caller has named

        def commit():
            from tpk.ingest import graph_commits
            return graph_commits(_LockedClientProxy(self), self.prefix).get(entry_key(cfg))
        return is_own(cfg, commit)

    def _is_shared(self, key: str, folder: Path) -> bool:
        """`key` can be a static repos.toml name, which only the folder tells
        apart from the live entries."""
        return key in self._shared or (key not in self._corpus_paths and folder in self._shared.values())

    def has_any_source(self) -> bool:
        return any(self.source_status().values())

    def _paths_named(self, key, file_path) -> list[str]:
        """Paths the graph knows in this repo with the same file name."""
        base = file_path.rstrip("/").rsplit("/", 1)[-1]
        rows = self._file_rows(
            key, "DISTINCT file_path", "(file_path = %(base)s OR ends_with(file_path, %(suffix)s))",
            {"base": base, "suffix": f"/{base}"}, f"file_path LIMIT {self.MAX_SAME_NAME_PATHS}")
        return [r[0] for r in rows]

    def _file_rows(self, key, columns, where, params, tail) -> list[tuple]:
        clauses, params = [where], {**params, "key": key}
        # A static repos.toml path is keyed by bare name, nodes by name@ref.
        clauses.append("repo = %(key)s" if "@" in key else "splitByChar('@', repo)[1] = %(key)s")
        active, _ = self._scoped_corpus_state()
        if active is not None:
            clauses.append("repo IN %(active_repos)s")
            params["active_repos"] = active or ["__none__"]
        return self._query_rows(
            f"SELECT {columns} FROM {db.latest(db.qualified('kg_nodes', self.prefix))}"
            f" WHERE {' AND '.join(clauses)} ORDER BY {tail}", parameters=params)

    def _known_about(self, key, file_path, line_start, line_end) -> str:
        """What the graph records about a file whose text is missing: its
        entities, those nearest to the requested lines first. Appended to the
        SourceUnavailable message, so the one failed read still moves the
        caller forward."""
        def outline(path):
            # Distance to the requested range: the function that CONTAINS the
            # range starts just before it, so nearest-first keeps it on top.
            return self._file_rows(
                key, "id, kind, name, line_start, summary", "file_path = %(path)s",
                {"path": path, "a": int(line_start), "b": int(line_end)},
                "multi_if(line_start < %(a)s, %(a)s - to_int64(line_start),"
                " line_start > %(b)s, to_int64(line_start) - %(b)s, 0), line_start, name"
                f" LIMIT {self.MAX_OUTLINE}")
        try:
            path, rows = file_path, outline(file_path)
            if not rows:
                paths = self._paths_named(key, file_path)
                if not paths:
                    return f"\n\nThe graph has no file named {file_path!r} in {key} either."
                if len(paths) > 1:
                    return "\n\nFiles with that name in the graph: " + ", ".join(paths)
                path, rows = paths[0], outline(paths[0])
        except Exception:
            return ""  # the main message must get through regardless
        lines = [
            f"- {kind} {name}" + (f" (line {line})" if line else "") + f" [id: {nid}]"
            + (f": {summary[:200]}" if summary else "")
            for nid, kind, name, line, summary in rows
        ]
        more = f" (nearest {self.MAX_OUTLINE})" if len(rows) == self.MAX_OUTLINE else ""
        return f"\n\nWhat the graph records in {path}{more}:\n" + "\n".join(lines)

    def read_source(self, repo, file_path, line_start, line_end):
        """Read lines [line_start, line_end] (1-indexed, inclusive) from a repo
        checkout. The returned window is capped at MAX_SOURCE_LINES lines: a
        wider request is silently truncated to line_start + MAX_SOURCE_LINES - 1,
        it does not raise. Raises SourceUnavailable when the repo has no
        checkout on this server at all.
        """
        _, corpus_paths = self._scoped_corpus_state()
        scope = ROLE_SCOPE.get()
        # `corpus_paths` is already scope-filtered by `_scoped_corpus_state`,
        # but static `repo_paths` (from repos.toml, not the corpus store)
        # bypasses that filter entirely -- restrict it here too so a scoped
        # user can't read a repo outside their role via its bare name.
        static_paths = (
            self.repo_paths if scope is None
            else {k: p for k, p in self.repo_paths.items() if k in scope}
        )
        key = self._resolve_repo_key(repo, corpus_paths, static_paths)
        if key is None:
            # Include the live corpus entry keys (name@ref), not just the
            # static `repo_paths` bare names, so the LLM sees the actual
            # valid keys to retry with.
            live_names = {k.split("@", 1)[0] for k in corpus_paths}
            known = sorted(set(corpus_paths) | {k for k in static_paths if k not in live_names})
            raise ValueError(f"unknown repo {repo!r}; known: {known}")
        root = corpus_paths.get(key) or static_paths[key]
        if self._is_shared(key, root):
            raise SourceUnavailable(key, self._known_about(key, file_path, line_start, line_end), shared=True)
        if not self._is_own(key, key in corpus_paths):
            raise SourceUnavailable(key, self._known_about(key, file_path, line_start, line_end),
                                    foreign=has_files(root))
        target = (Path(root) / file_path).resolve()
        if not target.is_relative_to(Path(root).resolve()):
            raise ValueError(f"path {file_path!r} escapes repo checkout")
        if is_of_another(Path(root), target, [resolved_repo_path(e) for e in self._entries.values() if is_managed(e)]):
            raise ValueError(f"path {file_path!r} is in the folder of another entry")
        if not target.is_file():
            if not has_files(root):
                raise SourceUnavailable(key, self._known_about(key, file_path, line_start, line_end))
            try:
                similar = self._paths_named(key, file_path)
            except Exception:
                similar = []
            raise ValueError(f"file not found in {repo}: {file_path}"
                             + (f". Files with that name: {', '.join(similar)}" if similar else ""))
        lines = target.read_text(errors="replace").splitlines(keepends=True)
        start = max(line_start, 1)
        end = min(line_end, start + self.MAX_SOURCE_LINES - 1)
        return "".join(lines[start - 1 : end])
