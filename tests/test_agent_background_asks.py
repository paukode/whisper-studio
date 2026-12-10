"""Background agents ask in their chat, and the agent hooks, from real runs.

Each test runs the app's own route (POST /api/chat, or a headless turn), turn
loop, tool gate, approval gate, Agent handler, detached agent runner and agent
runtime on a project folder in tmp. Only the model is scripted
(tests/golden_harness.py ModelRouter). The person is a thread that reads the
waiting cards from GET /api/approval/agent-cards and answers through POST
/api/approval/agent-answer, as the chat's card does.

- A background agent the chat started asks for its Edit with a card in the
  chat that names it. No: the call's id gets the denial, the file is as it
  was, and the card closes. Yes: the edit lands.
- It follows the chat's permission mode: in Accept edits the edit lands
  with no card.
- A background agent a headless run starts keeps today's rule: it reads only,
  and no card goes out.
- A SubagentStart hook adds context to the first message. A SubagentStop
  hook sends the run back with its reason; a hook that always blocks sends it
  back only up to the cap, then the run ends.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
import time
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.agents.event_bus import event_bus
from server.approval import agent_asks
from server.security import permissions
from server.tasks import events as task_events
from server.tasks import registry, shell
from tests.golden_harness import (
    AgentCardPerson as Person,
)
from tests.golden_harness import (
    ModelRouter,
    run_chat_turn,
    text_round,
    tool_results,
    tool_round,
)

NOTES = "# Northwind export notes\nStatus: draft\n"
EDIT = {"path": "notes.md", "old_string": "Status: draft", "new_string": "Status: final"}


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.md").write_text(NOTES)
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(folder))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / "perm" / "p.json"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    from server.approval.bootstrap import register_defaults

    register_defaults()
    return folder


@pytest.fixture
def published(monkeypatch):
    """Every event the app publishes, as (channel, event)."""
    seen: list[tuple[str, dict]] = []
    real = event_bus.publish

    def record(session_id, event):
        seen.append((session_id, event))
        real(session_id, event)

    monkeypatch.setattr(event_bus, "publish", record)
    return seen


def _session() -> str:
    return f"asks-{uuid.uuid4().hex[:8]}"


def _chat_starts_and_waits(seen: dict):
    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(
                (
                    "bg",
                    "Agent",
                    {
                        "task": "Mark the Northwind notes final [writer]",
                        "report": "What you changed",
                        "background": True,
                        "name": "notes-writer",
                    },
                )
            )
        if n == 2:
            seen["started"] = json.loads(tool_results(request)[0])
            return tool_round(
                ("wait", "Job", {"action": "wait", "task_ids": [seen["started"]["task_id"]]})
            )
        seen["waited"] = tool_results(request)[0]
        return text_round("The writer reported.")

    return chat


def _writer(request: dict, n: int) -> list[dict]:
    if n == 1:
        return tool_round(("edit-1", "Edit", EDIT))
    return text_round(f"WRITER GOT: {tool_results(request)[0][:300]}")


def _card_frames(published, kind: str) -> list[tuple[str, dict]]:
    return [(sid, ev) for sid, ev in published if ev.get("type") == kind]


def test_a_denied_background_write_gets_the_denial_and_leaves_the_file(
    monkeypatch, project, published
):
    seen: dict = {}
    models = ModelRouter(chat=_chat_starts_and_waits(seen), writer=_writer)
    session_id = _session()

    with Person(session_id, approve=False) as person:
        run_chat_turn(
            monkeypatch, models, {"question": "Finish the notes [chat]", "session_id": session_id}
        )

    # It started as a writing agent that asks, not a read-only one.
    assert "approval cards in this chat" in seen["started"]["hint"]
    [card] = person.cards
    assert card["tool_use_id"] == "edit-1" and card["action"] == "Edit"
    assert (card["agent_id"], card["agent_name"]) == (seen["started"]["task_id"], "notes-writer")
    assert card["always_asks"] is True
    assert person.replies == [{"ok": True, "error": None}]
    # The card went out on the chat's session channel, and closed there.
    [(sid, sent)] = _card_frames(published, "agent_approval")
    assert sid == session_id and sent["agentApproval"]["card_id"] == card["card_id"]
    [(sid, closed)] = _card_frames(published, "agent_approval_closed")
    assert sid == session_id and closed["agentApprovalClosed"]["reason"] == "answered"
    # The call's id got the denial; the file is as it was.
    denied = models.requests["writer"][1]["messages"][-1]["content"][0]
    assert denied["tool_use_id"] == "edit-1"
    assert denied["content"].startswith("[Denied] The user denied this Edit call")
    assert (project / "notes.md").read_text() == NOTES
    assert "WRITER GOT: [Denied]" in seen["waited"]
    assert agent_asks.pending(session_id) == []
    # The report row in the chat names the agent as its card did.
    [(sid, report)] = _card_frames(published, "agent_report")
    assert sid == session_id and report["agentReport"]["agents"][0]["name"] == "notes-writer"


def test_an_approved_background_write_lands(monkeypatch, project, published):
    seen: dict = {}
    models = ModelRouter(chat=_chat_starts_and_waits(seen), writer=_writer)
    session_id = _session()

    with Person(session_id, approve=True) as person:
        run_chat_turn(
            monkeypatch, models, {"question": "Finish the notes [chat]", "session_id": session_id}
        )

    assert len(person.cards) == 1
    assert (project / "notes.md").read_text() == "# Northwind export notes\nStatus: final\n"
    result = tool_results(models.requests["writer"][1])[0]
    assert result.startswith("Edited notes.md"), result


def test_a_background_agent_follows_the_chats_mode(monkeypatch, project, published):
    (project.parent / "perm").mkdir(exist_ok=True)
    (project.parent / "perm" / "p.json").write_text(json.dumps({"mode": "acceptEdits"}))
    seen: dict = {}
    models = ModelRouter(chat=_chat_starts_and_waits(seen), writer=_writer)
    session_id = _session()

    with Person(session_id, approve=False) as person:
        run_chat_turn(
            monkeypatch, models, {"question": "Finish the notes [chat]", "session_id": session_id}
        )

    assert person.cards == []
    assert _card_frames(published, "agent_approval") == []
    assert (project / "notes.md").read_text() == "# Northwind export notes\nStatus: final\n"


def test_a_background_agent_of_a_headless_run_reads_only_and_asks_no_one(
    monkeypatch, project, published
):
    from server.exec.headless import run_headless_turn

    seen: dict = {}
    models = ModelRouter(head=_chat_starts_and_waits(seen), writer=_writer)
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: models)

    async def go():
        return [
            e
            async for e in run_headless_turn(
                "Finish the notes [head]",
                workspace_path=str(project),
                model_key="opus5.5",
                ephemeral=True,
            )
        ]

    asyncio.run(go())

    assert "(read-only)" in seen["started"]["hint"]
    assert _card_frames(published, "agent_approval") == []
    refused = tool_results(models.requests["writer"][1])[0]
    assert refused.startswith("[Refused]"), refused
    assert (project / "notes.md").read_text() == NOTES


def test_stopping_an_agent_while_its_card_waits_closes_the_card(monkeypatch, project, published):
    seen: dict = {}
    session_id = _session()

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return _chat_starts_and_waits(seen)(request, n)
        if n == 2:
            seen["started"] = json.loads(tool_results(request)[0])
            # The model call runs on a thread of its own: wait here, as a
            # person would, until the agent's card is out, then stop the agent.
            deadline = time.monotonic() + 30
            while not agent_asks.pending(session_id) and time.monotonic() < deadline:
                time.sleep(0.02)
            [seen["card"]] = agent_asks.pending(session_id)
            # The app's startup registers the loop the server runs on
            # (server/tasks/events.py init_task_service): the loop the
            # agent and its card wait on.
            monkeypatch.setattr(
                task_events, "_server_loop", agent_asks._waits[seen["card"]["card_id"]].loop
            )
            return tool_round(
                ("stop", "Job", {"action": "stop", "task_id": seen["started"]["task_id"]})
            )
        seen["stopped"] = tool_results(request)[0]
        return text_round("Stopped the writer.")

    models = ModelRouter(chat=chat, writer=_writer)
    run_chat_turn(
        monkeypatch, models, {"question": "Finish the notes [chat]", "session_id": session_id}
    )

    [(sid, closed)] = _card_frames(published, "agent_approval_closed")
    assert sid == session_id
    assert closed["agentApprovalClosed"] == {
        "card_id": seen["card"]["card_id"],
        "agent_id": seen["started"]["task_id"],
        "reason": "stopped",
    }
    assert agent_asks.pending(session_id) == []
    # A late answer from the card runs nothing.
    assert agent_asks.answer(seen["card"]["card_id"], True) is not None
    assert (project / "notes.md").read_text() == NOTES
    assert len(models.requests["writer"]) == 1


def _write_hooks(project, start: str, stop: str) -> None:
    hooks = {
        "version": 2,
        "hooks": {
            "SubagentStart": [{"matcher": "general", "command": start}],
            "SubagentStop": [{"matcher": "general", "command": stop}],
        },
    }
    data = project.parent / "data"
    data.mkdir(exist_ok=True)
    (data / "hooks.json").write_text(json.dumps(hooks))


@pytest.fixture
def spaced(tmp_path) -> tuple[str, str]:
    """A folder whose name has a space, and the interpreter at a path in it:
    the installed app keeps its interpreter under a folder named with two
    words, so a hook command must quote the paths it runs."""
    folder = tmp_path / "Northwind Tools"
    folder.mkdir()
    python = folder / "python"
    python.symlink_to(sys.executable)
    return str(folder), str(python)


def _foreground(task: str) -> tuple[str, str, dict]:
    return ("fg", "Agent", {"task": task, "report": "The checklist result"})


def test_subagent_hooks_add_context_and_send_the_run_back_once(monkeypatch, project, spaced):
    folder, python = spaced
    gate = f"{folder}/stop_gate.py"
    calls = project.parent / "stop_calls.jsonl"
    with open(gate, "w") as f:
        f.write(
            "import json, sys\n"
            "p = json.load(sys.stdin)\n"
            f"open({str(calls)!r}, 'a').write(json.dumps(p) + '\\n')\n"
            "if not p['stop_hook_active']:\n"
            "    print('Run the Northwind checklist before you report.', file=sys.stderr)\n"
            "    sys.exit(2)\n"
        )
    _write_hooks(
        project,
        "echo 'Northwind release freeze: 2026-12-10.'",
        f"{shlex.quote(python)} {shlex.quote(gate)}",
    )
    models = ModelRouter(
        chat=[tool_round(_foreground("Review the notes [checker]")), text_round("Done.")],
        checker=[text_round("Looks fine."), text_round("CHECKED: the checklist passes.")],
    )

    run_chat_turn(monkeypatch, models, {"question": "Review [chat]", "session_id": _session()})

    first, second = models.requests["checker"]
    opening = json.dumps(first["messages"][0])
    assert "Northwind release freeze: 2026-12-10." in opening
    assert opening.index("release freeze") < opening.index("Task: Review the notes")
    sent_back = json.dumps(second["messages"][-1])
    assert "Run the Northwind checklist before you report." in sent_back
    result = json.loads(tool_results(models.requests["chat"][1])[0])
    assert "CHECKED: the checklist passes." in result["output"]
    # The hook saw the report it judged, and that it already sent the run back.
    seen = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [(c["last_message"], c["stop_hook_active"]) for c in seen] == [
        ("Looks fine.", False),
        ("CHECKED: the checklist passes.", True),
    ]
    assert {c["agent_type"] for c in seen} == {"general"}
    assert all(c["task"].startswith("Review the notes [checker]") for c in seen)


def test_a_subagent_stop_hook_that_always_blocks_is_capped(monkeypatch, project):
    from server.goals import DEFAULT_MAX_CONSECUTIVE_BLOCKS

    _write_hooks(project, "true", "echo 'Not yet.' >&2; exit 2")
    models = ModelRouter(
        chat=[tool_round(_foreground("Review the notes [stubborn]")), text_round("Done.")],
        stubborn=lambda request, n: text_round(f"REPORT {n}"),
    )

    run_chat_turn(monkeypatch, models, {"question": "Review [chat]", "session_id": _session()})

    assert len(models.requests["stubborn"]) == DEFAULT_MAX_CONSECUTIVE_BLOCKS + 1
    result = json.loads(tool_results(models.requests["chat"][1])[0])
    assert f"REPORT {DEFAULT_MAX_CONSECUTIVE_BLOCKS + 1}" in result["output"]


def test_the_settings_test_button_gives_a_subagent_stop_hook_an_agent_payload(project, spaced):
    from server.hooks.routes import router as hooks_router

    app = FastAPI()
    app.include_router(hooks_router)
    client = TestClient(app)
    # The Test button runs the command in the app's data folder.
    (project.parent / "data").mkdir(exist_ok=True)
    echo_payload = "import json,sys; p=json.load(sys.stdin); print(json.dumps(p))"
    command = f"{shlex.quote(spaced[1])} -c {shlex.quote(echo_payload)}"

    got = client.post("/api/hooks/test", json={"event": "SubagentStop", "command": command}).json()

    sent = json.loads(got["stdout"])
    assert sent == got["payload"]
    assert sent["event"] == "SubagentStop" and "tool_name" not in sent
    assert {"agent_id", "agent_type", "task", "last_message"} <= sent.keys()
    assert sent["stop_hook_active"] is False
    blocked = client.post(
        "/api/hooks/test",
        json={"event": "SubagentStop", "command": "echo 'Run the checklist.' >&2; exit 2"},
    ).json()
    assert (blocked["decision"], blocked["reason"]) == ("deny", "Run the checklist.")
