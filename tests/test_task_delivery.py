"""No wake turn, and no second report, for a result the chat already has.

A field session got a second final answer: a workflow finished while its
turn waited on an approval card, the resumed turn read the result itself,
and the wake the app had held then started a turn for the same result, with
five background updates the chat had already seen.

The record of what the chat has is ``meta.delivered`` on the task row
(server/tasks/delivery.py):

- a chat turn that reads a finished task with its own call (Job.status,
  Job.output, Job.wait, Workflow.status, Workflow.wait) has the result. An
  agent's call does not count: the chat did not read it;
- a result the running turn reads from its inbox is read, and so is every
  report row a new turn sends in its history;
- the app is told (``read_task_ids`` on a ``task_wake`` frame) so a wake it
  holds for that result is dropped;
- a wake request for results that are all read starts no turn;
- the next turn's background updates leave out what the chat has, and the
  agents of a workflow run, which reported to their run.
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.agents import completion_inject
from server.agents.event_bus import event_bus
from server.chat import stream_slot
from server.chat.engine import midturn_inbox
from server.tasks import delivery, registry, shell
from server.tasks import wake as task_wake
from server.tasks.tools import execute_background_task_tool
from server.tasks.wait import execute_task_wait
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, run_chat_turn, text_block

SID = "chat-delivery-0001"
OTHER = "chat-delivery-0002"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    stream_slot.active_streams.clear()
    stream_slot.heartbeats.clear()
    midturn_inbox.clear(SID)
    yield
    stream_slot.active_streams.clear()
    stream_slot.heartbeats.clear()
    midturn_inbox.clear(SID)


@pytest.fixture
def frames(monkeypatch):
    """Every frame published on the event bus, as (channel, event)."""
    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: seen.append((sid, ev)))
    return seen


def _read_ids(frames, session_id: str = SID) -> list[str]:
    return [
        tid
        for sid, ev in frames
        if sid == session_id and ev.get("type") == "task_wake"
        for tid in ev["taskWake"].get("read_task_ids", [])
    ]


def _command(session_id: str = SID, *, done: bool = True, result: str = "built the site") -> str:
    """A background command a chat turn started."""
    tid = registry.create_task(
        "shell",
        session_id=session_id,
        title="make site",
        command="make site",
        meta={task_wake.WAKE_META_KEY: True},
    )
    if done:
        registry.finish_task(tid, status="completed", exit_code=0, result_text=result)
    return tid


def _workflow(run_id: str, session_id: str = SID) -> str:
    tid = registry.create_task(
        "workflow",
        session_id=session_id,
        title="Workflow: site-review",
        meta={"run_id": run_id, task_wake.WAKE_META_KEY: True},
    )
    registry.finish_task(tid, status="completed", result_text="Workflow done: 3 agent(s)")
    return tid


# ── a turn's own call is a read ──────────────────────────────────────────────


@pytest.mark.parametrize("tool", ["Job.status", "Job.output"])
def test_a_chat_turns_own_read_of_a_finished_task_delivers_it(tool, frames):
    tid = _command()
    assert delivery.undelivered(SID, [tid]) == [tid]

    execute_background_task_tool(tool, {"task_id": tid}, SID)

    assert delivery.undelivered(SID, [tid]) == []
    assert _read_ids(frames) == [tid]


def test_a_wait_delivers_what_finished_and_leaves_what_still_runs(frames):
    done, running = _command(), _command(done=False)

    out = asyncio.run(
        execute_task_wait({"task_ids": [done, running], "mode": "any", "timeout_seconds": 1}, SID)
    )

    assert {i["task_id"]: i["status"] for i in json.loads(out)["items"]} == {
        done: "completed",
        running: "running",
    }
    assert delivery.undelivered(SID, [done, running]) == [running]
    assert _read_ids(frames) == [done]


def test_an_agents_read_is_not_the_chats_read(frames):
    tid = _command()

    execute_background_task_tool("Job.output", {"task_id": tid, "__agent__": True}, SID)
    asyncio.run(execute_task_wait({"task_ids": [tid], "__agent__": True}, SID))

    assert delivery.undelivered(SID, [tid]) == [tid]
    assert _read_ids(frames) == []


def test_a_read_of_a_task_that_still_runs_delivers_nothing(frames):
    tid = _command(done=False)

    execute_background_task_tool("Job.status", {"task_id": tid}, SID)
    execute_background_task_tool("Job.output", {"task_id": tid}, SID)

    assert delivery.undelivered(SID, [tid]) == [tid]
    assert _read_ids(frames) == []


def test_reading_a_workflow_run_delivers_its_task(frames, monkeypatch):
    from server.workflows import manager
    from server.workflows import tools as workflow_tools

    waited, checked = _workflow("run-a"), _workflow("run-b")
    runs = {
        rid: {"run_id": rid, "name": "site-review", "status": "done", "result": {"ok": True}}
        for rid in ("run-a", "run-b")
    }
    monkeypatch.setattr(manager, "get_run", lambda rid, **_kw: dict(runs[rid], journal=[]))

    asyncio.run(workflow_tools.execute_workflow_wait({"run_ids": ["run-a"]}, SID))
    assert delivery.undelivered(SID, [waited, checked]) == [checked]

    workflow_tools.execute_workflow_status({"run_id": "run-b"}, SID)
    assert delivery.undelivered(SID, [waited, checked]) == []
    assert _read_ids(frames) == [waited, checked]


# ── the inbox and the history ────────────────────────────────────────────────


def test_a_result_the_running_turn_takes_from_its_inbox_is_delivered(frames):
    tid = _command()
    payload = task_wake.report_payload(registry.get_task(tid))
    midturn_inbox.push(
        SID, task_wake.report_body(payload), kind=midturn_inbox.TASK_REPORT, payload=payload
    )
    assert delivery.undelivered(SID, [tid]) == [tid]

    midturn_inbox.drain(SID)

    assert delivery.undelivered(SID, [tid]) == []


def test_report_rows_in_a_new_turns_history_are_delivered(frames):
    command, agent = _command(), registry.create_task("agent", session_id=SID, title="survey")
    registry.finish_task(agent, status="completed", result_text="Surveyed 4 pages.")
    unseen = _command()
    history = [
        {"role": "user", "content": "Build the site"},
        {"role": "task_report", "content": "", "taskReport": {"task_id": command}},
        {
            "role": "agent_report",
            "content": "",
            "agentReport": {"team_id": agent, "agents": [{"agent_id": agent, "result": "ok"}]},
        },
    ]

    delivery.read_in_history(SID, history)

    assert delivery.undelivered(SID, [command, agent, unseen]) == [unseen]
    assert _read_ids(frames) == [command]


# ── the wake request ─────────────────────────────────────────────────────────


@pytest.fixture
def chat_route(monkeypatch):
    """POST /api/chat with every model client replaced by one that fails."""
    import server.chat.engine.anthropic as engine_anthropic
    import server.chat.routes as routes_mod

    def no_model():
        raise AssertionError("a model call for a wake with nothing to report")

    monkeypatch.setattr(routes_mod, "_get_bedrock_client", no_model)
    monkeypatch.setattr("server.chat.infra._get_bedrock_client", no_model)
    monkeypatch.setattr(engine_anthropic, "_get_bedrock_client", no_model)
    app = FastAPI()
    app.include_router(routes_mod.router)
    return TestClient(app)


def _wake(client, task_ids: list[str]):
    body = {
        "question": "",
        "history": [],
        "session_id": SID,
        "selected_search_indexes": [],
        "attachment_ids": [],
        "runtime_wake": {"task_ids": task_ids},
    }
    return client.post("/api/chat", json=body)


def test_a_wake_for_results_the_chat_has_starts_no_turn(chat_route, frames):
    first, second = _command(), _workflow("run-c")
    delivery.mark_read(SID, [first, second])

    reply = _wake(chat_route, [first, second])

    assert reply.status_code == 409
    assert reply.json()["error"] == delivery.NOTHING_TO_REPORT
    # No turn took the session, so the next message starts one at once.
    assert not stream_slot.is_live(SID, time.monotonic())


def test_a_wake_that_names_no_result_of_this_chat_starts_no_turn(chat_route, frames):
    elsewhere = _command(OTHER)

    for ids in ([], [elsewhere]):
        reply = _wake(chat_route, ids)
        assert reply.status_code == 409, ids
        assert reply.json()["error"] == delivery.NOTHING_TO_REPORT


def test_a_wake_with_one_unread_result_is_not_refused_as_read(frames):
    read, unread = _command(), _command()
    delivery.mark_read(SID, [read])

    assert delivery.wake_has_news(SID, {"task_ids": [read, unread]})
    assert not delivery.wake_has_news(SID, {"task_ids": [read]})


def _scripted_turn(monkeypatch, body: dict) -> tuple[list[dict], list[str]]:
    """Run one chat turn that answers in one round. Returns the model
    requests and the SSE data lines."""
    client = FakeBedrockClient([[msg_start(), *text_block("The site is built."), *msg_end()]])
    lines = run_chat_turn(monkeypatch, client, {"session_id": SID, **body})
    return client.requests, lines


def _report_row(task_id: str) -> dict:
    payload = task_wake.report_payload(registry.get_task(task_id))
    return {"role": "task_report", "content": "", "taskReport": payload}


def test_a_wake_with_an_unread_result_runs_one_turn_and_no_second_one(monkeypatch, frames):
    tid = _command(result="built the site in 41 s")
    history = [{"role": "user", "content": "Build the site"}, _report_row(tid)]
    wake = {"question": "", "history": history, "runtime_wake": {"task_ids": [tid]}}

    requests, _ = _scripted_turn(monkeypatch, wake)

    # The turn ran, and the model read the result in it.
    assert len(requests) == 1
    assert "built the site in 41 s" in json.dumps(requests[0]["messages"])
    # The same wake a second time (a second window held it too) starts none.
    with pytest.raises(AssertionError, match=delivery.NOTHING_TO_REPORT):
        _scripted_turn(monkeypatch, wake)


def test_a_users_turn_that_carries_a_report_row_leaves_no_wake_for_it(monkeypatch, frames):
    tid = _command()
    history = [{"role": "user", "content": "Build the site"}, _report_row(tid)]

    _scripted_turn(monkeypatch, {"question": "Is it done?", "history": history})

    assert not delivery.wake_has_news(SID, {"task_ids": [tid]})
    assert _read_ids(frames) == [tid]


def test_a_command_that_ends_after_the_wait_looked_is_not_marked_read(frames, monkeypatch):
    """The wait answers from one look at the row. A command that ends right
    after that look was shown as running: the chat does not have its result."""
    from server.tasks import wait

    tid = _command(done=False)
    real_view = wait._task_view
    started = time.monotonic()

    def view_then_the_command_ends(task_id, session_id):
        seen = real_view(task_id, session_id)
        if time.monotonic() - started >= 0.015:
            registry.finish_task(task_id, status="completed", exit_code=0, result_text="built")
        return seen

    monkeypatch.setattr(wait, "_task_view", view_then_the_command_ends)

    out = json.loads(
        asyncio.run(execute_task_wait({"task_ids": [tid], "timeout_seconds": 0.02}, SID))
    )

    assert out["items"][0]["status"] == "running"
    assert registry.get_task(tid)["status"] == "completed"
    assert delivery.undelivered(SID, [tid]) == [tid]
    assert _read_ids(frames) == []


@pytest.mark.parametrize("tool", ["Job.status", "Job.output"])
def test_a_command_that_ends_after_the_read_looked_is_not_marked_read(tool, frames, monkeypatch):
    """Job.status and Job.output answer from one look at the row, and mark
    from the status that answer shows."""
    from server.tasks import tools

    tid = _command(done=False)
    real_view, real_tail = tools._public_view, registry.tail_lines_of_file

    def ends(real):
        def look(*args, **kwargs):
            seen = real(*args, **kwargs)
            registry.finish_task(tid, status="completed", exit_code=0, result_text="built")
            return seen

        return look

    monkeypatch.setattr(tools, "_public_view", ends(real_view))
    monkeypatch.setattr(registry, "tail_lines_of_file", ends(real_tail))

    out = execute_background_task_tool(tool, {"task_id": tid}, SID)

    assert "running" in out
    assert registry.get_task(tid)["status"] == "completed"
    assert delivery.undelivered(SID, [tid]) == [tid]
    assert _read_ids(frames) == []


def test_a_result_the_chat_read_before_its_report_asks_for_no_wake(frames, monkeypatch):
    """A wait that returns as the command ends reads the result before the
    command's waiter reports it: the row is kept, and nobody is woken."""
    rows: list[str] = []
    monkeypatch.setattr(
        task_wake,
        "emit_session_event",
        lambda sid, *, role, payload_key, payload: rows.append(payload["task_id"]),
    )
    read, unread = _command(), _command()
    execute_background_task_tool("Job.output", {"task_id": read}, SID)
    frames.clear()
    stream_slot.active_streams[SID] = time.monotonic()

    how = [
        task_wake.report_finished(registry.get_task(tid), stopped_on_request=False)
        for tid in (read, unread)
    ]

    assert how == ["skipped:read", "live"]
    assert rows == [read, unread]
    token = stream_slot.active_streams[SID]
    assert [e.payload["task_id"] for e in midturn_inbox.drain(SID, token)] == [unread]
    assert [ev for _, ev in frames if ev["taskWake"]["task_ids"]] == []


def test_the_turn_on_the_slot_notes_a_result_it_read_with_its_own_call(frames):
    """The summary of a long turn holds the report row of a result the turn
    read itself (server/chat/turn_end_compaction.py unread_rows). A read
    with no chat turn on the slot is the read of no turn."""
    idle, live = _command(), _command()
    execute_background_task_tool("Job.output", {"task_id": idle}, SID)
    assert midturn_inbox.tasks_read(SID) == frozenset()
    stream_slot.active_streams[SID] = time.monotonic()
    execute_background_task_tool("Job.output", {"task_id": live}, SID)
    # An agent's call reads the task for the agent, not for the chat.
    other = _command()
    execute_background_task_tool("Job.output", {"task_id": other, "__agent__": True}, SID)
    assert midturn_inbox.tasks_read(SID) == {live}


# ── the next turn's background updates ───────────────────────────────────────


def _agent(title: str, **meta) -> str:
    tid = registry.create_task("agent", session_id=SID, title=title, meta=meta or None)
    registry.finish_task(tid, status="completed", result_text=f"{title}: done.")
    return tid


def test_background_updates_leave_out_workflow_agents_and_what_the_chat_has(frames):
    child = _agent("review part 2", workflow_run_id="run-d")
    reported = _agent("survey the pages")
    read_live = _workflow("run-d")
    news = _agent("check the links")
    delivery.read_in_history(
        SID,
        [
            {
                "role": "agent_report",
                "content": "",
                "agentReport": {"agents": [{"agent_id": reported}]},
            }
        ],
    )
    payload = task_wake.report_payload(registry.get_task(read_live))
    midturn_inbox.push(SID, "result", kind=midturn_inbox.TASK_REPORT, payload=payload)
    midturn_inbox.drain(SID)

    pending = [t["task_id"] for t in completion_inject.pending_completions(SID)]

    assert pending == [news]
    assert child not in pending


def test_an_agent_of_a_workflow_run_is_not_a_background_update(tmp_path, monkeypatch, frames):
    """The row the agent's journal writes names its run, so the chat's next
    turn does not report an agent whose result went to the workflow script."""
    from server.agents import journal as journal_mod

    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    for agent_id, run_id in (("agent-in-run", "run-e"), ("agent-alone", None)):
        journal = journal_mod.AgentJournal.open(
            agent_id,
            session_id=SID,
            task="Review the pricing page",
            agent_type="general",
            model="model-x",
            workflow_run_id=run_id,
        )
        assert journal is not None
        registry.finish_task(agent_id, status="completed", result_text="Reviewed.")

    assert [t["task_id"] for t in completion_inject.pending_completions(SID)] == ["agent-alone"]


def test_a_long_result_keeps_its_start_and_its_last_line_in_the_task_row():
    tid = registry.create_task("agent", session_id=SID, title="review")
    last_line = "ISSUES: 0"
    report = "First line of the report.\n" + "x" * (registry.RESULT_CHARS * 2) + "\n" + last_line

    row = registry.finish_task(tid, status="completed", result_text=report)

    assert len(row["result_text"]) <= registry.RESULT_CHARS
    assert row["result_text"].startswith("First line of the report.")
    assert row["result_text"].endswith(last_line)
    short = registry.create_task("agent", session_id=SID, title="short")
    assert (
        registry.finish_task(short, status="completed", result_text="done")["result_text"] == "done"
    )
