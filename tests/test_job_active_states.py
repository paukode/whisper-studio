"""A job that has not ended is active: it waits for a slot or it works.

Job wait, Stop (the model's tool and the task list's button) and the
admission of a new background agent read ONE predicate
(server.agents.outcome.is_active), so they agree about a pending job:

- a wait on it does not return as finished,
- Stop cancels it, and its model is never called,
- it counts to the session's cap of background agents.

A follow-up to an agent that ended schedules one resume. A second message
that comes while that resume waits for a slot joins the inbox of the same
run: no second run starts.

The slot and resume cases run real chat turns (POST /api/chat) on the app's
own route, turn loop, tool gate, Agent, SendMessage and Job handlers, agent
runtime and task registry. Only the model is scripted.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid

import pytest

from server.agents import journal as journal_mod
from server.agents.outcome import JOB_STATES
from server.security import permissions
from server.tasks import agents as detached
from server.tasks import events as task_events
from server.tasks import registry, shell
from tests.golden_harness import ModelRouter, run_chat_turn, text_round, tool_results, tool_round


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
    # A new semaphore for the loop of this test's app.
    monkeypatch.setattr(detached, "_sem", None)
    from server.approval.bootstrap import register_defaults

    register_defaults()
    return folder


def _row(status: str, session_id: str) -> str:
    """A job row of ``session_id`` in ``status``."""
    task_id = registry.create_task(
        "agent", session_id=session_id, title="Check the ledger", pending=True
    )
    if status == "pending":
        return task_id
    with registry._get_conn() as conn:
        conn.execute("UPDATE agent_tasks SET status='running' WHERE task_id=?", (task_id,))
    if status != "running":
        registry.finish_task(task_id, status=status, result_text="LEDGER: 4 rows.")
    return task_id


def _wait_says_finished(task_id: str, session_id: str) -> bool:
    from server.tasks.wait import execute_task_wait

    reply = json.loads(
        asyncio.run(execute_task_wait({"task_ids": [task_id], "timeout_seconds": 0.05}, session_id))
    )
    [item] = reply["items"]
    assert reply["timed_out"] is (not item["finished"])
    return item["finished"]


def _tool_stop_is_sent(monkeypatch, task_id: str, session_id: str) -> bool:
    from server.tasks.tools import execute_background_task_tool

    sent: list[str] = []
    monkeypatch.setattr(
        "server.tasks.stop.stop_row_from_thread", lambda task: sent.append(task["task_id"]) or True
    )
    execute_background_task_tool("Job.stop", {"task_id": task_id}, session_id)
    return sent == [task_id]


def _button_stop_is_sent(monkeypatch, task_id: str) -> bool:
    from server.tasks.routes import stop_background_task

    sent: list[str] = []

    async def stop_row(task: dict) -> bool:
        sent.append(task["task_id"])
        return True

    monkeypatch.setattr("server.tasks.stop.stop_row", stop_row)
    reply = asyncio.run(stop_background_task(task_id))
    assert reply["stopped"] is (sent == [task_id])
    return reply["stopped"]


def _fills_the_cap(monkeypatch, status: str) -> bool:
    """Whether as many jobs in ``status`` as the cap allows exclude one more."""
    from server import agent_tools
    from server.agent_tools.spawn import DETACHED_PER_SESSION_CAP

    session_id = f"cap-{status}-{uuid.uuid4().hex[:6]}"
    for _ in range(DETACHED_PER_SESSION_CAP):
        _row(status, session_id)
    started: list[str] = []
    monkeypatch.setattr(
        "server.tasks.agents.start_detached_agent",
        lambda task, **kw: started.append(task) or "new-task-1",
    )
    brief = {"task": "One more check", "report": "What you found", "background": True}
    reply = json.loads(asyncio.run(agent_tools.execute_spawn_agent(brief, session_id, None)))
    assert ("error" in reply) is (not started)
    return not started


@pytest.mark.parametrize("status", JOB_STATES)
def test_wait_stop_and_admission_agree_about_each_job_state(monkeypatch, project, status):
    session_id = f"states-{uuid.uuid4().hex[:6]}"
    task_id = _row(status, session_id)

    waited_as_finished = _wait_says_finished(task_id, session_id)
    answers = {
        "the wait holds": not waited_as_finished,
        "the model's Stop is sent": _tool_stop_is_sent(monkeypatch, task_id, session_id),
        "the button's Stop is sent": _button_stop_is_sent(monkeypatch, task_id),
        "it counts to the cap": _fills_the_cap(monkeypatch, status),
    }

    assert len(set(answers.values())) == 1, (status, answers)
    assert answers["the wait holds"] is (status in ("pending", "running")), status


def _background(marker: str) -> tuple[str, str, dict]:
    brief = {
        "task": f"Check the notes [{marker}]",
        "report": "What you found",
        "background": True,
        "name": marker,
    }
    return (f"call-{marker}", "Agent", brief)


def _until(check, seconds: float = 10.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_a_pending_job_waits_and_a_stop_ends_it_before_its_model_is_called(monkeypatch, project):
    slots = detached.DETACHED_CONCURRENCY
    holders = [f"holder-{i}" for i in range(slots)]
    release = threading.Event()
    seen: dict = {}

    def holder(marker: str):
        def script(request: dict, n: int) -> list[dict]:
            release.wait(timeout=10)
            return text_round(f"{marker} finished.")

        return script

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(*(_background(m) for m in [*holders, "queued"]))
        if n == 2:
            ids = [json.loads(r)["task_id"] for r in tool_results(request)]
            seen["queued_id"] = ids[-1]
            seen["holder_ids"] = ids[:-1]
            # The holders keep every slot in their model call.
            _until(lambda: sum(len(models.requests[m]) for m in holders) == slots)
            wait = {"action": "wait", "task_ids": [ids[-1]], "timeout_seconds": 1}
            return tool_round(("wait-queued", "Job", wait))
        if n == 3:
            seen["waited"] = json.loads(tool_results(request)[0])
            return tool_round(("stop", "Job", {"action": "stop", "task_id": seen["queued_id"]}))
        if n == 4:
            seen["stop"] = tool_results(request)[0]
            _until(lambda: registry.get_task(seen["queued_id"])["status"] == "killed")
            release.set()
            wait = {"action": "wait", "task_ids": seen["holder_ids"]}
            return tool_round(("wait-holders", "Job", wait))
        return text_round("The holders reported.")

    models = ModelRouter(
        chat=chat,
        queued=[text_round("QUEUED: this must never be written.")],
        **{m: holder(m) for m in holders},
    )
    session_id = f"pending-{uuid.uuid4().hex[:8]}"
    # The app's startup names the server loop, where a Stop from a tool thread
    # runs (server/tasks/stop.py). The harness has no startup.
    real_start = detached.start_detached_agent

    def start_detached_agent(*args, **kwargs):
        monkeypatch.setattr(task_events, "_server_loop", asyncio.get_running_loop())
        return real_start(*args, **kwargs)

    monkeypatch.setattr(detached, "start_detached_agent", start_detached_agent)

    run_chat_turn(
        monkeypatch, models, {"question": "Check the notes [chat]", "session_id": session_id}
    )

    [item] = seen["waited"]["items"]
    assert (item["status"], item["finished"]) == ("pending", False), item
    assert seen["waited"]["timed_out"] is True
    assert seen["stop"].startswith("Stop signal sent"), seen["stop"]
    # Both slots are free again and the stopped job still never ran.
    _until(lambda: not detached._running)
    assert models.requests["queued"] == [], "the model of a stopped pending job was called"
    assert registry.get_task(seen["queued_id"])["status"] == "killed"
    for task_id in seen["holder_ids"]:
        assert registry.get_task(task_id)["status"] == "completed"


@pytest.mark.parametrize("address", ["id", "name"])
def test_two_follow_ups_while_the_slots_are_held_give_one_resume(monkeypatch, project, address):
    slots = detached.DETACHED_CONCURRENCY
    holders = [f"holder-{i}" for i in range(slots)]
    release = threading.Event()
    seen: dict = {}
    first, second = "Also count the TODO lines.", "And name the newest file."

    def reader(request: dict, n: int) -> list[dict]:
        if n == 1:
            return text_round("READER: the status is draft.")
        return text_round("READER AGAIN: 2 TODO lines, the newest file is notes.md.")

    def start(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_background("reader"))
        if n == 2:
            seen["agent_id"] = json.loads(tool_results(request)[0])["task_id"]
            wait = {"action": "wait", "task_ids": [seen["agent_id"]]}
            return tool_round(("wait", "Job", wait))
        return text_round("The reader reported.")

    models = ModelRouter(chat=start, reader=reader)
    session_id = f"resume-{uuid.uuid4().hex[:8]}"
    run_chat_turn(
        monkeypatch, models, {"question": "Check the notes [chat]", "session_id": session_id}
    )
    agent_id = seen["agent_id"]
    _until(lambda: not detached._running)

    def holder(marker: str):
        def script(request: dict, n: int) -> list[dict]:
            release.wait(timeout=10)
            return text_round(f"{marker} finished.")

        return script

    def send(call_id: str, content: str) -> tuple[str, str, dict]:
        to = agent_id if address == "id" else "reader"
        message = {"action": "agent", "to_agent_id": to, "content": content}
        return (call_id, "SendMessage", message)

    def follow_up(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(*(_background(m) for m in holders))
        if n == 2:
            _until(lambda: sum(len(later.requests[m]) for m in holders) == slots)
            return tool_round(send("msg-1", first))
        if n == 3:
            seen["first_reply"] = json.loads(tool_results(request)[0])
            seen["row_while_waiting"] = registry.get_task(agent_id)["status"]
            return tool_round(send("msg-2", second))
        if n == 4:
            seen["second_reply"] = json.loads(tool_results(request)[0])
            seen["runs_scheduled"] = sum(
                1 for task in asyncio.all_tasks(seen["loop"]) if agent_id in task.get_name()
            )
            release.set()
            wait = {"action": "wait", "task_ids": [agent_id]}
            return tool_round(("wait", "Job", wait))
        seen["waited"] = json.loads(tool_results(request)[0])
        return text_round("The reader answered both.")

    later = ModelRouter(chat=follow_up, reader=reader, **{m: holder(m) for m in holders})
    later.requests["reader"] = models.requests["reader"]
    real_resume = detached.resume_agent

    def resume_agent(*args, **kwargs):
        seen["loop"] = asyncio.get_running_loop()
        return real_resume(*args, **kwargs)

    monkeypatch.setattr(detached, "resume_agent", resume_agent)
    run_chat_turn(
        monkeypatch, later, {"question": "Ask the reader more [chat]", "session_id": session_id}
    )
    _until(lambda: not detached._running)

    assert seen["first_reply"].get("resumed") is True
    assert seen["second_reply"]["status"] == "queued"
    assert not seen["second_reply"].get("resumed"), "the second message started a run of its own"
    assert seen["row_while_waiting"] == "pending"
    assert seen["runs_scheduled"] == 1
    # One resumed run: the agent's model was called once more, and that
    # request has both messages, each once.
    assert len(models.requests["reader"]) == 2
    resumed = json.dumps(models.requests["reader"][1]["messages"])
    assert resumed.count(first) == 1 and resumed.count(second) == 1
    meta = journal_mod.load(agent_id, session_id)["meta"]
    assert meta["runs"] == 2
    [item] = seen["waited"]["items"]
    assert item["status"] == "completed"
    for reply in (seen["first_reply"], seen["second_reply"]):
        assert f"{reply['message_id']} from the caller: read in round 1" in item["result_tail"]
