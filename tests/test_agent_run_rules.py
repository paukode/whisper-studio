"""Rules an agent run keeps beyond its own type's tool list.

- An agent started from a plan-mode turn, by a read-only agent, or while the
  app is in plan mode runs read-only, and the flag lasts only as long as the
  call or run that set it.
- A read-only agent runs an MCP tool only when it is marked read-only.
- Refused calls end a run: REFUSAL_STREAK_LIMIT in a row make the next round
  the last, with no tools, instead of spending the whole budget.
- The memory tools are always offered in chat turns only.
- The rules are fixed for a run; the catalog they apply to is read each round.

The end-to-end cases run the REAL run_agent, router and catalog with only the
model scripted (tests/golden_harness.py), as tests/test_agent_tool_access.py.
"""

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

import server.tool_executor as te
from server.agents import extensions
from server.agents import journal as journal_mod
from server.agents.config import (
    AGENT_TYPES,
    _is_write_tool,
    filter_tools_for_agent,
    get_agent_config,
)
from server.agents.custom_config import build_agent_config
from server.agents.runtime import run_agent
from server.agents.tool_access import (
    REFUSAL_STREAK_LIMIT,
    AgentToolAccess,
    ToolScope,
    read_only_scope,
    started_read_only,
)
from server.chat.engine.policy import round_cap
from server.chat.tool_partition import core_names, partition_pool
from server.tasks import registry, shell
from server.tool_surface import name_of
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from server.approval.bootstrap import register_defaults

    register_defaults()
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _script(monkeypatch, *calls) -> FakeBedrockClient:
    """One round per (tool name, input) call, then a closing text round."""
    rounds = [
        [msg_start(), *tool_use_block(f"t{i}", name, args), *msg_end("tool_use")]
        for i, (name, args) in enumerate(calls)
    ]
    rounds.append([msg_start(), *text_block("done"), *msg_end()])
    fake = FakeBedrockClient(rounds)
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake)
    return fake


def _run(**kw):
    kw.setdefault("session_id", f"s-{uuid.uuid4().hex[:8]}")
    return asyncio.run(run_agent("look around", model_id_override="test-model", **kw))


def _result(fake, call: int) -> str:
    return fake.requests[call + 1]["messages"][-1]["content"][0]["content"]


def _access(agent_type: str) -> AgentToolAccess:
    return AgentToolAccess(
        AGENT_TYPES[agent_type],
        agent_id="probe",
        depth=0,
        session_id=f"s-{uuid.uuid4().hex[:8]}",
    )


# ── plan mode reaches agents ────────────────────────────────────────────────


def test_an_agent_started_in_plan_mode_cannot_write(monkeypatch, workspace):
    create = ("Write", {"path": "made.txt", "content": "x"})
    fake = _script(monkeypatch, create)
    token = read_only_scope.set(True)
    try:
        _run(agent_type="general", workspace_path=str(workspace))
    finally:
        read_only_scope.reset(token)
    refusal = _result(fake, 0)
    assert refusal.startswith("[Refused]") and "'Write'" in refusal
    assert list(workspace.iterdir()) == []

    # The same agent out of plan mode writes.
    _script(monkeypatch, create)
    _run(agent_type="general", workspace_path=str(workspace))
    assert (workspace / "made.txt").read_text() == "x"


def test_the_executor_hands_plan_mode_to_the_call_and_takes_it_back(monkeypatch):
    seen: list[bool] = []

    async def route(name, tool_input, **kwargs):
        seen.append(started_read_only())
        return "ok", []

    monkeypatch.setattr(te, "route_tool", route)
    executor = ThreadPoolExecutor(max_workers=1)

    async def batch(plan_mode: bool):
        await te.execute_tool_batch(
            [{"id": "a", "name": "Read", "input": {"path": "a.txt"}}],
            # Schema for the plan-scope observer's stub read tool.
            tool_schemas={
                "Read": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                }
            },
            is_concurrent_safe=lambda n: False,
            loop=asyncio.get_running_loop(),
            executor=executor,
            transcript="",
            attachments=None,
            session_id="s1",
            session_denials={},
            model_id="claude",
            plan_mode=plan_mode,
        )
        return started_read_only()

    try:
        assert asyncio.run(batch(True)) is False, "the flag never outlives the call"
        assert asyncio.run(batch(False)) is False
    finally:
        executor.shutdown(wait=False)
    assert seen == [True, False]


def test_what_a_read_only_agent_runs_is_read_only_too(monkeypatch, workspace):
    """A read-only agent keeps SendMessage.agent, which resumes a finished agent;
    that resume, like anything else it starts, may only read."""
    (workspace / "notes.txt").write_text("the notes")
    seen: dict[str, bool] = {}

    async def route(name, tool_input, **kwargs):
        seen[kwargs.get("session_id", "")] = started_read_only()
        return "ok", []

    monkeypatch.setattr(te, "route_tool", route)
    for agent_type in ("explore", "general"):
        _script(monkeypatch, ("Read", {"path": "notes.txt"}))
        _run(agent_type=agent_type, workspace_path=str(workspace), session_id=agent_type)
    assert seen == {"explore": True, "general": False}
    assert started_read_only() is False, "the run's scope ends with it"


def test_while_the_app_is_in_plan_mode_agents_start_read_only(monkeypatch, workspace):
    """A workflow approved from its card or /subagent starts an agent outside
    any tool call; the app's plan mode still holds it to reads, while the
    app's own memory agents keep their tools."""
    monkeypatch.setattr("server.workspace.state.is_plan_mode", lambda: True)
    fake = _script(monkeypatch, ("Write", {"path": "made.txt", "content": "x"}))
    _run(agent_type="general", workspace_path=str(workspace))
    refusal = _result(fake, 0)
    assert refusal.startswith("[Refused]") and "'Write'" in refusal
    assert list(workspace.iterdir()) == []


# ── MCP tools for read-only agents ──────────────────────────────────────────


def _mcp_tool(name: str, read_only: bool | None = None):
    """A tool as the MCP SDK lists it, so the hint is read by its real field."""
    from mcp import types

    annotations = None if read_only is None else types.ToolAnnotations(read_only_hint=read_only)
    return types.Tool(name=name, input_schema={"type": "object"}, annotations=annotations)


def _fake_mcp(monkeypatch, tools: list, config: dict) -> None:
    from server.mcp import mcp_manager

    monkeypatch.setattr(
        mcp_manager,
        "_tools",
        {
            f"mcp__srv__{t.name}": {"server_name": "srv", "original_name": t.name, "mcp_tool": t}
            for t in tools
        },
    )
    monkeypatch.setattr(mcp_manager, "load_config", lambda: config)


@pytest.mark.parametrize(
    ("hint", "config", "is_write"),
    [
        (None, {}, True),  # unmarked: kept from read-only agents
        (True, {}, False),  # the server marks it read-only
        (False, {}, True),
        (None, {"srv": {"read_only_tools": ["lookup"]}}, False),
        (None, {"srv": {"read_only": True}}, False),
        (True, {"srv": {"read_only": False}}, True),  # the user stops trusting hints
        (True, {"srv": {"read_only": False, "read_only_tools": ["lookup"]}}, False),
    ],
)
def test_an_mcp_tool_is_a_read_only_when_it_is_marked_one(monkeypatch, hint, config, is_write):
    _fake_mcp(monkeypatch, [_mcp_tool("lookup", hint)], config)
    assert _is_write_tool("mcp__srv__lookup") is is_write


def test_an_mcp_name_no_server_knows_is_kept_from_read_only_agents(monkeypatch):
    _fake_mcp(monkeypatch, [], {})
    assert _is_write_tool("mcp__gone__lookup") is True


def test_a_read_only_custom_whitelist_stays_as_written(monkeypatch):
    """An MCP tool unmarked at load time (its server may not be connected
    yet) must not turn the whitelist into the whole read-only catalog."""
    _fake_mcp(monkeypatch, [_mcp_tool("search")], {})
    cfg = build_agent_config(
        "jira_reader", read_only=True, tools=["mcp__srv__search"], system_prompt="read jira"
    )
    assert cfg.allowed_tools == frozenset({"mcp__srv__search"})
    pool = [{"name": "mcp__srv__search"}, {"name": "Read"}]
    assert filter_tools_for_agent(pool, cfg) == [], "unmarked: refused, nothing else added"
    _fake_mcp(monkeypatch, [_mcp_tool("search", True)], {})
    assert [t["name"] for t in filter_tools_for_agent(pool, cfg)] == ["mcp__srv__search"]


def test_a_read_only_agent_is_offered_only_the_marked_mcp_tools(monkeypatch):
    _fake_mcp(monkeypatch, [_mcp_tool("lookup", True), _mcp_tool("create_issue")], {})
    pool = [{"name": "mcp__srv__lookup"}, {"name": "mcp__srv__create_issue"}]
    kept = {t["name"] for t in filter_tools_for_agent(pool, AGENT_TYPES["explore"])}
    assert kept == {"mcp__srv__lookup"}
    assert {t["name"] for t in filter_tools_for_agent(pool, AGENT_TYPES["general"])} == {
        t["name"] for t in pool
    }


# ── refused calls end the run ───────────────────────────────────────────────


def test_refused_calls_in_a_row_set_the_budget_to_finish():
    budget: dict = {}
    scope = ToolScope(permitted=frozenset(), budget=budget)
    for _ in range(REFUSAL_STREAK_LIMIT - 1):
        scope.refused()
    scope.ran()  # a call that runs starts the count again
    for _ in range(REFUSAL_STREAK_LIMIT - 1):
        scope.refused()
    assert not budget.get("finish")
    scope.refused()
    assert budget.get("finish") is True


def test_an_agent_that_keeps_calling_what_it_may_not_run_answers_early(monkeypatch, workspace):
    writes = [("Write", {"path": f"f{i}.txt", "content": "x"}) for i in range(8)]
    fake = _script(monkeypatch, *writes)
    result = _run(agent_type="explore", workspace_path=str(workspace))

    # The refused rounds, then one last round with no tools to answer in.
    assert len(fake.requests) == REFUSAL_STREAK_LIMIT + 1
    assert "tools" not in fake.requests[-1]
    assert list(workspace.iterdir()) == []
    # Reported as a stop, so a worktree agent's partial work is kept, not applied.
    assert result.status == "killed"
    assert result.stopped_early is True
    assert result.stop_reason == "refused_calls"


def test_the_card_shows_finishing_up_once_the_run_is_told_to_finish():
    from server.agents.runtime_support import budget_readout

    def state(ext):
        return budget_readout(
            get_agent_config("explore"),
            ext,
            next_turn=2,
            elapsed=1.0,
            usage={"cost_usd": 0.0},
            cost_capped=False,
        )["budget_state"]

    assert state({"rounds": 0}) == "working"
    assert state({"rounds": 0, "finish": True}) == "finishing"


def test_the_finish_round_never_passes_the_cap_and_a_grant_lifts_it():
    assert round_cap({}, 10, 3) == 10
    ext = {"rounds": 0, "finish": True}
    assert round_cap(ext, 10, 3) == 4
    assert round_cap(ext, 10, 4) == 4, "pinned where it was first seen"
    # Told to finish during the last normal round: that round was the last.
    assert round_cap({"finish": True}, 5, 5) == 5, "never beyond the normal cap"

    # The final round already started (finish_at pinned): a grant can no
    # longer lift it, so the run still ends and is reported as stopped.
    extensions.register("probe-finish", ext)
    try:
        extensions.extend("probe-finish", rounds=5)
        assert ext.get("finish") is True
        # Told to finish, not yet in its final round: the grant lets it go on.
        late = {"rounds": 0, "finish": True}
        extensions.register("probe-finish", late)
        extensions.extend("probe-finish", rounds=5)
    finally:
        extensions.unregister("probe-finish")
    assert "finish" not in late
    assert round_cap(late, 10, 4) == 15


def test_the_loop_guards_refusals_count_too(monkeypatch, workspace):
    """The field case: a memory tidy spent 25 rounds on calls the loop guard
    kept refusing. An agent repeating one permitted call stops early too."""
    (workspace / "notes.txt").write_text("the notes")
    reads = [("Read", {"path": "notes.txt"})] * 10
    fake = _script(monkeypatch, *reads)
    _run(agent_type="explore", workspace_path=str(workspace))
    refused = [i for i in range(len(fake.requests) - 1) if "same" in _result(fake, i).lower()]
    assert refused, "the loop guard refused the repeats"
    assert len(fake.requests) < len(reads) + 1
    assert "tools" not in fake.requests[-1]


def test_a_scheduled_run_starts_with_the_read_only_scope_off(monkeypatch):
    """The scheduler's timer can carry the context of a plan-mode Cron.create,
    or of a background agent that asks in its chat; a scheduled run must not
    inherit either scope."""
    import asyncio as _asyncio

    import server.cron_scheduler as sched
    from server.approval.agent_asks import asks_in_chat_scope

    seen = {}

    async def go():
        ran = _asyncio.Event()

        async def scheduled_run(job_id):
            # What the run itself sees, in the task the scheduler started.
            seen[job_id] = (started_read_only(), asks_in_chat_scope.get())
            ran.set()

        monkeypatch.setattr(sched, "_server_loop", _asyncio.get_running_loop())
        monkeypatch.setattr(sched, "_execute_cron_prompt", scheduled_run)
        token = read_only_scope.set(True)
        asks_token = asks_in_chat_scope.set(True)
        try:
            sched._spawn_cron_run("job-x")
        finally:
            asks_in_chat_scope.reset(asks_token)
            read_only_scope.reset(token)
        await _asyncio.wait_for(ran.wait(), timeout=5)

    _asyncio.run(go())
    assert seen == {"job-x": (False, False)}


def test_a_stopped_runs_report_reaches_its_structured_result(monkeypatch):
    from server.agents import runtime_support
    from server.agents.providers.base import ProviderTurn

    sent = {}

    class Adapter:
        async def invoke(self, *, messages, **kw):
            sent["messages"] = messages
            return ProviderTurn(text="", tool_calls=[], usage=None, structured_output={"ok": 1})

    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: Adapter())
    usage = dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "cost_usd"),
        0,
    )
    result, _ = asyncio.run(
        runtime_support.distill_run_output(
            model_key="k",
            model_id="m",
            system="s",
            messages=[{"role": "user", "content": "task"}],
            final_text="REPORT: three findings",
            stopped_early=True,
            schema={"type": "object"},
            config=AGENT_TYPES["general"],
            usage=usage,
            session_id="s1",
            source="workflow",
        )
    )
    assert result == {"ok": 1}
    texts = [
        b.get("text", "")
        for m in sent["messages"]
        if m["role"] == "assistant"
        for b in m["content"]
    ]
    assert "REPORT: three findings" in texts


def test_the_journal_keeps_a_refused_call_stop(tmp_path):
    journal = journal_mod.AgentJournal.open(
        "probe-journal", session_id="s1", task="t", agent_type="explore", model="m"
    )
    journal.finish(stop_reason="refused_calls", report="r", turns_used=4)
    assert journal_mod.load("probe-journal", "s1")["meta"]["stop_reason"] == "refused_calls"


# ── a tool that is not offered can still be loaded ───────────────────────────


def test_an_agent_can_still_load_a_tool_it_is_not_offered(monkeypatch):
    # The agent's rules apply to the handler catalog; it is offered the
    # surface of what is left (server/tool_surface.py).
    catalog = [{"name": "Read"}, {"name": "ToolSearch"}, {"name": "Cron.create"}]
    monkeypatch.setattr("server.chat.tool_pool.assemble_definitions", lambda **kw: catalog)
    access = _access("general")
    deferred = name_of("Cron.create")
    assert deferred not in {t["name"] for t in access.offered()}
    assert "Cron.create" in access.scope.permitted
    assert deferred in access.deferred_index()


# ── the catalog is read each round ──────────────────────────────────────────


def test_an_mcp_server_that_connects_mid_run_is_available_next_round(monkeypatch):
    catalog = [{"name": "Read"}, {"name": "ToolSearch"}]
    monkeypatch.setattr("server.chat.tool_pool.assemble_definitions", lambda **kw: list(catalog))
    _fake_mcp(monkeypatch, [_mcp_tool("lookup")], {})
    general, explore = _access("general"), _access("explore")
    assert "mcp__srv__lookup" not in general.scope.permitted

    catalog.append({"name": "mcp__srv__lookup"})
    general.offered()
    explore.offered()
    assert "mcp__srv__lookup" in general.scope.permitted
    assert "mcp__srv__lookup" not in explore.scope.permitted, "the same rules apply to it"
