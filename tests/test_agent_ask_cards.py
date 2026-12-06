"""What a background agent's card does after the person acts on it.

A background agent that a chat started asks in that chat
(server/approval/agent_asks.py), and its call waits on the card.

- A person's Yes is a card's Yes: it goes through the entry point that runs
  the action's ``on_approved_by_human`` hook
  (server/approval/spec.py execute_approved_by_human). So a Yes on the first
  start of a named launch config trusts the command the card showed: the
  same command starts with no card after that, and a changed command asks.
- A reset of the chat (server/chat/session_reset.py) forgets the session's
  cards and settles the calls that wait on them, so no agent waits on a card
  that can no longer be answered. The cards and waits of other chats stay.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from server import tool_executor as te
from server.agents.event_bus import event_bus
from server.approval import agent_asks, cards
from server.approval.bootstrap import register_defaults
from server.chat.session_reset import reset_turn_state
from server.preview import launch_trust
from server.preview.router import execute_preview_tool
from server.security.permissions import MODE_DEFAULT
from tests.golden_harness import AgentCardPerson

register_defaults()

CHAT = "chat-agent-cards-0001"
ASKER = agent_asks.Asker(session_id=CHAT, agent_id="agent-0001", agent_name="site-runner")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    ws = tmp_path / "project"
    (ws / ".whisper").mkdir(parents=True)
    _write_launch(ws, ["run", "dev"])
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(ws))
    monkeypatch.setattr(
        "server.security.permissions.load_permissions", lambda: {"mode": MODE_DEFAULT}
    )
    return ws


@pytest.fixture
def spawn(monkeypatch):
    """The dev-server start the approval executor calls, stubbed."""
    started = AsyncMock(return_value=(True, "Started preview session."))
    monkeypatch.setattr("server.preview.manager.start_preview_session", started)
    return started


def _write_launch(ws, args: list[str]) -> None:
    config = {"name": "site", "runtimeExecutable": "npm", "runtimeArgs": args, "port": 5173}
    (ws / ".whisper" / "launch.json").write_text(json.dumps({"configurations": [config]}))


class _State:
    def __init__(self, output: str):
        self.tool_id = "tu_site"
        self.tool_name = "Preview.start"
        self.output = output
        self.side_effects: list = []
        self.status = "completed"


async def _agent_starts_the_site() -> str:
    """One Preview.start of the named config, as a background agent of CHAT
    makes it: the tool result its model reads."""
    sentinel = await execute_preview_tool(
        "Preview.start", {"session_name": "site", "__session_id__": CHAT}
    )
    results, _sse, _pending, _q = await te.process_tool_results(
        [_State(sentinel)],
        session_approvals={},
        config={},
        model_id="",
        recent_messages=[],
        mode=MODE_DEFAULT,
        session_id="",
        cost_session_id=CHAT,
        unattended=True,
        ask_person=ASKER,
    )
    return results[0]["content"]


def test_a_yes_on_an_agents_preview_card_trusts_the_command_it_showed(workspace, spawn):
    with AgentCardPerson(CHAT, approve=True) as person:
        first = asyncio.run(_agent_starts_the_site())
        assert len(person.cards) == 1
        assert first == "Started preview session."
        assert launch_trust.is_trusted(str(workspace), ["npm", "run", "dev"])

        # The same command again: the person already said yes to it.
        second = asyncio.run(_agent_starts_the_site())
        assert second == "Started preview session."
        assert len(person.cards) == 1
        assert spawn.await_count == 2

        # launch.json now resolves to another command: that one asks.
        _write_launch(workspace, ["run", "dev", "--host"])
        asyncio.run(_agent_starts_the_site())
        assert len(person.cards) == 2
        assert person.cards[1]["payload"]["launch_config"]["command"] == [
            "npm",
            "run",
            "dev",
            "--host",
        ]


def test_a_no_on_an_agents_preview_card_trusts_nothing(workspace, spawn):
    with AgentCardPerson(CHAT, approve=False) as person:
        denied = asyncio.run(_agent_starts_the_site())
        assert denied.startswith("[Denied]")
        asyncio.run(_agent_starts_the_site())
        assert len(person.cards) == 2
    assert spawn.await_count == 0
    assert not launch_trust.is_trusted(str(workspace), ["npm", "run", "dev"])


def _request(card_id: str, summary: str) -> dict:
    return {"card_id": card_id, "tool": "Edit", "summary": summary}


def test_a_reset_settles_the_waits_of_its_session_only(monkeypatch):
    frames: list[tuple[str, dict]] = []
    monkeypatch.setattr(event_bus, "publish", lambda sid, event: frames.append((sid, event)))
    mine = agent_asks.Asker(session_id="chat-reset", agent_id="agent-a", agent_name="writer-a")
    other = agent_asks.Asker(session_id="chat-kept", agent_id="agent-b", agent_name="writer-b")

    async def scenario():
        card_a = cards.issue(session_id="chat-reset", action="ws_edit", payload={}, tool_use_id="a")
        card_b = cards.issue(session_id="chat-kept", action="ws_edit", payload={}, tool_use_id="b")
        wait_a = asyncio.create_task(
            agent_asks.ask(mine, card_a, _request(card_a, "Edit ledger.md"))
        )
        wait_b = asyncio.create_task(
            agent_asks.ask(other, card_b, _request(card_b, "Edit roster.md"))
        )
        await asyncio.sleep(0)
        assert len(agent_asks.pending()) == 2

        cleared = reset_turn_state("chat-reset")

        # The reset session's call gets an answer at once: nothing ran.
        answer_a = await asyncio.wait_for(wait_a, timeout=2)
        assert not answer_a.approved
        assert "reset" in answer_a.refusal and "Edit ledger.md" in answer_a.refusal
        assert cleared["cleared_cards"] == 1
        assert agent_asks.pending("chat-reset") == []
        # Its card is gone for a window that reconnects, and cannot be answered.
        assert agent_asks.answer(card_a, True) is not None

        # The other chat's card still waits and still takes its answer.
        assert [c["card_id"] for c in agent_asks.pending("chat-kept")] == [card_b]
        assert not wait_b.done()
        assert agent_asks.answer(card_b, True) is None
        assert (await asyncio.wait_for(wait_b, timeout=2)).approved
        return card_a

    card_a = asyncio.run(scenario())
    closed = [
        (sid, ev["agentApprovalClosed"])
        for sid, ev in frames
        if ev["type"] == "agent_approval_closed"
    ]
    assert ("chat-reset", {"card_id": card_a, "agent_id": "agent-a", "reason": "reset"}) in closed
