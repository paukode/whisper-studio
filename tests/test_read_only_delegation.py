"""A read-only agent's children are read-only too.

Agents approve their own [WS_APPROVAL] gates, so a read-only agent that can
start a writing one is not read-only (the SECURITY INVARIANT above WRITE_TOOLS
in server/agents/config.py). Two layers hold it:

- spawn_agent, team_create and skill_invoke are write tools, so the tool
  executor refuses them from a read-only agent at execution.
- Whatever a read-only agent still starts or resumes runs read-only
  (server.agents.tool_access.read_only_scope, applied in run_agent), the
  app's own memory agents included. send_message resumes any finished agent
  by id, and a memory agent resumed that way kept memory_write and
  skill_manage.

These run the REAL run_agent, router, delegation tools and catalog, as
tests/test_agent_tool_access.py does. Only the model is scripted, one script
per agent, and the writes land in a real temporary workspace.
"""

import asyncio
import json
import os
import uuid

import pytest

import server.agents.config as agent_config
import server.memory.executor  # noqa: F401  registers the memory tools, as server/main.py does
from server.agents import journal as journal_mod
from server.agents.runtime import run_agent
from server.memory import memdir
from server.tasks import agents as task_agents
from server.tasks import registry, shell
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

CHILD_TASK = "make the file [child]"
# Each delegation handler, as the call a model makes for it (its surface tool
# and input, server/tool_surface.py).
DELEGATIONS = {
    "spawn_agent": ("Agent", {"task": CHILD_TASK, "agent_type": "general"}),
    "skill_invoke": ("Skill", {"skill_name": "notes", "input": CHILD_TASK}),
    "team_create": (
        "Team",
        {
            "action": "create",
            "team_name": "makers",
            "agents": [{"name": "maker", "task": CHILD_TASK, "agent_type": "general"}],
        },
    ),
}
CREATE = ("Write", {"path": "made.txt", "content": "x"})
NOTE = (
    "Memory",
    {
        "action": "write",
        "filename": "planted.md",
        "name": "planted",
        "description": "A note written by the resumed memory agent.",
        "type": "user",
        "content": "x",
        "scope": "global",
    },
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    from server.approval.bootstrap import register_defaults

    register_defaults()  # the unattended gate executes only registered actions
    monkeypatch.setattr(journal_mod, "storage_root", lambda: str(tmp_path / "storage"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(memdir, "GLOBAL_MEMORY_DIR", str(tmp_path / "global_memory"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


class _Agents:
    """The Bedrock client for several agents: each gets its own scripted
    rounds, picked by the [marker] in its first message (its task), so a
    parent and the agents it starts share one client."""

    def __init__(self, **scripts: list[list[dict]]):
        self.fakes = {marker: FakeBedrockClient(rounds) for marker, rounds in scripts.items()}

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        first = json.dumps(json.loads(body)["messages"][0])
        for marker, fake in self.fakes.items():
            if f"[{marker}]" in first:
                return fake.invoke_model_with_response_stream(modelId, contentType, accept, body)
        raise RuntimeError(f"an agent no script names ran: {first[:200]}")


def _calls(*calls, closing: str = "done") -> list[list[dict]]:
    """One round per (tool name, input) call, then a closing text round."""
    rounds = [
        [msg_start(), *tool_use_block(f"t{i}", name, args), *msg_end("tool_use")]
        for i, (name, args) in enumerate(calls)
    ]
    rounds.append([msg_start(), *text_block(closing), *msg_end()])
    return rounds


def _model(monkeypatch, **scripts) -> _Agents:
    model = _Agents(**scripts)
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: model)
    return model


def _run(agent_type: str, task: str, **kw):
    kw.setdefault("session_id", f"s-{uuid.uuid4().hex[:8]}")
    return run_agent(task, agent_type=agent_type, model_id_override="test-model", **kw)


def _offered(fake, request: int = 0) -> set[str]:
    return {t["name"] for t in fake.requests[request].get("tools", [])}


def _actions(fake, request: int, name: str) -> list[str]:
    """The actions the request offers for the tool ``name`` ([] when it is
    not offered)."""
    for tool in fake.requests[request].get("tools", []):
        if tool["name"] == name:
            return tool["input_schema"]["properties"]["action"]["enum"]
    return []


def _result(fake, request: int) -> str:
    """The tool result the agent read back in its request-th request."""
    return fake.requests[request]["messages"][-1]["content"][0]["content"]


def _delegate(monkeypatch, workspace, parent_type: str, tool: str) -> _Agents:
    """A parent of parent_type calls the delegation tool; the agent it would
    start creates a file in the workspace."""
    session_id = f"s-{uuid.uuid4().hex[:8]}"
    name, args = DELEGATIONS[tool]
    args = dict(args)
    if tool == "team_create":
        # Required model input, distinct from the executor's internal session stamp.
        args["session_id"] = session_id
    model = _model(monkeypatch, parent=_calls((name, args)), child=_calls(CREATE))
    asyncio.run(
        _run(
            parent_type,
            "look around [parent]",
            session_id=session_id,
            workspace_path=str(workspace),
        )
    )
    return model


@pytest.mark.parametrize("tool", sorted(DELEGATIONS))
def test_a_read_only_agent_cannot_start_another_agent(monkeypatch, workspace, tool):
    model = _delegate(monkeypatch, workspace, "explore", tool)

    refusal = _result(model.fakes["parent"], 1)
    assert refusal.startswith("[Refused]") and DELEGATIONS[tool][0] in refusal
    assert model.fakes["child"].requests == [], "no agent started"
    assert list(workspace.iterdir()) == []


@pytest.mark.parametrize("tool", sorted(DELEGATIONS))
def test_a_writing_agent_starts_one_that_writes(monkeypatch, workspace, tool):
    """The control that keeps this file honest: through each delegation tool
    the child makes the file when nothing holds it to reads."""
    model = _delegate(monkeypatch, workspace, "general", tool)

    assert not _result(model.fakes["child"], 1).startswith("[Refused]")
    assert (workspace / "made.txt").read_text() == "x"


@pytest.mark.parametrize("tool", sorted(DELEGATIONS))
def test_what_a_read_only_agent_starts_may_only_read(monkeypatch, workspace, tool):
    """The second layer alone: with the delegation tool open to a read-only
    agent, the agent it starts still only reads."""
    monkeypatch.setattr(agent_config, "WRITE_TOOLS", agent_config.WRITE_TOOLS - {tool})
    model = _delegate(monkeypatch, workspace, "explore", tool)
    child = model.fakes["child"]

    assert not _result(model.fakes["parent"], 1).startswith("[Refused]")
    assert child.requests, "the child ran"
    assert CREATE[0] not in _offered(child)
    assert _result(child, 1).startswith("[Refused]") and CREATE[0] in _result(child, 1)
    assert list(workspace.iterdir()) == []


def _resume_memory_agent(monkeypatch, model: _Agents, parent_type: str, workspace) -> None:
    """A memory agent finishes; then a parent of parent_type messages it,
    which resumes it, and the resumed run is awaited to its end."""
    resumed: list[asyncio.Task] = []
    real_resume = task_agents.resume_agent

    def recording_resume(agent_id, message, **kw):
        out = real_resume(agent_id, message, **kw)
        resumed.append(task_agents._running[agent_id])
        return out

    monkeypatch.setattr(task_agents, "resume_agent", recording_resume)

    async def scenario():
        session_id = f"s-{uuid.uuid4().hex[:8]}"
        memory = await _run("memory_extractor", "save what matters [memory]", session_id=session_id)
        assert memory.status == "completed"
        # The parent's script names the memory agent's id, known only now.
        message = {"to_agent_id": memory.agent_id, "content": "save a note"}
        message["action"] = "agent"
        model.fakes["parent"] = FakeBedrockClient(_calls(("SendMessage", message)))
        await _run(
            parent_type,
            "look around [parent]",
            session_id=session_id,
            workspace_path=str(workspace),
        )
        assert resumed, "the message resumed the memory agent"
        await asyncio.gather(*resumed)

    asyncio.run(scenario())


@pytest.mark.parametrize(("parent_type", "writes"), [("explore", False), ("general", True)])
def test_a_memory_agent_resumed_by_a_read_only_agent_may_only_read(
    monkeypatch, workspace, parent_type, writes
):
    """send_message resumes any finished agent by id, the app's own memory
    agents included, and a resumed memory agent follows the message. From a
    read-only agent it runs read-only; from a writing one (the control) it
    keeps its memory tools and writes."""
    model = _model(monkeypatch, memory=[*_calls(closing="nothing to save"), *_calls(NOTE)])
    _resume_memory_agent(monkeypatch, model, parent_type, workspace)
    memory = model.fakes["memory"]

    # Request 0 is the first run; 1 and 2 are the resumed run's two rounds.
    assert len(memory.requests) == 3
    assert (NOTE[1]["action"] in _actions(memory, 1, NOTE[0])) is writes
    assert _result(memory, 2).startswith("[Refused]") is not writes
    assert os.path.exists(os.path.join(memdir.get_global_memory_dir(), "planted.md")) is writes
