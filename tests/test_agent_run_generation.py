"""Each scheduled run of an agent owns its claim, inbox, grant and row.

An agent id names the conversation, not the run. A resume can claim the id
while the run before it still tidies up (an isolated run harvests its
worktree after its claim and row ended). The ending run's teardown then
leaves the resume's claim, row, progress channel, inbox and grant alone.

A resume is one more job of the session: at the cap of background agents it
is refused before its message is queued. A run cancelled before its first
step still ends its claim and its row, so a wait on it finishes.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types
import uuid

import pytest

from server.agents import extensions as budget_extensions
from server.agents import journal as journal_mod
from server.agents.messaging import message_bus
from server.agents.registry import AgentRegistry, agent_registry
from server.tasks import agents as detached
from server.tasks import events as task_events
from server.tasks import registry
from tests import test_job_active_states as _states
from tests.golden_harness import ModelRouter, run_chat_turn, text_round, tool_results, tool_round
from tests.test_job_active_states import _background, _row, _until

# The fixture of the job-state tests: a workspace folder and private stores.
project = _states.project


def _released(event: threading.Event, text: str):
    def script(request: dict, n: int) -> list[dict]:
        event.wait(timeout=10)
        return text_round(text)

    return script


def test_a_resume_that_claims_the_id_during_the_teardown_keeps_its_run(monkeypatch, project):
    holder_release, reader_release, harvest_release = (threading.Event() for _ in range(3))
    harvest_entered = threading.Event()
    seen: dict = {}
    first, second = "Also count the TODO lines.", "And name the newest file."

    # A worktree of its own, and a harvest that waits until the test lets it
    # go: the stopped run's teardown is then open while the follow-ups come.
    monkeypatch.setattr(
        "server.agents.runtime._enter_agent_worktree",
        lambda agent_id, session_id, workspace_path: types.SimpleNamespace(
            worktree_path=str(project)
        ),
    )

    async def harvest(session, agent_id, finished):
        harvest_entered.set()
        while not harvest_release.is_set():
            await asyncio.sleep(0.01)
        return ""

    monkeypatch.setattr("server.agents.runtime._harvest_worktree", harvest)
    pumped: list[tuple[str, str]] = []
    real_line = detached._event_line

    def event_line(ev: dict) -> str:
        pumped.append((str(ev.get("agent_id") or ""), str(ev.get("phase") or "")))
        return real_line(ev)

    monkeypatch.setattr(detached, "_event_line", event_line)

    def reader(request: dict, n: int) -> list[dict]:
        if n == 1:
            reader_release.wait(timeout=10)
            return text_round("READER: this run was stopped.")
        return text_round("READER AGAIN: 2 TODO lines, the newest file is notes.md.")

    def send(call_id: str, content: str) -> tuple[str, str, dict]:
        message = {"action": "agent", "to_agent_id": seen["agent_id"], "content": content}
        return (call_id, "SendMessage", message)

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            isolated = {**_background("reader")[2], "isolation": "worktree"}
            return tool_round(("call-reader", "Agent", isolated), _background("holder"))
        if n == 2:
            ids = [json.loads(r)["task_id"] for r in tool_results(request)]
            seen["agent_id"], seen["holder_id"] = ids
            _until(lambda: models.requests["reader"] and models.requests["holder"])
            return tool_round(("stop", "Job", {"action": "stop", "task_id": seen["agent_id"]}))
        if n == 3:
            # The stopped run holds its slot in its harvest; the holder holds
            # the other one.
            assert harvest_entered.wait(timeout=10)
            _until(lambda: agent_registry.get(seen["agent_id"]).status == "killed")
            seen["old_extension"] = budget_extensions._live.get(seen["agent_id"])
            return tool_round(send("msg-1", first))
        if n == 4:
            seen["first_reply"] = json.loads(tool_results(request)[0])
            seen["row_while_waiting"] = registry.get_task(seen["agent_id"])["status"]
            return tool_round(send("msg-2", second))
        if n == 5:
            seen["second_reply"] = json.loads(tool_results(request)[0])
            reader_release.set()
            harvest_release.set()
            holder_release.set()
            wait = {"action": "wait", "task_ids": [seen["agent_id"], seen["holder_id"]]}
            return tool_round(("wait", "Job", wait))
        seen["waited"] = json.loads(tool_results(request)[0])
        return text_round("The reader answered both.")

    models = ModelRouter(
        chat=chat, reader=reader, holder=_released(holder_release, "holder finished.")
    )
    session_id = f"teardown-{uuid.uuid4().hex[:8]}"
    real_start = detached.start_detached_agent

    def start_detached_agent(*args, **kwargs):
        # The server loop, where a Stop from a tool thread runs.
        monkeypatch.setattr(task_events, "_server_loop", asyncio.get_running_loop())
        return real_start(*args, **kwargs)

    monkeypatch.setattr(detached, "start_detached_agent", start_detached_agent)
    run_chat_turn(
        monkeypatch, models, {"question": "Check the notes [chat]", "session_id": session_id}
    )
    agent_id = seen["agent_id"]
    _until(lambda: not detached._running)

    assert seen["first_reply"].get("resumed") is True
    assert not seen["second_reply"].get("resumed"), "the second message started a run of its own"
    assert seen["row_while_waiting"] == "pending"
    # One resumed run, and its first request has both messages, each once:
    # the stopped run's teardown did not empty the inbox.
    assert len(models.requests["reader"]) == 2
    resumed = json.dumps(models.requests["reader"][1]["messages"])
    assert resumed.count(first) == 1 and resumed.count(second) == 1
    # The row and the claim end with the resume's status, not the stopped
    # run's "killed".
    item = next(i for i in seen["waited"]["items"] if i["task_id"] == agent_id)
    assert item["status"] == "completed", item
    for reply in (seen["first_reply"], seen["second_reply"]):
        assert f"{reply['message_id']} from the caller: read in round 1" in item["result_tail"]
    assert registry.get_task(agent_id)["status"] == "completed"
    assert agent_registry.get(agent_id).status == "completed"
    assert journal_mod.load(agent_id, session_id)["meta"]["runs"] == 2
    # The stop of the first run's pump did not stop the resume's pump.
    assert pumped.count((agent_id, "completed")) == 1, pumped


def test_an_ending_run_keeps_a_later_runs_claim_and_grant():
    reg = AgentRegistry()
    first = reg.schedule("a1", "general", "task")
    reg.update_status("a1", "killed", first)
    second = reg.schedule("a1", "general", "follow-up")
    assert first and second and first != second

    # The first run's teardown comes after the resume claimed the id.
    assert reg.unschedule("a1", "killed", first) is False
    reg.update_status("a1", "failed", first)
    assert reg.get("a1").status == "pending"
    assert not reg.owns("a1", first) and reg.owns("a1", second)
    # A run registers with the generation its schedule gave.
    assert reg.register("a1", "general", "follow-up", generation=second).generation == second

    old, new = budget_extensions.new_extension(), budget_extensions.new_extension()
    budget_extensions.register("gen-probe", old)
    budget_extensions.register("gen-probe", new)
    budget_extensions.unregister("gen-probe", old)
    assert budget_extensions._live.get("gen-probe") is new
    budget_extensions.unregister("gen-probe", new)
    assert "gen-probe" not in budget_extensions._live


def _ended_agent(monkeypatch, session_id: str) -> str:
    """An agent of ``session_id`` that ran once and ended, with its record."""
    seen: dict = {}

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(_background("reader"))
        if n == 2:
            seen["agent_id"] = json.loads(tool_results(request)[0])["task_id"]
            return tool_round(("wait", "Job", {"action": "wait", "task_ids": [seen["agent_id"]]}))
        return text_round("The reader reported.")

    models = ModelRouter(chat=chat, reader=[text_round("READER: the status is draft.")])
    run_chat_turn(
        monkeypatch, models, {"question": "Check the notes [chat]", "session_id": session_id}
    )
    _until(lambda: not detached._running)
    return seen["agent_id"]


def test_a_resume_at_the_cap_is_refused_and_keeps_the_inbox(monkeypatch, project):
    from server.agent_tools.spawn import DETACHED_PER_SESSION_CAP, execute_send_message

    session_id = f"resume-cap-{uuid.uuid4().hex[:8]}"
    agent_id = _ended_agent(monkeypatch, session_id)
    for _ in range(DETACHED_PER_SESSION_CAP):
        _row("running", session_id)
    earlier = message_bus.send("main", agent_id, "An earlier note.")
    scheduled: list[str] = []
    monkeypatch.setattr(
        agent_registry,
        "schedule",
        lambda agent_id, *a, **k: scheduled.append(agent_id) or 1,
    )

    reply = json.loads(
        execute_send_message(
            {"action": "agent", "to_agent_id": agent_id, "content": "One more question."},
            session_id,
        )
    )

    assert "cap reached" in reply.get("error", ""), reply
    assert scheduled == []
    assert registry.get_task(agent_id)["status"] == "completed"
    assert [m.message_id for m in message_bus._mailboxes.get(agent_id, [])] == [earlier.message_id]
    message_bus.delete_mailbox(agent_id)


def test_resume_agent_checks_the_cap_itself(monkeypatch, project):
    from server.agent_tools.spawn import DETACHED_PER_SESSION_CAP

    session_id = f"resume-cap-direct-{uuid.uuid4().hex[:8]}"
    agent_id = _ended_agent(monkeypatch, session_id)
    for _ in range(DETACHED_PER_SESSION_CAP):
        _row("pending", session_id)
    try:
        detached.resume_agent(agent_id, "One more question.", session_id=session_id)
    except detached.AdmissionRefused as refused:
        assert "cap reached" in str(refused)
    else:
        raise AssertionError("a resume at the cap was scheduled")
    assert agent_registry.get(agent_id).status == "completed"


@pytest.mark.parametrize("resume", [False, True], ids=["spawn", "resume"])
@pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_a_stop_before_the_first_step_ends_the_job_without_a_model_call(
    monkeypatch, project, resume
):
    from server.tasks.wait import execute_task_wait

    called: list[str] = []

    async def run_agent(task, **kwargs):
        called.append(task)
        raise AssertionError("the model of a job stopped before it started was called")

    session_id = f"prestart-{uuid.uuid4().hex[:8]}"
    ended_id = _ended_agent(monkeypatch, session_id) if resume else None
    monkeypatch.setattr("server.agents.runtime.run_agent", run_agent)

    async def scenario() -> dict:
        if ended_id:
            assert detached.resume_agent(ended_id, "Read again", session_id=session_id)
            task_id = ended_id
        else:
            task_id = detached.start_detached_agent("Check the ledger", session_id=session_id)
        # The same synchronous step: the coroutine never ran.
        assert detached.cancel_task(task_id)
        for _ in range(5):
            await asyncio.sleep(0)
        waited = json.loads(
            await execute_task_wait({"task_ids": [task_id], "timeout_seconds": 1}, session_id)
        )
        return {"task_id": task_id, "waited": waited}

    started = time.monotonic()
    out = asyncio.run(scenario())
    task_id = out["task_id"]

    assert called == []
    assert registry.get_task(task_id)["status"] == "killed"
    assert agent_registry.get(task_id).status == "killed"
    assert task_id not in detached._running
    [item] = out["waited"]["items"]
    assert item["finished"] is True and out["waited"]["timed_out"] is False
    assert time.monotonic() - started < 5
