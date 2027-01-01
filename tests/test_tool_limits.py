"""Review of #107: what the time limit of a tool call covers, who pays for
waiting, and what happens while the database does not answer at all."""

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from conftest import requires_timeplus
from tpk import tools as tools_mod
from tpk.agent import build_agent
from tpk.agent_tools import build_agent_tools
from tpk.config import AgentConfig, RepoConfig
from tpk.tools import KnowledgeGraph, ToolTimeout, run_with_deadline

DOCS_V2 = ["docs", "v2", "o/docs", "", True, "public", "semantic", "", None]


class _Rows:
    def __init__(self, rows):
        self.result_rows = rows


class FakeDb:
    """`registry` rows answer the corpus lookup, every other query is empty.
    `delay` seconds per query; `hang` blocks until released, then fails the
    way the driver does when its read timeout strikes."""

    def __init__(self, registry=(), delay=0.0):
        self.registry, self.delay = list(registry), delay
        self.hang, self.release = False, threading.Event()
        self.calls = []

    def query(self, sql, parameters=None, settings=None):
        self.calls.append((sql, parameters))
        if self.hang:
            self.release.wait(20)
            raise OSError("read timed out")
        time.sleep(self.delay)
        return _Rows(self.registry if "kg_repos" in sql else [])


def _tool_threads():
    return [t for t in threading.enumerate() if t.name == "tpk-tool"]


@pytest.fixture()
def limit(monkeypatch):
    monkeypatch.setenv("TPK_TOOL_TIMEOUT", "0.5")
    return 0.5


@pytest.fixture()
def stuck_health(monkeypatch):
    """The database stops answering the health check too, until told otherwise."""
    from tpk import limits

    answers = threading.Event()
    health = limits.DatabaseHealth(probe=answers.is_set, interval=0.05)
    monkeypatch.setattr(limits, "HEALTH", health)
    yield health, answers
    answers.set()


def _eventually(fn, timeout=3.0):
    end = time.monotonic() + timeout
    while not fn():
        assert time.monotonic() < end, "condition not reached"
        time.sleep(0.01)


# -- 1: a bare repo name ------------------------------------------------------

def test_a_bare_name_means_the_live_entry_not_a_stale_static_path(tmp_path, monkeypatch):
    monkeypatch.setenv("TPK_CHECKOUT_DIR", str(tmp_path))
    (tmp_path / "docs" / "v2").mkdir(parents=True)
    (tmp_path / "docs" / "v2" / "guide.md").write_text("the text\n")
    (tmp_path / "docs" / "v2@source.json").write_text('{"github": "o/docs", "commit": "%s"}' % ("a" * 40))
    kg = KnowledgeGraph(FakeDb([DOCS_V2]), repo_paths={"docs": tmp_path / "docs" / "v1"})
    assert kg.read_source("docs@v2", "guide.md", 1, 5) == "the text\n"
    assert kg.read_source("docs", "guide.md", 1, 5) == "the text\n"


def test_a_bare_name_with_two_live_refs_asks_for_the_full_key(tmp_path):
    v1 = [*DOCS_V2[:1], "v1", *DOCS_V2[2:]]
    kg = KnowledgeGraph(FakeDb([DOCS_V2, v1]), repo_paths={"docs": tmp_path})
    with pytest.raises(ValueError) as e:
        kg.read_source("docs", "guide.md", 1, 5)
    assert str(e.value).endswith("known: ['docs@v1', 'docs@v2']")


# -- 2: waiting is not running -------------------------------------------------

def test_healthy_calls_do_not_fail_because_others_are_busy(limit):
    """12 calls of 0.1s on one connection: the last waits longer than the limit."""
    kg = KnowledgeGraph(FakeDb(delay=0.1), corpus_ttl=60)
    kg.get_entity("warm the corpus cache")
    with ThreadPoolExecutor(12) as pool:
        out = [f.result() for f in [pool.submit(
            run_with_deadline, lambda: kg.get_entity("x")) for _ in range(12)]]
    assert out == [None] * 12


def test_waiting_ends_too_and_says_that_it_was_waiting(limit, monkeypatch):
    monkeypatch.setenv("TPK_TOOL_WAIT", "0.3")
    kg = KnowledgeGraph(FakeDb())
    tool = {t.name: t for t in build_agent_tools(kg)}["get_entity"]
    with kg._lock:  # another call holds the connection
        started = time.monotonic()
        out = tool.invoke({"entity_id": "x"})
    assert 0.25 < time.monotonic() - started < 0.48  # the wait limit, not the call limit
    assert "busy" in out and "again" in out and "narrow" not in out


def test_a_call_given_up_while_queued_never_starts(limit, monkeypatch):
    monkeypatch.setenv("TPK_TOOL_WAIT", "0.2")
    class FreedTooLate:
        def acquire(self, timeout):
            time.sleep(0.4)  # the caller is told "busy" meanwhile
            return True

        def release(self):
            released.set()

    db, released = FakeDb(), threading.Event()
    kg = KnowledgeGraph(db)
    kg._lock = FreedTooLate()
    with pytest.raises(ToolTimeout, match="busy"):
        run_with_deadline(lambda: kg.get_entity("x"))
    assert released.wait(2), "the connection must be handed on"
    assert db.calls == []


def test_a_slow_call_says_that_it_was_slow(limit):
    db = FakeDb(delay=1)
    out = {t.name: t for t in build_agent_tools(KnowledgeGraph(db))}["get_entity"].invoke({"entity_id": "x"})
    assert "narrow" in out and "busy" not in out


# -- 3: the MCP tool list follows the caller's role ----------------------------

@requires_timeplus
def test_http_mcp_lists_read_source_by_the_callers_role(tp, tmp_path):
    from fastapi.testclient import TestClient

    from test_graph_api import _NoAgent, _seed_corpus_entry
    from test_mcp_http import _eventually as eventually
    from test_mcp_http import _rpc
    from tpk import auth
    from tpk.server import create_app

    client, prefix = tp
    (tmp_path / "a.py").write_text("x\n")
    _seed_corpus_entry(client, prefix, "pub", "v1", enabled=True, path=tmp_path / "absent")
    _seed_corpus_entry(client, prefix, "secret", "v1", enabled=True, path=tmp_path)
    tokens = {}
    for name, keys in {"pubuser": ["pub@v1"], "secretuser": ["secret@v1"], "root": None}.items():
        if keys:
            auth.upsert_role(client, auth.Role(name, keys, capabilities=[
                auth.CAP_EXPLORE, auth.CAP_SOURCE_VIEW]), prefix=prefix)
        auth.upsert_user(client, auth.User(
            name, auth.hash_password("password-1"), name if keys else auth.ROLE_ADMIN), prefix=prefix)
        tokens[name], _ = auth.create_api_token(client, name, "t", prefix=prefix)
        eventually(lambda t=tokens[name]: auth.resolve_api_token(client, t, prefix=prefix))
        eventually(lambda n=name: auth.get_user(client, n, prefix=prefix))
    kg = KnowledgeGraph(client, stream_prefix=prefix, corpus_ttl=0)
    with TestClient(create_app(agent=_NoAgent(), stream_prefix=prefix, kg=kg)) as c:
        def listed(who):
            return {t["name"]: t["description"]
                    for t in _rpc(c, tokens[who], "tools/list").json()["result"]["tools"]}
        assert "read_source" in listed("secretuser") and "read_source" in listed("root")
        tools = listed("pubuser")
        assert "read_source" not in tools
        assert "no source files" in tools["search_entities"]


# -- 4: the Explorer's own checks are limited too -------------------------------

def test_explorer_ends_when_the_auth_store_hangs(limit):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from tpk.auth import AuthLayer
    from tpk.graph_api import create_graph_router

    db = FakeDb()
    db.hang = True

    class Auth(AuthLayer):
        def _client(self):
            return db

    app = FastAPI()
    app.include_router(create_graph_router(KnowledgeGraph(FakeDb()), Auth()))
    started = time.monotonic()
    resp = TestClient(app).get("/api/graph/entity", params={"id": "x"},
                               headers={"Authorization": "Bearer session"})
    assert time.monotonic() - started < 2
    assert resp.status_code == 503
    db.release.set()


def test_capability_lookup_that_hangs_is_an_outage_not_a_missing_right(limit):
    from fastapi import HTTPException

    from tpk.auth import AuthLayer, User

    db = FakeDb()
    db.hang = True
    layer = AuthLayer()
    layer._client = lambda: db
    with pytest.raises(HTTPException) as e:
        layer.effective_caps(User("bob", "", "member"))
    assert e.value.status_code == 503
    db.release.set()


# -- 5: a database that does not answer ------------------------------------------

def test_no_new_threads_or_queries_while_the_database_is_stuck(limit, stuck_health):
    health, answers = stuck_health
    db = FakeDb()
    db.hang = True
    kg = KnowledgeGraph(db)
    tool = {t.name: t for t in build_agent_tools(kg)}["get_entity"]
    assert "TOOL_ERROR" in tool.invoke({"entity_id": "x"})  # pays the limit once
    _eventually(lambda: health.stuck)
    threads, calls = len(_tool_threads()), len(db.calls)
    started = time.monotonic()
    outs = [tool.invoke({"entity_id": "x"}) for _ in range(24)]
    assert time.monotonic() - started < 0.4
    assert all("not answering" in o for o in outs)
    assert len(_tool_threads()) <= threads and len(db.calls) == calls
    # ...and it recovers by itself.
    db.hang = False
    db.release.set()
    answers.set()
    _eventually(lambda: not health.stuck)
    assert tool.invoke({"entity_id": "x"}) is None


def test_queued_calls_leave_as_soon_as_the_database_is_known_to_be_stuck(limit, stuck_health):
    db = FakeDb()
    db.hang = True
    kg = KnowledgeGraph(db)
    started = time.monotonic()
    with ThreadPoolExecutor(6) as pool:
        errors = [f.exception() for f in [pool.submit(
            run_with_deadline, lambda: kg.get_entity("x")) for _ in range(6)]]
    assert time.monotonic() - started < 2  # not the (much longer) wait limit
    assert all(isinstance(e, ToolTimeout) for e in errors)
    assert sum("not answering" in str(e) for e in errors) == 5
    assert len(db.calls) == 1
    db.release.set()


def test_a_slow_query_on_a_healthy_database_does_not_stop_the_others(limit):
    from tpk import limits

    with pytest.raises(ToolTimeout):
        run_with_deadline(lambda: time.sleep(1))
    time.sleep(0.1)
    assert not limits.HEALTH.stuck
    assert run_with_deadline(lambda: 1) == 1


def test_a_chat_step_waits_for_one_limit_at_most(limit):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    entry = RepoConfig(name="docs", github="o/docs", ref="v2")
    asked = []

    class Model(GenericFakeChatModel):
        def bind_tools(self, tools, **kw):
            return self

        def _generate(self, messages, *a, **k):
            asked.append((time.monotonic(), messages[0].content))
            return super()._generate(messages, *a, **k)

    db = FakeDb()
    db.hang = True

    def corpus():
        db.query("SELECT kg_repos")

    agent = build_agent(KnowledgeGraph(db), AgentConfig(provider="openai", model="x"), [entry],
                        model=Model(messages=iter([AIMessage(content="ok")])), corpus_provider=corpus)
    started = time.monotonic()
    asyncio.run(agent.ainvoke({"messages": [("user", "hi")]}))
    assert asked[0][0] - started < 2 * limit
    assert "docs@v2" in asked[0][1]  # the last known corpus still reaches the model
    db.release.set()


# -- 6: protections that had no test ----------------------------------------------

def test_a_timeout_is_never_remembered_as_no_filtering(limit):
    """One entry is disabled. If a timed-out registry lookup were cached as
    "there is no registry", its nodes would show up for the next seconds."""
    off = [*DOCS_V2[:4], False, *DOCS_V2[5:]]
    on = ["code", "v1", "o/code", "", True, "internal", "code-only", "", None]
    db = FakeDb([off, on])
    db.hang = True
    kg = KnowledgeGraph(db, corpus_ttl=60)
    with pytest.raises(ToolTimeout):
        run_with_deadline(lambda: kg.get_entity("x"))
    db.release.set()
    time.sleep(0.1)  # the abandoned call runs out
    db.hang = False
    run_with_deadline(lambda: kg.get_entity("x"))
    sql, params = db.calls[-1]
    assert "kg_nodes" in sql and params.get("active_repos") == ["code@v1"]


@requires_timeplus
def test_unavailable_source_reveals_nothing_about_a_disabled_entry(tp, tmp_path):
    """`docs` resolves through its static path although the entry is disabled:
    the message must not list what the graph still holds about it."""
    from test_graph_api import _eventually as eventually
    from test_graph_api import _seed_corpus_entry
    from tpk.ingest import upsert_graph
    from tpk.model import Node

    client, prefix = tp
    upsert_graph(client, prefix, [
        Node(id="h1", repo="docs@v1", kind="document", name="HiddenPlan", qualified_name="plan.md::HiddenPlan",
             file_path="secret/plan.md", line_start=0, line_end=0, summary="", community="1",
             visibility="internal")], [], datetime.now(timezone.utc))
    _seed_corpus_entry(client, prefix, "docs", "v1", enabled=False)
    _seed_corpus_entry(client, prefix, "code", "v1", enabled=True)
    count = f"SELECT count() FROM table({tools_mod.db.qualified('kg_nodes', prefix)})"
    eventually(lambda: client.query(count).result_rows[0][0], lambda v: v == 1)
    kg = KnowledgeGraph(client, stream_prefix=prefix, corpus_ttl=0,
                        repo_paths={"docs": Path(tmp_path / "absent")})
    for path in ("secret/plan.md", "plan.md"):
        with pytest.raises(ValueError) as e:
            kg.read_source("docs", path, 1, 5)
        assert "HiddenPlan" not in str(e.value) and "secret/plan.md" not in str(e.value).replace(repr(path), "")
