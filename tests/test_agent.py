import asyncio
from pathlib import Path

from tpk.agent import RECURSION_LIMIT, build_agent, system_prompt
from tpk.config import AgentConfig, RepoConfig

REPOS = {
    "proton": RepoConfig(
        name="proton", path=Path("/r/proton"), visibility="internal",
        description="Core streaming SQL engine",
    ),
    "docs": RepoConfig(
        name="docs", path=Path("/r/docs"), visibility="public",
        extraction="semantic", description="Public product documentation",
    ),
}


class FakeKG:
    def search_entities(self, query, kinds=None, repos=None, limit=20):
        return []

    def get_entity(self, entity_id):
        return None

    def neighbors(self, entity_id, rels=None, direction="both", depth=1, confidence=None):
        return {"nodes": [], "edges": [], "depth_used": depth}

    def path_between(self, id_a, id_b, max_depth=8, mode="auto"):
        return {"found": False, "mode": None, "direction": None, "path": [], "note": ""}

    def list_communities(self, repo=None, limit=None, min_nodes=1):
        return {"communities": [], "total": 0, "returned": 0, "truncated": False}

    def read_source(self, repo, file_path, line_start, line_end):
        return ""


def test_system_prompt_contains_corpus_and_citation_rules():
    p = system_prompt(REPOS)
    assert "proton" in p and "Core streaming SQL engine" in p
    assert "docs" in p and "Public product documentation" in p
    assert "repo/file_path:line" in p
    assert "could not find this in the knowledge graph" in p
    # Graph traversal is encouraged for exploration generally, not gated to
    # explicit "what calls X" questions.
    assert "LEAN ON THE GRAPH" in p
    assert "neighbors" in p and "path_between" in p


def test_system_prompt_has_a_trace_recipe_for_broken_call_chains():
    """#17: the extracted C++ call graph breaks at every virtual / member call.
    Telling the model to "use the graph" did nothing (1 graph-tool call in 13
    audited turns); it needs the procedure for getting past a break."""
    p = system_prompt(REPOS)
    assert "TRACE RECIPE" in p
    # walk call edges one hop at a time ...
    assert 'rels=["calls"]' in p and 'direction="out"' in p and 'direction="in"' in p
    # ... bridge a break by reading the body, then find the implementations by method name
    assert "read_source" in p and '"::' in p and 'kinds=["function"]' in p
    # ... and be honest about which hops came from where
    assert "[graph]" in p and "[code]" in p
    # a trace may spend more than the default budget
    assert "18 tool calls" in p


def test_system_prompt_forbids_dumping_complete_source():
    p = system_prompt(REPOS)
    # The model may explain and quote minimally, but must not reproduce whole files.
    assert "never reproduce complete" in p
    assert "decline" in p


def test_recursion_limit_constant():
    assert RECURSION_LIMIT == 40


def test_build_agent_answers_via_fake_model(monkeypatch):
    from langchain_core.messages import AIMessage
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    fake = GenericFakeChatModel(messages=iter([AIMessage(content="grounded answer")]))
    # GenericFakeChatModel.bind_tools raises NotImplementedError on the
    # installed langchain-core (and it's a pydantic model, so instance
    # attributes can't be set directly); the test verifies wiring, not
    # tool-calling, so patch the class method to return the model as-is.
    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *a, **k: self)
    agent = build_agent(
        FakeKG(), AgentConfig(provider="openai", model="x"), REPOS, model=fake
    )
    result = asyncio.run(agent.ainvoke({"messages": [("user", "what is proton?")]}))
    assert result["messages"][-1].content == "grounded answer"


def test_system_prompt_labels_versioned_entries():
    from tpk.config import RepoConfig

    entries = [RepoConfig(name="proton-enterprise", github="o/pe", ref="v3.3.1",
                          visibility="internal", description="Enterprise engine")]
    p = system_prompt(entries)
    assert "proton-enterprise@v3.3.1" in p
    assert "Enterprise engine" in p


def test_build_agent_with_corpus_provider_renders_live_prompt(monkeypatch):
    from langchain_core.messages import AIMessage
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from tpk.config import RepoConfig

    fake = GenericFakeChatModel(messages=iter([AIMessage(content="ok")]))
    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *a, **k: self)
    seen = []

    def provider():
        seen.append(1)
        return [RepoConfig(name="live", github="o/l", ref="v9", visibility="public",
                           description="live entry")]

    agent = build_agent(
        FakeKG(), AgentConfig(provider="openai", model="x"), {},
        model=fake, corpus_provider=provider,
    )
    result = asyncio.run(agent.ainvoke({"messages": [("user", "hi")]}))
    assert result["messages"][-1].content == "ok"
    assert seen  # provider consulted during invocation


def test_build_agent_falls_back_to_seed_corpus_when_provider_raises(monkeypatch):
    """A transient corpus_provider failure (e.g. DB hiccup) must not kill the
    chat turn -- the agent should still answer, using the static `repos`
    passed to build_agent as the last-known-good corpus."""
    from langchain_core.messages import AIMessage
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    seen_messages = []

    class RecordingFakeChatModel(GenericFakeChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            seen_messages.append(messages)
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    fake = RecordingFakeChatModel(messages=iter([AIMessage(content="fallback ok")]))
    monkeypatch.setattr(GenericFakeChatModel, "bind_tools", lambda self, *a, **k: self)

    def broken_provider():
        raise RuntimeError("db unavailable")

    agent = build_agent(
        FakeKG(), AgentConfig(provider="openai", model="x"), REPOS,
        model=fake, corpus_provider=broken_provider,
    )
    result = asyncio.run(agent.ainvoke({"messages": [("user", "hi")]}))

    assert result["messages"][-1].content == "fallback ok"
    system_text = seen_messages[0][0].content
    assert "proton" in system_text and "Core streaming SQL engine" in system_text


def test_live_prompt_lists_only_entries_inside_the_active_scope():
    """The corpus list in the prompt follows ROLE_SCOPE, so a scoped turn
    (a role, or the anonymous public scope, #94) never claims coverage of
    entries the tools cannot reach."""
    from tpk.agent import live_prompt
    from tpk.config import RepoConfig
    from tpk.tools import ROLE_SCOPE

    docs = RepoConfig(name="docs", github="o/docs", ref="main", visibility="public", description="Public docs")
    proton = RepoConfig(name="proton", github="o/proton", ref="v1", visibility="internal", description="Engine")
    prompt_fn = live_prompt([docs, proton], corpus_provider=lambda: [docs, proton])

    unscoped = prompt_fn({"messages": []})[0]["content"]
    assert "docs@main" in unscoped and "proton@v1" in unscoped
    token = ROLE_SCOPE.set(frozenset({"docs@main"}))
    try:
        scoped = prompt_fn({"messages": []})[0]["content"]
    finally:
        ROLE_SCOPE.reset(token)
    assert "docs@main" in scoped and "proton@v1" not in scoped
    token = ROLE_SCOPE.set(frozenset())
    try:
        empty = prompt_fn({"messages": []})[0]["content"]
    finally:
        ROLE_SCOPE.reset(token)
    assert "proton@v1" not in empty and "docs@main" not in empty
