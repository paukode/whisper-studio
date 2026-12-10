"""An agent runs only what it is entitled to, and is offered what it needs.

Two layers (server/agents/tool_access.py): the tools array decides what the
model is shown, and the tool executor refuses every name outside the run's
entitlement, whatever the model emits. Field cases: a session summary run
offered four tools ran ToolSearch, Memory.list and Memory.write by name and
saved a long-term memory file, and the memory agents were never offered the
memory tools their whitelist names while chat deferred them.

These run the REAL run_agent, router and tool catalog; only the model is
scripted, and the end-to-end cases write into a real temporary workspace.
"""

import asyncio
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

import server.tool_executor as te
from server.agents import journal as journal_mod
from server.agents.config import AGENT_TYPES, AgentConfig, _is_write_tool
from server.agents.runtime import run_agent
from server.agents.tool_access import AgentToolAccess, ToolScope
from server.agents.tools import get_agent_runtime_tools
from server.chat.tool_partition import core_names
from server.chat.tool_pool import assemble_definitions, assemble_full_catalog
from server.tasks import registry, shell
from server.tool_router import route_tool
from server.tool_surface import name_of, surface_names
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

INDEX_HEADING = "## Additional tools (not loaded)"
WHITELISTED = sorted(name for name, cfg in AGENT_TYPES.items() if cfg.allowed_tools is not None)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from server.approval.bootstrap import register_defaults

    register_defaults()  # the unattended gate executes only registered actions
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


def _offered(fake, round_num: int = 0) -> set[str]:
    """The tools the request lists (a found tool is declared deferred)."""
    return {
        t["name"] for t in fake.requests[round_num].get("tools", []) if not t.get("defer_loading")
    }


def _found(fake, round_num: int) -> list[str]:
    """The found tools the request declares as deferred."""
    return [t["name"] for t in fake.requests[round_num].get("tools", []) if t.get("defer_loading")]


def _result(fake, call: int) -> str:
    """The tool_result the model read back for its call-th call."""
    return fake.requests[call + 1]["messages"][-1]["content"][0]["content"]


def _system(fake) -> str:
    system = fake.requests[0].get("system") or ""
    return system if isinstance(system, str) else "".join(b.get("text", "") for b in system)


def _index_entries(fake) -> list[str]:
    """Tool names the deferred index in the agent's system prompt lists."""
    if INDEX_HEADING not in _system(fake):
        return []
    names: list[str] = []
    for line in _system(fake).split(INDEX_HEADING, 1)[1].splitlines():
        if line.startswith("- "):
            names.append(line[2:].split(":", 1)[0])
        elif names:
            break
    return names


def _journal_statuses(agent_id: str) -> list[str]:
    path = os.path.join(journal_mod.load(agent_id)["dir"], "events.jsonl")
    events = [json.loads(line) for line in open(path)]
    return [e["status"] for e in events if e["phase"] == "tool_result"]


def _access(agent_type: str, **kw) -> AgentToolAccess:
    return AgentToolAccess(
        AGENT_TYPES[agent_type],
        agent_id="probe",
        depth=kw.get("depth", 0),
        session_id=f"s-{uuid.uuid4().hex[:8]}",
    )


def _deferred_names() -> list[str]:
    """Surface tools an agent's round does not list."""
    catalog = {t["name"] for t in assemble_full_catalog()}
    runtime = surface_names(t["name"] for t in get_agent_runtime_tools("probe", 0))
    return sorted(catalog - core_names() - runtime)


# ── what an agent is offered ────────────────────────────────────────────────


@pytest.mark.parametrize("agent_type", WHITELISTED)
def test_whitelisted_agent_is_offered_its_whole_list_and_nothing_to_search(agent_type):
    access = _access(agent_type, depth=1)
    offered = {t["name"] for t in access.offered()}
    # The agent sees the surface of the handlers its list names, all of it.
    assert offered == surface_names(access.scope.permitted)
    assert access.scope.permitted <= AGENT_TYPES[agent_type].allowed_tools
    assert access.deferred_index() == ""


def test_a_whitelisted_tool_chat_defers_is_still_offered(monkeypatch):
    """The case that broke: a whitelist that names a tool chat defers (the
    memory tools were) and leaves out ToolSearch had no way to reach it."""
    handler = "Config.get"
    assert name_of(handler) in _deferred_names()
    fake = _script(monkeypatch)
    _run(config=AgentConfig(agent_type="probe", allowed_tools=frozenset({handler, "Grep"})))
    assert _offered(fake) == {name_of(handler), name_of("Grep")}
    assert name_of("ToolSearch") not in _offered(fake)
    assert INDEX_HEADING not in _system(fake)


def test_spawnable_agent_keeps_its_runtime_tools_offered_every_round():
    offered = [t["name"] for t in _access("general").offered()]
    assert surface_names(t["name"] for t in get_agent_runtime_tools("probe", 0)) <= set(offered)
    assert len(offered) == len(set(offered)), "tool names must be unique"


def test_read_only_index_and_entitlement_hold_no_write_tool():
    access = _access("explore")
    index = access.deferred_index()
    listed = [line[2:].split(":", 1)[0] for line in index.splitlines() if line.startswith("- ")]
    assert listed, "a read-only agent still has deferred read tools to load"
    assert not any(_is_write_tool(n) for n in access.scope.permitted)
    # What it is shown and what it can load is the surface of what it may run.
    may_run = surface_names(access.scope.permitted)
    assert set(listed) <= may_run
    assert {t["name"] for t in access.offered()} <= may_run


def test_read_only_agent_can_neither_delegate_nor_act_outside_the_workspace():
    """Each of these runs another agent with the full write set, starts or
    changes a scheduled job, saves something into the parent chat, or writes
    into another session, so none may be open to a read-only agent."""
    escapes = {
        "Agent",
        "Team.create",
        "Skill.run",
        "Cron.run",
        "Cron.update",
        "Artifact.create",
        "Artifact.edit",
        "Plan",
        "SendMessage.session",
    }
    for agent_type in ("explore", "plan"):
        assert escapes.isdisjoint(_access(agent_type).scope.permitted), agent_type
    catalog = {t["name"] for t in assemble_definitions()}
    assert escapes & catalog <= _access("general").scope.permitted, (
        "only read-only agents lose them"
    )


# ── what an agent may run, end to end ───────────────────────────────────────


def test_read_only_agent_cannot_write_or_run_by_naming_the_tool(monkeypatch, workspace):
    calls = [
        ("Write", {"path": "made.txt", "content": "x"}),
        ("Bash", {"command": "echo ran > ran.txt"}),
    ]
    fake = _script(monkeypatch, *calls)
    result = _run(agent_type="explore", workspace_path=str(workspace))

    assert not _offered(fake) & {name for name, _ in calls}, "named, never offered"
    for i, (name, _) in enumerate(calls):
        assert _result(fake, i).startswith("[Refused]") and name in _result(fake, i)
    assert list(workspace.iterdir()) == []
    assert result.status == "completed"
    # The agent row reads these: a refusal shows as a failed call.
    assert _journal_statuses(result.agent_id) == ["error", "error"]


def test_the_same_call_from_a_writing_agent_does_write(monkeypatch, workspace):
    """The control that keeps the test above honest: in this harness the
    call writes the file when the agent may make it."""
    fake = _script(monkeypatch, ("Write", {"path": "made.txt", "content": "x"}))
    _run(agent_type="general", workspace_path=str(workspace))

    assert not _result(fake, 0).startswith("[Refused]")
    assert (workspace / "made.txt").read_text() == "x"


@pytest.fixture
def triage_type(tmp_path, monkeypatch):
    """A whitelisted agent type as a user writes one: an agent file in the
    user's agents folder whose ``tools:`` names the tools it may use."""
    agents = tmp_path / "user-agents"
    agents.mkdir()
    (agents / "triage.md").write_text(
        "---\n"
        "description: Sorts the open agent work\n"
        "tools: Job.list, SendMessage.agent\n"
        "---\n"
        "List the agents of this session and report which are stuck.\n"
    )
    monkeypatch.setattr("server.agents.custom_config._user_agents_dir", lambda: str(agents))
    return "triage"


def test_whitelisted_agent_runs_its_list_and_nothing_else(monkeypatch, triage_type):
    """The field run replayed: a whitelisted agent's first call was
    ToolSearch, which it had only read about in an index of tools it may not
    use."""
    fake = _script(
        monkeypatch,
        ("ToolSearch", {"query": "write list read"}),
        ("Write", {"path": "notes.md", "content": "x"}),
        ("Job", {"action": "list"}),
    )
    _run(agent_type=triage_type)

    assert "Job" in _offered(fake)
    assert "ToolSearch" not in _offered(fake)
    assert INDEX_HEADING not in _system(fake)
    assert _result(fake, 0).startswith("[Refused]") and "ToolSearch" in _result(fake, 0)
    assert _result(fake, 1).startswith("[Refused]") and "Write" in _result(fake, 1)
    assert not _result(fake, 2).startswith("[Refused]")


def test_general_agent_runs_an_unloaded_tool_but_nothing_outside_its_catalog(monkeypatch):
    """As in chat and in Codex, the boundary is the entitlement, not the
    loading step: a catalog tool its round deferred still runs by name. A
    tool outside the agent's catalog does not (Workflow.run exists only in the
    catalog of a chat turn with Ultracode on, so an agent cannot start a
    workflow)."""
    assert "Config" in _deferred_names()
    fake = _script(
        monkeypatch,
        ("Config", {"action": "get"}),
        ("Workflow", {"action": "run", "script": "x"}),
    )
    _run(agent_type="general")

    assert "Config" not in _offered(fake)
    assert not _result(fake, 0).startswith("[Refused]")
    assert _result(fake, 1).startswith("[Refused]") and "Workflow" in _result(fake, 1)


def test_tool_batch_refuses_names_outside_the_scope_and_only_when_scoped(monkeypatch):
    calls: list[str] = []

    async def route(name, tool_input, **kwargs):
        calls.append(name)
        return "ok", []

    monkeypatch.setattr(te, "route_tool", route)
    executor = ThreadPoolExecutor(max_workers=2)
    uses = [
        {"id": "a", "name": "Read", "input": {"path": "a.txt"}},
        {"id": "b", "name": "Write.replace", "input": {"path": "b.txt", "content": "x"}},
    ]

    async def batch(scope):
        return await te.execute_tool_batch(
            uses,
            # Explicit schemas for the scope-test router's read/write stubs.
            tool_schemas={
                "Read": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
                "Write.replace": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
            },
            is_concurrent_safe=lambda n: False,
            loop=asyncio.get_running_loop(),
            executor=executor,
            transcript="",
            attachments=None,
            session_id="s1",
            session_denials={},
            model_id="claude",
            plan_mode=False,
            tool_scope=scope,
        )

    try:
        scope = ToolScope(permitted=frozenset({"Read"}))
        scoped = asyncio.run(batch(scope))
        assert calls == ["Read"]
        assert scoped[1].output.startswith("[Refused]")
        calls.clear()
        asyncio.run(batch(None))
        assert calls == ["Read", "Write.replace"]
    finally:
        executor.shutdown(wait=False)


# ── ToolSearch inside an agent ─────────────────────────────────────────────


def test_read_only_agent_is_shown_and_finds_only_tools_it_may_run(monkeypatch, workspace):
    # Two tools that only write, and one that only reads.
    wanted = ["DeleteFile", "Python", "WebFetch"]
    fake = _script(monkeypatch, ("ToolSearch", {"query": "select:" + ",".join(wanted)}))
    session_id = f"s-{uuid.uuid4().hex[:8]}"
    _run(agent_type="plan", session_id=session_id, workspace_path=str(workspace))

    index = _index_entries(fake)
    assert "WebFetch" in index
    assert not {"DeleteFile", "Python"} & set(index)
    # The model reads references to what it found, and only to that.
    assert _result(fake, 0) == [{"type": "tool_reference", "tool_name": "WebFetch"}]
    # The listed tools stay as the run began; the found tool is declared deferred.
    assert "WebFetch" not in _offered(fake, 0) and _offered(fake, 1) == _offered(fake, 0)
    assert _found(fake, 0) == [] and _found(fake, 1) == ["WebFetch"]


# ── the dispatcher inside an agent ───────────────────────────────────────────


def _journal_tool_names(agent_id: str) -> list[str]:
    path = os.path.join(journal_mod.load(agent_id)["dir"], "events.jsonl")
    events = [json.loads(line) for line in open(path)]
    return [e["tool_name"] for e in events if e["phase"] == "tool_call"]


def test_an_agent_calls_a_tool_it_found_in_the_same_run_by_its_name(monkeypatch):
    assert "Config" in _deferred_names()
    fake = _script(
        monkeypatch,
        ("ToolSearch", {"query": "select:Config"}),
        ("Config", {"action": "get"}),
    )
    result = _run(agent_type="general")

    # A Claude model has no dispatcher: the found tool is declared deferred.
    assert "UseTool" not in _offered(fake) and "Config" not in _offered(fake)
    assert _offered(fake, 0) == _offered(fake, 1) == _offered(fake, 2)
    assert _found(fake, 1) == _found(fake, 2) == ["Config"]
    assert _result(fake, 0) == [{"type": "tool_reference", "tool_name": "Config"}]
    assert not _result(fake, 1).startswith("[Refused]")
    # The journal records the handler each call ran as.
    assert _journal_tool_names(result.agent_id) == ["ToolSearch", "Config.get"]
    assert _journal_statuses(result.agent_id) == ["ok", "ok"]


def test_read_only_agent_cannot_write_through_the_dispatcher(monkeypatch, workspace):
    calls = [
        ("Write", {"path": "made.txt", "content": "x"}),
        ("Bash", {"command": "echo ran > ran.txt"}),
    ]
    fake = _script(
        monkeypatch, *[("UseTool", {"name": name, "arguments": args}) for name, args in calls]
    )
    result = _run(agent_type="explore", workspace_path=str(workspace))

    for i in range(len(calls)):
        assert _result(fake, i).startswith("[Refused]")
    assert list(workspace.iterdir()) == []
    assert _journal_statuses(result.agent_id) == ["error", "error"]


def test_the_same_dispatched_call_from_a_writing_agent_does_write(monkeypatch, workspace):
    """The control for the test above."""
    fake = _script(
        monkeypatch,
        ("UseTool", {"name": "Write", "arguments": {"path": "made.txt", "content": "x"}}),
    )
    _run(agent_type="general", workspace_path=str(workspace))

    assert not _result(fake, 0).startswith("[Refused]")
    assert (workspace / "made.txt").read_text() == "x"


def test_whitelisted_agent_reaches_nothing_outside_its_list_through_the_dispatcher(
    monkeypatch, triage_type
):
    fake = _script(
        monkeypatch,
        (
            "UseTool",
            {
                "name": "Write",
                "arguments": {"path": "notes.md", "content": "x"},
            },
        ),
        ("UseTool", {"name": "Workflow", "arguments": {"action": "run", "script": "x"}}),
    )
    _run(agent_type=triage_type, depth=1)

    assert "UseTool" not in _offered(fake)
    assert _result(fake, 0).startswith("[Refused]")
    assert _result(fake, 1).startswith("[Refused]")


def test_tool_search_in_an_agent_never_finds_the_workflow_tools():
    """ToolSearch answers from the catalog of the turn's Ultracode switch.
    An agent's TurnContext leaves the switch off, and even a search that is
    handed the switch on stays inside the agent's scope: Workflow.run (a
    workflow launched from inside an agent) is out of an agent's reach."""

    async def search(scope, ultracode):
        output, _ = await route_tool(
            "ToolSearch",
            {"query": "select:Workflow,Cron"},
            loop=asyncio.get_running_loop(),
            executor=None,
            transcript="",
            attachments=None,
            session_id="",
            model_id="test-model",
            tool_use_id="t0",
            effort_label="max",
            ultracode=ultracode,
            tool_scope=scope,
        )
        return [m["name"] for m in json.loads(output)["matches"]]

    # A chat turn (no scope): the switch decides, the thinking level does not.
    assert asyncio.run(search(None, True)) == ["Workflow", "Cron"]
    assert asyncio.run(search(None, False)) == ["Cron"]
    scope = ToolScope(permitted=frozenset({"Cron.list"}))
    assert asyncio.run(search(scope, True)) == ["Cron"]
    assert asyncio.run(search(scope, False)) == ["Cron"]


def test_a_merged_tool_name_in_a_tool_list_allows_each_job_that_only_reads():
    """An agent type names a tool as a model calls it (``Cron``) or by the id
    of one job (``Job.output``). A read-only type still gets no job that
    writes."""
    from server.agents.config import AgentConfig, filter_tools_for_agent
    from server.chat.tool_pool import assemble_definitions

    catalog = assemble_definitions()
    listed = AgentConfig(agent_type="t", allowed_tools={"Cron", "Job.output"})
    names = {t["name"] for t in filter_tools_for_agent(catalog, listed)}
    assert {"Cron.create", "Cron.list", "Job.output"} <= names
    assert "Job.stop" not in names and "Read" not in names
    reader = AgentConfig(agent_type="t", allowed_tools={"Cron"}, read_only=True)
    names = {t["name"] for t in filter_tools_for_agent(catalog, reader)}
    assert "Cron.list" in names and "Cron.create" not in names
