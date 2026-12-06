"""The approval policy of a run goes down with every delegation.

A background agent that a chat started asks a person in that chat for its
gated calls (server/approval/agent_asks.py). The agents it starts, with the
Agent tool or with a forked skill, ask in the same chat: a call that needs a
person in the parent needs one in the child. A denial is final, and nothing
runs before the answer.

The policy is the run's own state (``asks_in_chat_scope``), so a caller that
leaves it out cannot widen it: a gated call that reaches the gate inside such
a run with nowhere to ask is refused, never approved by the run itself.

The delegation tests run the real run_agent, router, delegation tools,
approval gate and cards. Only the model is scripted, one script per agent,
and the person answers over HTTP as the chat's card does.
"""

import asyncio
import json
import uuid

import pytest

from server import tool_executor as te
from server.agents.runtime import run_agent
from server.approval import agent_asks
from server.approval.markers import approval_request
from server.security import permissions
from server.tasks import registry, shell
from tests.golden_harness import AgentCardPerson as Person
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block
from tests.test_ask_user_pause_resume import _State

CHILD_TASK = "make the ledger file [child]"
DELEGATIONS = {
    "Agent": ("Agent", {"report": "what you made", "task": CHILD_TASK, "agent_type": "general"}),
    "forked skill": ("Skill", {"skill_name": "ledger", "input": CHILD_TASK}),
}
CREATE = ("Write", {"path": "ledger.txt", "content": "4 rows"})


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    from server import skills
    from server.approval.bootstrap import register_defaults

    register_defaults()
    folder = tmp_path / "skills" / "ledger"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: ledger\ndescription: Keep the ledger in an agent.\ncontext: fork\n"
        "agent: general\n---\n\nDo what the request asks.\n"
    )
    monkeypatch.setattr(skills, "SKILLS_CONFIG_PATH", str(tmp_path / "skills_config.json"))
    monkeypatch.setattr(skills, "SKILLS", skills.load_skills(str(tmp_path / "skills")))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / "perm" / "p.json"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    ws = tmp_path / "ws"
    ws.mkdir()
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(ws))
    return ws


class _Agents:
    """The model of several agents: each gets its own scripted rounds, picked
    by the [marker] in its first message."""

    def __init__(self, **scripts: list[list[dict]]):
        self.fakes = {marker: FakeBedrockClient(rounds) for marker, rounds in scripts.items()}

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        first = json.dumps(json.loads(body)["messages"][0])
        for marker, fake in self.fakes.items():
            if f"[{marker}]" in first:
                return fake.invoke_model_with_response_stream(modelId, contentType, accept, body)
        raise RuntimeError(f"an agent no script names ran: {first[:200]}")


def _calls(*calls) -> list[list[dict]]:
    rounds = [
        [msg_start(), *tool_use_block(f"call-{i}", name, args), *msg_end("tool_use")]
        for i, (name, args) in enumerate(calls)
    ]
    rounds.append([msg_start(), *text_block("done"), *msg_end()])
    return rounds


def _delegate(monkeypatch, tool: str, approve: bool):
    """A background agent of a chat (it asks there) delegates the write to an
    agent it starts with ``tool``. Returns the model, the person and the
    parent's result."""
    session_id = f"delegated-{uuid.uuid4().hex[:8]}"
    model = _Agents(parent=_calls(DELEGATIONS[tool]), child=_calls(CREATE))
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: model)
    with Person(session_id, approve=approve) as person:
        result = asyncio.run(
            run_agent(
                "keep the ledger [parent]",
                agent_type="general",
                model_id_override="test-model",
                session_id=session_id,
                asks_in_chat=True,
                agent_name="lead",
                # A background agent of the chat: the first level.
                depth=1,
            )
        )
    return model, person, result


def _child_result(model: _Agents) -> str:
    """The tool result the child read for its write."""
    return model.fakes["child"].requests[1]["messages"][-1]["content"][0]["content"]


@pytest.mark.parametrize("tool", DELEGATIONS)
def test_a_denied_write_of_a_delegated_agent_does_not_run(monkeypatch, workspace, tool):
    model, person, result = _delegate(monkeypatch, tool, approve=False)

    # The child asked the person of the parent's chat, in its own name.
    [card] = person.cards
    assert card["tool"] == "Write" and card["tool_use_id"] == "call-0"
    assert card["agent_id"] != result.agent_id, "the card names the agent that asks"
    assert person.replies == [{"ok": True, "error": None}]
    # The denial is the call's result, and it is final: nothing was written.
    assert _child_result(model).startswith("[Denied] The user denied this Write call")
    assert not (workspace / "ledger.txt").exists()
    assert agent_asks.pending() == []


@pytest.mark.parametrize("tool", DELEGATIONS)
def test_a_delegated_write_runs_only_after_the_person_says_yes(monkeypatch, workspace, tool):
    seen: dict = {}
    real_ask = agent_asks.ask

    async def ask(asker, card_id, request):
        seen["written_before_the_answer"] = (workspace / "ledger.txt").exists()
        return await real_ask(asker, card_id, request)

    monkeypatch.setattr(agent_asks, "ask", ask)

    model, person, result = _delegate(monkeypatch, tool, approve=True)

    assert len(person.cards) == 1
    assert seen["written_before_the_answer"] is False
    assert (workspace / "ledger.txt").read_text() == "4 rows"
    assert not _child_result(model).startswith("[Denied]")


def test_the_record_of_a_delegated_agent_keeps_the_policy_for_a_resume(monkeypatch, workspace):
    from server.agents import journal as journal_mod

    model, person, result = _delegate(monkeypatch, "Agent", approve=False)

    [card] = person.cards
    child = journal_mod.load(card["agent_id"])
    assert child["meta"]["parent_agent_id"] == result.agent_id
    assert child["meta"]["asks_in_chat"] is True


def test_a_gated_call_with_nowhere_to_ask_is_refused_inside_a_run_that_asks(monkeypatch, workspace):
    """The backstop: the gate never falls back to the unattended approval
    inside a run whose policy is to ask a person."""
    ran: list[dict] = []

    async def fake_executor(ws_parsed, **kwargs):
        ran.append(ws_parsed)
        raise AssertionError("the action ran without a decision")

    monkeypatch.setattr("server.tool_approvals._execute_ws_approval_inline", fake_executor)
    payload = json.dumps(
        {"action": "Write.replace", "path": "ledger.txt", "content": "4 rows", "original": ""}
    )

    async def gate():
        token = agent_asks.asks_in_chat_scope.set(True)
        try:
            return await te.process_tool_results(
                [_State("call-9", "Write.replace", approval_request(payload))],
                session_approvals={},
                config=None,
                model_id="",
                recent_messages=[],
                unattended=True,
                # The caller left the asker out.
                ask_person=None,
            )
        finally:
            agent_asks.asks_in_chat_scope.reset(token)

    results, _sse, pending, _question = asyncio.run(gate())

    assert ran == []
    assert pending is False
    [result] = results
    assert result["tool_use_id"] == "call-9"
    assert result["content"].startswith("[Refused]"), result["content"]
    assert not (workspace / "ledger.txt").exists()
