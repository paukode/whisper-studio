"""Talking to an agent and resuming it, from real chat turns.

Each test POSTs /api/chat and runs the app's own route, turn loop, tool gate,
Agent and SendMessage handlers, agent runtime, inbox, journal and task
registry on a project folder in tmp. Only the model is scripted
(tests/golden_harness.py ModelRouter).

- A message to a running background agent is queued with an id, reaches the
  agent's next round once, and the notes of its result say when it was read.
  Job (action list) lists the agent by its name.
- A message to an agent that ended resumes it with a new run id: a read-only
  agent stays read-only, and the follow-up appears once.
- A record that the previous version left with an open tool call resumes as
  a valid conversation: the call gets an interrupted result with its own id,
  and the follow-up follows it in the same user message.
- A message to an agent with no stored record fails plainly and leaves
  nothing queued.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid

import pytest

from server.agents import journal as journal_mod
from server.agents.inbox import FOLLOW_UP_HEAD
from server.agents.messaging import message_bus
from server.infrastructure import session_paths
from server.security import permissions
from server.tasks import registry, shell
from tests.golden_harness import (
    AgentCardPerson,
    ModelRouter,
    run_chat_turn,
    text_round,
    tool_results,
    tool_round,
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "notes.md").write_text("# Northwind export notes\nStatus: draft\n")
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


def _session() -> str:
    return f"messages-{uuid.uuid4().hex[:8]}"


def _turn(monkeypatch, models, session_id: str, question: str) -> None:
    run_chat_turn(monkeypatch, models, {"question": question, "session_id": session_id})


def _background(call_id: str, task: str, name: str) -> tuple[str, str, dict]:
    return (
        call_id,
        "Agent",
        {"task": task, "report": "What you found", "background": True, "name": name},
    )


def _send(call_id: str, to: str, content: str) -> tuple[str, str, dict]:
    return (call_id, "SendMessage", {"action": "agent", "to_agent_id": to, "content": content})


def _wait(call_id: str, task_id: str) -> tuple[str, str, dict]:
    return (call_id, "Job", {"action": "wait", "task_ids": [task_id]})


def _wait_for(check, seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_a_message_reaches_a_running_agents_next_round_and_its_report_says_when(
    monkeypatch, project
):
    sent = threading.Event()
    seen: dict = {}
    note = "Also read the README of the Northwind exporter."

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_background("bg", "Review the notes [scout]", "scout"))
        if n == 2:
            seen["task_id"] = json.loads(tool_results(request)[0])["task_id"]
            # The scout is in its first model call before the message goes.
            _wait_for(lambda: len(models.requests["scout"]) == 1)
            return tool_round(_send("msg", "scout", note))
        if n == 3:
            seen["reply"] = json.loads(tool_results(request)[0])
            sent.set()
            return tool_round(_wait("wait", seen["task_id"]))
        if n == 4:
            seen["waited"] = tool_results(request)[0]
            return tool_round(("list", "Job", {"action": "list", "kind": "agent"}))
        seen["jobs"] = json.loads(tool_results(request)[0])
        return text_round("The scout reported.")

    def scout(request: dict, n: int) -> list[dict]:
        if n == 1:
            sent.wait(timeout=10)
            return tool_round(("read", "Read", {"path": "notes.md"}))
        return text_round("SCOUT: the notes say draft.")

    models = ModelRouter(chat=chat, scout=scout)
    session_id = _session()

    _turn(monkeypatch, models, session_id, "Review the Northwind notes [chat]")

    reply = seen["reply"]
    assert reply["status"] == "queued"
    assert reply["message_id"].startswith("msg-")
    assert reply["to"] == seen["task_id"]
    first, second = models.requests["scout"]
    assert note not in json.dumps(first)
    # Read at the start of round 2, once, with its id.
    assert json.dumps(second["messages"]).count(note) == 1
    assert reply["message_id"] in json.dumps(second["messages"][-1])
    assert f"{reply['message_id']} from the caller: read in round 2" in seen["waited"]
    events = journal_mod.load(seen["task_id"], session_id)["dir"]
    with open(f"{events}/events.jsonl") as f:
        reads = [json.loads(line) for line in f if '"message_read"' in line]
    assert [(e["message_id"], e["read_round"]) for e in reads] == [(reply["message_id"], 2)]
    [job] = seen["jobs"]["jobs"]
    assert (job["id"], job["name"], job["kind"], job["status"]) == (
        seen["task_id"],
        "scout",
        "agent",
        "completed",
    )


def test_a_resumed_agent_still_asks_in_the_chat_and_the_follow_up_appears_once(
    monkeypatch, project
):
    seen: dict = {}
    follow_up = "Now set the status line of notes.md to reviewed."

    def first_turn(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_background("bg", "Check the notes [reader]", "reader"))
        if n == 2:
            seen["agent_id"] = json.loads(tool_results(request)[0])["task_id"]
            return tool_round(_wait("wait", seen["agent_id"]))
        return text_round("The reader reported.")

    def reader(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(("read", "Read", {"path": "notes.md"}))
        if n == 2:
            return text_round("READER: the status is draft.")
        if n == 3:
            # The resumed run, asked to write: a new run reads the file again
            # before it writes it.
            return tool_round(("reread", "Read", {"path": "notes.md"}))
        if n == 4:
            body = "# Northwind export notes\nStatus: reviewed\n"
            return tool_round(("write", "Write", {"path": "notes.md", "content": body}))
        return text_round(f"READER AGAIN: {tool_results(request)[0][:300]}")

    models = ModelRouter(chat=first_turn, reader=reader)
    session_id = _session()
    _turn(monkeypatch, models, session_id, "Check the Northwind notes [chat]")
    agent_id = seen["agent_id"]
    first_run = journal_mod.load(agent_id, session_id)["meta"]
    assert first_run["read_only"] is False and first_run["asks_in_chat"] is True

    def second_turn(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_send("msg", "reader", follow_up))
        if n == 2:
            seen["reply"] = json.loads(tool_results(request)[0])
            return tool_round(_wait("wait", agent_id))
        seen["waited"] = tool_results(request)[0]
        return text_round("Done.")

    later = ModelRouter(chat=second_turn, reader=reader)
    later.requests["reader"] = models.requests["reader"]
    with AgentCardPerson(session_id, approve=False) as person:
        _turn(monkeypatch, later, session_id, "Ask the reader to update it [chat]")

    assert seen["reply"]["status"] == "queued" and seen["reply"]["resumed"] is True
    resumed = models.requests["reader"][2]
    assert json.dumps(resumed["messages"]).count(follow_up) == 1
    # The resumed agent sees its own report before the follow-up.
    assert "READER: the status is draft." in json.dumps(resumed["messages"])
    # The resumed run asks in the chat, as the first run would have.
    [card] = person.cards
    assert (card["tool_use_id"], card["agent_id"], card["agent_name"]) == (
        "write",
        agent_id,
        "reader",
    )
    denied = tool_results(models.requests["reader"][4])[0]
    assert denied.startswith("[Denied] The user denied this Write call"), denied
    assert (project / "notes.md").read_text() == "# Northwind export notes\nStatus: draft\n"
    meta = journal_mod.load(agent_id, session_id)["meta"]
    assert meta["asks_in_chat"] is True and meta["runs"] == 2
    assert len(set(meta["run_ids"])) == 2 and meta["run_id"] == meta["run_ids"][-1]


def test_a_record_with_an_open_call_resumes_with_an_interrupted_result(monkeypatch, project):
    # The record of a run that was cut while a tool ran: the last message is
    # the call, with no result.
    session_id = _session()
    agent_id = "old-agent-1"
    folder = os.path.join(session_paths.subagents_dir(session_id), agent_id)
    os.makedirs(folder)
    stored = [
        {"role": "user", "content": "Task: Count the TODOs in notes.md [legacy]"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "I will search."},
                {"type": "tool_use", "id": "grep-7", "name": "Grep", "input": {"pattern": "TODO"}},
            ],
        },
    ]
    with open(f"{folder}/messages.json", "w") as f:
        json.dump(stored, f)
    with open(f"{folder}/meta.json", "w") as f:
        json.dump(
            {
                "agent_id": agent_id,
                "session_id": session_id,
                "agent_type": "explore",
                "model": "global.anthropic.claude-opus-5-5",
                "task": "Count the TODOs in notes.md",
                "read_only": True,
                "isolation": "none",
                "asks_in_chat": False,
                "status": "killed",
                "stop_reason": "cancelled",
                "runs": 1,
            },
            f,
        )
    seen: dict = {}

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_send("msg", agent_id, "Give me the count you have."))
        if n == 2:
            return tool_round(_wait("wait", agent_id))
        seen["waited"] = tool_results(request)[0]
        return text_round("Done.")

    models = ModelRouter(chat=chat, legacy=[text_round("LEGACY: no count yet.")])

    _turn(monkeypatch, models, session_id, "What did the old agent find? [chat]")

    [request] = models.requests["legacy"]
    assert request["messages"][:2] == stored
    paired, follow_up = request["messages"][2]["content"]
    assert paired["tool_use_id"] == "grep-7" and paired["is_error"] is True
    assert paired["content"].startswith("Interrupted:")
    assert follow_up["text"].startswith(FOLLOW_UP_HEAD)
    assert json.dumps(request["messages"]).count("Give me the count you have.") == 1
    assert "LEGACY: no count yet." in seen["waited"]


def test_a_message_to_an_agent_with_no_record_fails_plainly(monkeypatch, project):
    session_id = _session()
    registry.create_task(
        "agent",
        session_id=session_id,
        title="Old scan",
        meta={"agent_name": "ghost"},
        task_id="gone-1",
    )
    registry.finish_task("gone-1", status="completed", exit_code=None, result_text="done")
    seen: dict = {}

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_send("a", "ghost", "Are you there?"), _send("b", "nobody", "Hello?"))
        seen["replies"] = [json.loads(r) for r in tool_results(request)]
        return text_round("Neither could be reached.")

    models = ModelRouter(chat=chat)

    _turn(monkeypatch, models, session_id, "Ping the old agents [chat]")

    ghost, nobody = seen["replies"]
    assert ghost == {"error": "agent gone-1 is not running and has no stored record to resume"}
    assert nobody == {"error": "no agent nobody is running or recorded"}
    assert message_bus.receive("gone-1") == []
