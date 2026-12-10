"""What an agent starts with: a fresh context or a fork of the chat's.

Each test POSTs /api/chat and runs the app's own route, turn loop, tool gate,
Agent handler, agent runtime, task list and file tools on a real project
folder in tmp. Only the model is scripted (tests/golden_harness.py
ModelRouter); every assertion reads a request the model got, a file on disk
or a stored task list.

- A fresh agent's request holds only its brief: a private sentence of the
  chat is not in it. A fork's request is the chat's request (the same system
  prompt, tools and messages), then one placeholder result per call and the
  brief, so it holds the sentence.
- An agent's Tasks call writes the agent's own list and leaves the chat's
  list as it was, on disk and in the chat's next turn. The next turn does
  not report the agent's result again: the chat read it as the tool result.
- A fresh agent knows no file the chat read; a fork starts knowing them.
- A fork cannot start a fork.
- The project instructions (the project WHISPER.md and AGENTS.md) reach a
  fresh agent once, in its own system prompt, and a fork once, in the chat's.
"""

from __future__ import annotations

import json
import uuid

import pytest

from server.agents.fork import PLACEHOLDER
from server.infrastructure import session_paths
from server.security import permissions
from server.tasks import registry, shell
from tests.golden_harness import (
    ModelRouter,
    run_chat_turn,
    text_round,
    tool_results,
    tool_round,
)

PRIVATE = "Priya Shah's budget code for the Northwind export is NW-4471."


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
    return f"context-{uuid.uuid4().hex[:8]}"


def _turn(monkeypatch, models, session_id: str, question: str) -> None:
    run_chat_turn(monkeypatch, models, {"question": question, "session_id": session_id})


def _agent(call_id: str, task: str, **extra) -> tuple[str, str, dict]:
    return (call_id, "Agent", {"task": task, "report": "What you did and found", **extra})


def _is_fork(request: dict) -> bool:
    return "[Fork] You are a fork" in json.dumps(request["messages"])


def _without_cache_marks(value):
    """``value`` without cache_control marks: where a request puts its
    checkpoints is not part of the prefix it shares."""
    if isinstance(value, dict):
        return {k: _without_cache_marks(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_without_cache_marks(v) for v in value]
    return value


def _results(request: dict) -> list[dict]:
    return [json.loads(r) for r in tool_results(request)]


def test_a_private_sentence_is_absent_from_a_fresh_agent_and_present_in_a_fork(
    monkeypatch, project
):
    chat_requests: list[dict] = []
    fork_requests: list[dict] = []

    def chat(request: dict, n: int) -> list[dict]:
        if _is_fork(request):
            fork_requests.append(request)
            return text_round("FORK REPORT: the release note uses budget code NW-4471.")
        chat_requests.append(request)
        if len(chat_requests) == 1:
            return tool_round(
                _agent("call-fresh", "List the files of the project [fresh]"),
                _agent("call-fork", "Draft the release note", fork=True),
            )
        return text_round("Both agents reported.")

    models = ModelRouter(chat=chat, fresh=[text_round("FRESH REPORT: notes.md is the only file.")])

    _turn(monkeypatch, models, _session(), f"Plan the Northwind export. {PRIVATE} [chat]")

    [fresh] = models.requests["fresh"]
    assert "NW-4471" not in json.dumps(fresh)
    [fork] = fork_requests
    assert PRIVATE in json.dumps(fork["messages"])

    # The fork sends the chat's request: the same system prompt and tools,
    # the chat's messages, then the reply that holds both calls.
    first = chat_requests[0]
    assert fork["system"] == first["system"]
    assert fork["tools"] == first["tools"]
    asked = _without_cache_marks(first["messages"])
    assert _without_cache_marks(fork["messages"][: len(asked)]) == asked
    reply = fork["messages"][len(asked)]
    assert reply["role"] == "assistant"
    assert [b["id"] for b in reply["content"] if b["type"] == "tool_use"] == [
        "call-fresh",
        "call-fork",
    ]
    # One user message: the same placeholder for each call, then the brief.
    *placeholders, brief = fork["messages"][-1]["content"]
    assert [(p["tool_use_id"], p["content"]) for p in placeholders] == [
        ("call-fresh", PLACEHOLDER),
        ("call-fork", PLACEHOLDER),
    ]
    assert "Task: Draft the release note" in brief["text"]
    assert len(fork["messages"]) == len(asked) + 2

    by_id = {r["agent_id"]: r for r in _results(chat_requests[-1])}
    outputs = [r["output"] for r in by_id.values()]
    assert any("FRESH REPORT" in o for o in outputs)
    assert any("FORK REPORT" in o for o in outputs)
    fork_row = next(r for r in by_id.values() if "FORK REPORT" in r["output"])
    assert registry.get_task(fork_row["agent_id"])["meta"]["agent_type"] == "fork"


def test_an_agents_tasks_call_leaves_the_chats_list_as_it_was(monkeypatch, project):
    chat_items = [
        {"content": "Read the Northwind spec", "status": "in_progress"},
        {"content": "Write the exporter", "status": "pending"},
    ]
    agent_items = [{"content": "Agent private step", "status": "completed"}]
    models = ModelRouter(
        chat=[
            tool_round(("tasks-1", "Tasks", {"items": chat_items})),
            tool_round(_agent("call-planner", "Plan the exporter [planner]")),
            text_round("The planner reported."),
        ],
        planner=[
            tool_round(("tasks-2", "Tasks", {"items": agent_items})),
            text_round("PLAN: one step, done."),
        ],
    )
    session_id = _session()

    _turn(monkeypatch, models, session_id, "Build the Northwind exporter [chat]")

    [result] = _results(models.requests["chat"][-1])
    assert result["status"] == "completed", result
    with open(f"{session_paths.session_dir(session_id)}/tasks.json") as f:
        chat_list = json.load(f)
    assert [(t["subject"], t["status"]) for t in chat_list] == [
        ("Read the Northwind spec", "in_progress"),
        ("Write the exporter", "pending"),
    ]
    agent_folder = f"{session_paths.subagents_dir(session_id)}/{result['agent_id']}"
    with open(f"{agent_folder}/tasks.json") as f:
        assert [t["subject"] for t in json.load(f)] == ["Agent private step"]

    # The chat's next turn is shown its own list, not the agent's. The
    # agent's report, read as the tool result, is not reported again.
    later = ModelRouter(chat=[text_round("Continuing the plan.")])
    _turn(monkeypatch, later, session_id, "Go on [chat]")
    [request] = later.requests["chat"]
    turn_state = json.dumps(request["messages"][-1])
    assert "TASK LIST of this session" in turn_state
    assert "Read the Northwind spec" in turn_state
    assert "Agent private step" not in turn_state
    assert "Background task updates" not in turn_state


def test_a_fresh_agent_knows_no_file_the_chat_read_and_a_fork_does(monkeypatch, project):
    fork_requests: list[dict] = []
    chat_requests: list[dict] = []
    new_text = "# Northwind export notes\nStatus: reviewed\n"

    def chat(request: dict, n: int) -> list[dict]:
        if _is_fork(request):
            fork_requests.append(request)
            if len(fork_requests) == 1:
                return tool_round(("w-fork", "Write", {"path": "notes.md", "content": new_text}))
            return text_round(f"FORK WROTE: {tool_results(request)[0][:200]}")
        chat_requests.append(request)
        step = len(chat_requests)
        if step == 1:
            return tool_round(("read-1", "Read", {"path": "notes.md"}))
        if step == 2:
            return tool_round(_agent("call-fresh", "Mark the notes reviewed [fresh]"))
        if step == 3:
            return tool_round(_agent("call-fork", "Mark the notes reviewed", fork=True))
        return text_round("Done.")

    def fresh(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(("w-fresh", "Write", {"path": "notes.md", "content": "lost"}))
        return text_round(f"FRESH GOT: {tool_results(request)[0][:300]}")

    models = ModelRouter(chat=chat, fresh=fresh)

    _turn(monkeypatch, models, _session(), "Review the Northwind notes [chat]")

    refused = tool_results(models.requests["fresh"][1])[0]
    assert "Read the file first" in refused, refused
    written = tool_results(fork_requests[1])[0]
    assert "Read the file first" not in written, written
    assert (project / "notes.md").read_text() == new_text


def test_a_fork_cannot_start_a_fork(monkeypatch, project):
    fork_requests: list[dict] = []

    def chat(request: dict, n: int) -> list[dict]:
        if _is_fork(request):
            fork_requests.append(request)
            if len(fork_requests) == 1:
                return tool_round(_agent("call-inner", "Split the work again", fork=True))
            return text_round(f"FORK GOT: {tool_results(request)[0]}")
        if n == 1:
            return tool_round(_agent("call-outer", "Check the notes", fork=True))
        return text_round("The fork reported.")

    models = ModelRouter(chat=chat)

    _turn(monkeypatch, models, _session(), "Check the Northwind notes [chat]")

    # One fork ran two rounds; a second fork would have sent a request too.
    assert len(fork_requests) == 2
    refused = tool_results(fork_requests[1])[0]
    assert refused.startswith("Error: a fork cannot start a fork"), refused


def test_the_project_instructions_reach_a_fresh_agent_and_a_fork_once(monkeypatch, project):
    """A fresh agent must know the test command and the conventions that the
    user wrote for the project, as the chat does. A fork sends the chat's
    system prompt, which holds them already, so it gets no second copy."""
    profile = "Run the tests with: make check-northwind"
    agents_md = "Keep each export function under 40 lines."
    with open(session_paths.project_profile_path(str(project)), "w") as f:
        f.write(profile)
    (project / "AGENTS.md").write_text(agents_md)
    # The chat route reads the folder through its own import of the function.
    monkeypatch.setattr("server.chat.routes.get_workspace_path", lambda: str(project))
    chat_requests: list[dict] = []
    fork_requests: list[dict] = []

    def chat(request: dict, n: int) -> list[dict]:
        if _is_fork(request):
            fork_requests.append(request)
            return text_round("FORK REPORT: done.")
        chat_requests.append(request)
        if len(chat_requests) == 1:
            return tool_round(
                _agent("call-fresh", "Run the checks [fresh]"),
                _agent("call-fork", "Run the checks", fork=True),
            )
        return text_round("Both agents reported.")

    models = ModelRouter(chat=chat, fresh=[text_round("FRESH REPORT: done.")])

    _turn(monkeypatch, models, _session(), "Check the Northwind export [chat]")

    fresh_system = json.dumps(models.requests["fresh"][0]["system"])
    assert fresh_system.count(profile) == 1
    assert fresh_system.count(agents_md) == 1
    assert "## Project instructions" in fresh_system
    [fork] = fork_requests
    assert fork["system"] == chat_requests[0]["system"]
    assert json.dumps(fork["system"]).count(profile) == 1
