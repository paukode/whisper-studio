"""A resumed fork is still a fork of its caller's conversation.

A fork sends the request of the chat that started it: the chat's system
prompt and tools array (server/agents/fork.py). A follow-up resumes it with
the same system prompt and the same tools array, which its record keeps. What
it may run is decided again in the new run: a write that needs a person gets
a card.

Each test POSTs /api/chat and runs the app's own route, turn loop, tool gate,
Agent and SendMessage handlers, agent runtime and journal on a project folder
in tmp. Only the model is scripted (tests/golden_harness.py ModelRouter).
"""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest

from server.agents import journal as journal_mod
from server.security import permissions
from server.tasks import agents as detached
from server.tasks import registry, shell
from tests.golden_harness import (
    AgentCardPerson,
    ModelRouter,
    run_chat_turn,
    text_round,
    tool_results,
    tool_round,
)

NOTES = "# Northwind export notes\nStatus: draft\n"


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
    monkeypatch.setattr(detached, "_sem", None)
    from server.approval.bootstrap import register_defaults

    register_defaults()
    return folder


def _is_fork(request: dict) -> bool:
    return "[Fork] You are a fork" in json.dumps(request["messages"])


def _without_cache_marks(value):
    if isinstance(value, dict):
        return {k: _without_cache_marks(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_marks(v) for v in value]
    return value


def _system_lines(request: dict) -> list[str]:
    system = request["system"]
    text = system if isinstance(system, str) else "\n".join(b.get("text", "") for b in system)
    return [line.strip() for line in text.splitlines() if len(line.strip()) > 60]


def _until(check, seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


class _Conversation:
    """One chat that starts a fork and a fresh agent in its first turn and
    sends the fork a follow-up in its second. ``fork_rounds`` scripts the
    fork: a function of (request, n)."""

    def __init__(self, fork_rounds):
        self.session_id = f"fork-{uuid.uuid4().hex[:8]}"
        self.chat_requests: list[dict] = []
        self.fork_requests: list[dict] = []
        self.fork_rounds = fork_rounds
        self.seen: dict = {}
        self.turn = 1
        self.models = ModelRouter(
            chat=self._chat, fresh=[text_round("FRESH REPORT: notes.md is the only file.")]
        )

    def _chat(self, request: dict, n: int) -> list[dict]:
        if _is_fork(request):
            self.fork_requests.append(request)
            return self.fork_rounds(request, len(self.fork_requests))
        self.chat_requests.append(request)
        return self._first_turn() if self.turn == 1 else self._second_turn(request)

    def _first_turn(self) -> list[dict]:
        if len(self.chat_requests) == 1:
            brief = {"report": "What you did and found"}
            return tool_round(
                ("call-fresh", "Agent", {"task": "List the files [fresh]", **brief}),
                ("call-fork", "Agent", {"task": "Draft the release note", "fork": True, **brief}),
            )
        return text_round("Both agents reported.")

    def _second_turn(self, request: dict) -> list[dict]:
        step = len(self.chat_requests) - self.first_turn_requests
        if step == 1:
            message = {
                "action": "agent",
                "to_agent_id": self.fork_id,
                "content": "Now mark the notes reviewed.",
            }
            return tool_round(("msg", "SendMessage", message))
        if step == 2:
            self.seen["reply"] = json.loads(tool_results(request)[0])
            if "error" in self.seen["reply"]:
                return text_round("The fork cannot continue.")
            wait = {"action": "wait", "task_ids": [self.fork_id]}
            return tool_round(("wait", "Job", wait))
        self.seen["waited"] = tool_results(request)[0]
        return text_round("The fork answered.")

    def first_turn(self, monkeypatch) -> None:
        body = {"question": "Plan the Northwind export [chat]", "session_id": self.session_id}
        run_chat_turn(monkeypatch, self.models, body)
        results = [json.loads(r) for r in tool_results(self.chat_requests[-1])]
        self.fork_id = next(r["agent_id"] for r in results if r["agent_type"] == "fork")
        self.first_turn_requests = len(self.chat_requests)
        self.turn = 2

    def second_turn(self, monkeypatch) -> None:
        body = {"question": "Ask the fork for more [chat]", "session_id": self.session_id}
        run_chat_turn(monkeypatch, self.models, body)
        _until(lambda: not detached._running)


def test_a_resumed_fork_sends_its_callers_system_prompt_and_tools_again(monkeypatch, project):
    def fork_rounds(request: dict, n: int) -> list[dict]:
        return text_round(f"FORK REPORT {n}: the release note is drafted.")

    talk = _Conversation(fork_rounds)
    talk.first_turn(monkeypatch)
    talk.second_turn(monkeypatch)

    assert talk.seen["reply"].get("resumed") is True, talk.seen["reply"]
    first, resumed = talk.fork_requests
    chat = talk.chat_requests[0]
    [fresh] = talk.models.requests["fresh"]
    # The instructions that only the chat has: a fresh agent does not get
    # them. The fork had them, and it has them again after the resume.
    fresh_text = "\n".join(_system_lines(fresh))
    parent_only = [line for line in _system_lines(chat) if line not in fresh_text]
    assert parent_only, "the chat has instructions that a fresh agent does not get"
    for request in (first, resumed):
        lines = _system_lines(request)
        assert [line for line in parent_only if line not in lines] == []
    assert _without_cache_marks(resumed["system"]) == _without_cache_marks(first["system"])
    assert _without_cache_marks(resumed["tools"]) == _without_cache_marks(first["tools"])
    assert _without_cache_marks(first["tools"]) == _without_cache_marks(chat["tools"])
    # It continues its own conversation: its first report, then the follow-up.
    sent = json.dumps(resumed["messages"])
    assert "FORK REPORT 1" in sent and sent.count("Now mark the notes reviewed.") == 1
    assert "FORK REPORT 2" in talk.seen["waited"]


class _ConversationWithAFoundTool(_Conversation):
    """The chat finds Cron with ToolSearch before it starts its agents."""

    def _first_turn(self) -> list[dict]:
        if len(self.chat_requests) == 1:
            return tool_round(("find", "ToolSearch", {"query": "select:Cron"}))
        if len(self.chat_requests) == 2:
            brief = {"report": "What you did and found"}
            return tool_round(
                ("call-fresh", "Agent", {"task": "List the files [fresh]", **brief}),
                ("call-fork", "Agent", {"task": "Draft the release note", "fork": True, **brief}),
            )
        return text_round("Both agents reported.")


def test_a_resumed_fork_keeps_the_tools_its_caller_found(monkeypatch, project):
    def fork_rounds(request: dict, n: int) -> list[dict]:
        if n == 1:
            return text_round("FORK REPORT 1: the release note is drafted.")
        if n == 2:
            return tool_round(("cron", "Cron", {"action": "list"}))
        return text_round(f"FORK GOT: {tool_results(request)[0][:200]}")

    talk = _ConversationWithAFoundTool(fork_rounds)
    talk.first_turn(monkeypatch)
    talk.second_turn(monkeypatch)

    assert talk.seen["reply"].get("resumed") is True, talk.seen["reply"]
    first, resumed = talk.fork_requests[:2]
    # The found tool is declared in the fork's first request, and the resumed
    # request declares the same tools.
    assert "Cron" in [t["name"] for t in first["tools"]]
    assert _without_cache_marks(resumed["tools"]) == _without_cache_marks(first["tools"])
    # The stored search result is the same reference in the two requests.
    assert json.dumps(first["messages"]).count('"tool_reference"') == 1
    assert json.dumps(resumed["messages"]).count('"tool_reference"') == 1
    # The resumed fork can call the tool.
    assert "FORK GOT:" in talk.seen["waited"]
    assert "[Refused]" not in talk.seen["waited"]
    assert "scheduler_active" in talk.seen["waited"]


def test_a_resumed_fork_asks_a_person_before_it_writes(monkeypatch, project):
    edit = {"path": "notes.md", "old_string": "Status: draft", "new_string": "Status: reviewed"}

    def fork_rounds(request: dict, n: int) -> list[dict]:
        if n == 1:
            return text_round("FORK REPORT: the release note is drafted.")
        if n == 2:
            return tool_round(("read", "Read", {"path": "notes.md"}))
        if n == 3:
            return tool_round(("edit", "Edit", edit))
        return text_round(f"FORK GOT: {tool_results(request)[0][:200]}")

    talk = _Conversation(fork_rounds)
    talk.first_turn(monkeypatch)
    with AgentCardPerson(talk.session_id, approve=False) as person:
        talk.second_turn(monkeypatch)

    # The tools array is the caller's, so the model can call Edit. The new
    # run still decides what runs: the edit needs the person, who said no.
    [card] = person.cards
    assert (card["tool_use_id"], card["agent_id"]) == ("edit", talk.fork_id)
    assert "FORK GOT: [Denied]" in talk.seen["waited"]
    assert (project / "notes.md").read_text() == NOTES


def test_a_fork_record_without_its_request_is_not_resumed_as_another_agent(monkeypatch, project):
    def fork_rounds(request: dict, n: int) -> list[dict]:
        return text_round(f"FORK REPORT {n}: the release note is drafted.")

    talk = _Conversation(fork_rounds)
    talk.first_turn(monkeypatch)
    record = journal_mod.load(talk.fork_id, talk.session_id)
    os.remove(os.path.join(record["dir"], "fork.json"))

    talk.second_turn(monkeypatch)

    assert "error" in talk.seen["reply"], talk.seen["reply"]
    assert "fork" in talk.seen["reply"]["error"]
    assert len(talk.fork_requests) == 1, "the fork ran again with another agent's request"
    assert journal_mod.load(talk.fork_id, talk.session_id)["meta"]["runs"] == 1
