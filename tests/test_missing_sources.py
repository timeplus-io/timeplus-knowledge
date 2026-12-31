"""#106: a deployment that only imported the corpus has the graph but no source
files. read_source must say so once, clearly, instead of inviting the caller to
guess paths; the agent and MCP clients must not be offered it; and no tool call
may hang."""

import asyncio
import threading
import time

import pytest
from mcp import Client

from conftest import requires_timeplus
from tpk import tools as tools_mod
from tpk.agent import build_agent, system_prompt
from tpk.agent_tools import build_agent_tools
from tpk.config import AgentConfig, RepoConfig
from tpk.mcp_server import build_server
from tpk.model import Node
from tpk.tools import KnowledgeGraph, SourceUnavailable, ToolTimeout, run_with_deadline

DOCS = RepoConfig(name="docs", github="o/docs", ref="main", visibility="public", description="Docs")
CODE = RepoConfig(name="code", github="o/code", ref="v1", description="Code")


class _Rows:
    def __init__(self, rows):
        self.result_rows = rows


class StubClient:
    """No registry, no nodes: enough for the paths that never need the DB."""

    def query(self, sql, parameters=None, settings=None):
        return _Rows([])


def _kg(**paths) -> KnowledgeGraph:
    return KnowledgeGraph(StubClient(), repo_paths={k.replace("_", "@"): v for k, v in paths.items()})


# -- read_source -------------------------------------------------------------

def test_read_source_without_a_checkout_says_so_and_what_to_do(tmp_path):
    kg = _kg(docs_main=tmp_path / "absent")
    with pytest.raises(SourceUnavailable) as e:
        kg.read_source("docs@main", "cluster.md", 1, 200)
    msg = str(e.value)
    assert msg.startswith("SOURCE_UNAVAILABLE")
    assert "docs@main" in msg and "Do not call read_source" in msg and "search_entities" in msg
    assert str(tmp_path) not in msg  # no server paths


def test_an_empty_directory_is_not_a_checkout(tmp_path):
    """Docker creates an empty directory for a missing bind-mount source."""
    with pytest.raises(SourceUnavailable):
        _kg(docs_main=tmp_path).read_source("docs@main", "cluster.md", 1, 2)


def test_missing_file_in_a_present_checkout_stays_a_plain_error(tmp_path):
    (tmp_path / "a.md").write_text("x\n")
    with pytest.raises(ValueError, match="file not found in docs@main") as e:
        _kg(docs_main=tmp_path).read_source("docs@main", "nope.md", 1, 2)
    assert not isinstance(e.value, SourceUnavailable)


def test_source_status_reports_each_repo_within_the_role_scope(tmp_path):
    (tmp_path / "a.md").write_text("x\n")
    kg = _kg(docs_main=tmp_path, code_v1=tmp_path / "absent")
    assert kg.source_status() == {"docs@main": True, "code@v1": False}
    assert kg.has_any_source()
    token = tools_mod.ROLE_SCOPE.set(frozenset({"code@v1"}))
    try:
        assert kg.source_status() == {"code@v1": False}
        assert not kg.has_any_source()
    finally:
        tools_mod.ROLE_SCOPE.reset(token)


def test_path_between_hint_does_not_send_the_caller_to_missing_sources(tmp_path):
    assert "read_source" not in _kg(d=tmp_path / "absent").path_between("a", "b")["note"]
    (tmp_path / "a.md").write_text("x\n")
    assert "read_source" in _kg(d=tmp_path).path_between("a", "b")["note"]


@requires_timeplus
def test_unavailable_source_answers_with_what_the_graph_knows(tp, tmp_path):
    from datetime import datetime, timezone

    from tpk.ingest import upsert_graph

    client, prefix = tp
    def node(i, path, name, line, kind="function"):
        return Node(id=i, repo="code@v1", kind=kind, name=name, qualified_name=f"{path}::{name}",
                    file_path=path, line_start=line, line_end=line, summary="", community="1",
                    visibility="internal")
    upsert_graph(client, prefix, [
        node("n1", "src/a.py", "Alpha::run", 10), node("n2", "src/a.py", "Alpha::stop", 90),
        node("n3", "src/b.py", "beta", 5)], [], datetime.now(timezone.utc))
    kg = KnowledgeGraph(client, stream_prefix=prefix, repo_paths={"code@v1": tmp_path / "absent"})
    deadline = time.monotonic() + 10
    while len(kg.search_entities("src")) < 3 and time.monotonic() < deadline:
        time.sleep(0.1)

    def ask(path, a, b):
        with pytest.raises(SourceUnavailable) as e:
            kg.read_source("code@v1", path, a, b)
        return str(e.value)

    out = ask("src/a.py", 80, 100)
    assert "Alpha::run" in out and "Alpha::stop" in out and "beta" not in out
    assert out.index("Alpha::stop") < out.index("Alpha::run")  # requested lines first
    assert "n2" in out  # the id, so the caller can go on with neighbors()
    # A guessed path still lands on the right file by its name.
    assert "src/a.py" in ask("a.py", 1, 10)
    # Out of the caller's scope: nothing about the repo leaks.
    token = tools_mod.ROLE_SCOPE.set(frozenset({"other"}))
    try:
        with pytest.raises(ValueError, match="unknown repo") as e:
            kg.read_source("code@v1", "src/a.py", 1, 10)
        assert "Alpha" not in str(e.value)
    finally:
        tools_mod.ROLE_SCOPE.reset(token)


# -- the chat agent ----------------------------------------------------------

def test_agent_tool_returns_the_message_not_a_tool_error(tmp_path):
    t = {t.name: t for t in build_agent_tools(_kg(docs_main=tmp_path / "absent"))}["read_source"]
    out = t.invoke({"repo": "docs@main", "file_path": "x.md", "line_start": 1, "line_end": 2})
    assert out.startswith("SOURCE_UNAVAILABLE") and "TOOL_ERROR" not in out


def test_prompt_without_sources_never_asks_for_read_source():
    p = system_prompt([DOCS, CODE], sources={"docs@main": False, "code@v1": False})
    assert "read_source" not in p
    assert "NO SOURCE FILES" in p and "TRACE RECIPE" in p and "[graph]" in p


def test_prompt_with_some_sources_names_the_repos_without():
    p = system_prompt([DOCS, CODE], sources={"docs@main": False, "code@v1": True})
    assert "read_source" in p
    docs_line = next(ln for ln in p.splitlines() if ln.startswith("- docs@main"))
    code_line = next(ln for ln in p.splitlines() if ln.startswith("- code@v1"))
    assert "no source files" in docs_line and "no source files" not in code_line


def test_prompt_with_all_sources_is_unchanged():
    assert system_prompt([DOCS]) == system_prompt([DOCS], sources={"docs@main": True})


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("has_source", [False, True])
def test_agent_offers_read_source_only_when_there_is_something_to_read(
        tmp_path, monkeypatch, provider, has_source):
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessage

    if has_source:
        (tmp_path / "a.md").write_text("x\n")
    used = []

    class Model(GenericFakeChatModel):
        offered: list = []

        def bind_tools(self, tools, **kw):
            return self.model_copy(update={"offered": [t.name for t in tools]})

        def _generate(self, messages, *a, **k):
            used.append((self.offered, messages[0].content))
            return super()._generate(messages, *a, **k)

    agent = build_agent(_kg(docs_main=tmp_path), AgentConfig(provider=provider, model="x"), [DOCS],
                        model=Model(messages=iter([AIMessage(content="ok")])),
                        corpus_provider=lambda: [DOCS])
    asyncio.run(agent.ainvoke({"messages": [("user", "hi")]}))
    offered, prompt = used[0]
    assert ("read_source" in offered) is has_source
    assert ("read_source" in prompt) is has_source
    assert "search_entities" in offered


# -- MCP ---------------------------------------------------------------------

def _listed(server):
    """What a connected client is offered (over an in-memory transport)."""
    async def ask():
        async with Client(server) as client:
            return (await client.list_tools()).tools
    return asyncio.run(ask())


def test_mcp_lists_read_source_only_when_there_is_something_to_read(tmp_path):
    def listed(kg):
        return {t.name: t for t in _listed(build_server(kg))}

    without = listed(_kg(docs_main=tmp_path / "absent"))
    assert "read_source" not in without
    assert "no source files" in without["search_entities"].description
    (tmp_path / "a.md").write_text("x\n")
    assert "read_source" in listed(_kg(docs_main=tmp_path))


def test_mcp_client_with_a_cached_tool_list_gets_an_answer_not_an_error(tmp_path):
    server = build_server(_kg(docs_main=tmp_path / "absent"))
    res = asyncio.run(server.call_tool("read_source", {
        "repo": "docs@main", "file_path": "cluster.md", "line_start": 1, "line_end": 200}))
    assert "SOURCE_UNAVAILABLE" in str(res)


def test_mcp_tools_are_marked_read_only(tmp_path):
    """Lets a client that trusts the hint skip a human approval per call."""
    (tmp_path / "a.md").write_text("x\n")
    listed = _listed(build_server(_kg(docs_main=tmp_path)))
    assert len(listed) == 6 and all(t.annotations.read_only_hint for t in listed)


# -- time limit --------------------------------------------------------------

class HangingClient:
    def __init__(self):
        self.release = threading.Event()
        self.calls = 0

    def query(self, sql, parameters=None, settings=None):
        self.calls += 1
        self.settings = settings
        self.release.wait(20)
        return _Rows([])


@pytest.fixture()
def hanging(monkeypatch):
    monkeypatch.setenv("TPK_TOOL_TIMEOUT", "0.5")
    c = HangingClient()
    yield KnowledgeGraph(c), c
    c.release.set()


def test_agent_tool_call_ends_at_the_time_limit(hanging):
    kg, client = hanging
    tools = {t.name: t for t in build_agent_tools(kg)}
    started = time.monotonic()
    out = tools["get_entity"].invoke({"entity_id": "x"})
    assert time.monotonic() - started < 3
    assert "TOOL_ERROR" in out and "0.5" in out
    assert client.calls == 1
    assert client.settings["max_execution_time"] >= 1  # the engine stops working on it too


def test_mcp_tool_call_ends_at_the_time_limit(hanging):
    kg, _ = hanging
    started = time.monotonic()
    with pytest.raises(Exception, match="time limit"):
        asyncio.run(build_server(kg).call_tool("get_entity", {"entity_id": "x"}))
    assert time.monotonic() - started < 3


def test_abandoned_work_stops_at_its_next_query(hanging):
    kg, client = hanging
    with pytest.raises(ToolTimeout):
        run_with_deadline(lambda: [kg.get_entity("x") for _ in range(50)])
    client.release.set()
    time.sleep(0.3)
    assert client.calls == 1


def test_deadline_keeps_role_scope_and_exceptions():
    token = tools_mod.ROLE_SCOPE.set(frozenset({"a"}))
    try:
        assert run_with_deadline(tools_mod.ROLE_SCOPE.get) == frozenset({"a"})
    finally:
        tools_mod.ROLE_SCOPE.reset(token)
    with pytest.raises(KeyError):
        run_with_deadline(lambda: {}["x"])


def test_zero_disables_the_limit(monkeypatch):
    monkeypatch.setenv("TPK_TOOL_TIMEOUT", "0")
    assert run_with_deadline(threading.get_ident) == threading.get_ident()


# -- /chat -------------------------------------------------------------------

def test_failed_read_source_is_not_a_citation():
    from fastapi.testclient import TestClient
    from langchain_core.messages import ToolMessage

    from test_server import FakeAgent, _parse_sse, _tok, _tool_end
    import test_server

    args = {"repo": "docs@main", "file_path": "x.md", "line_start": 1, "line_end": 2}
    agent = FakeAgent([
        _tool_end("read_source", args, output=ToolMessage(content="SOURCE_UNAVAILABLE: ...", tool_call_id="1")),
        _tool_end("read_source", args, output="TOOL_ERROR (ValueError): file not found"),
        _tok("the answer")])
    with TestClient(test_server.create_app(agent=agent, auth=test_server._StubAuth())) as c:
        events = _parse_sse(c.post("/chat", json={"message": "q"}).text)
    assert not [e for e in events if e["type"] == "source"]
    assert events[-1]["type"] == "done" and events[-1]["sources"] == []


# -- Explorer API ------------------------------------------------------------

def _graph_client(kg):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from test_server import _StubAuth
    from tpk.graph_api import create_graph_router

    app = FastAPI()
    app.include_router(create_graph_router(kg, _StubAuth()))
    return TestClient(app)


def test_source_endpoint_says_why_in_a_sentence_for_people(tmp_path):
    resp = _graph_client(_kg(docs_main=tmp_path / "absent")).get("/api/graph/source", params={
        "repo": "docs@main", "file_path": "x.md", "line_start": 1, "line_end": 2})
    assert resp.status_code == 404
    assert resp.json()["detail"] == (
        "The source files of docs@main are not on this server; only its knowledge graph is.")


def test_graph_endpoint_ends_at_the_time_limit(hanging):
    kg, _ = hanging
    resp = _graph_client(kg).get("/api/graph/entity", params={"id": "x"})
    assert resp.status_code == 504 and "in time" in resp.json()["detail"]
