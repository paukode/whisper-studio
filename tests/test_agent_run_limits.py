"""An agent run's limits, from a real chat turn.

Each test POSTs /api/chat and runs the app's own route, turn loop, tool gate,
Agent handler, agent runtime, task registry and commands. Only the model is
scripted (tests/golden_harness.py ModelRouter). The time cases run on a
simulated clock that a model round or a test moves on; the command the agent
runs is a real process.

- A tool still running at 15 minutes ends the run: the run is cancelled, its
  command is killed, and the open call gets an interrupted result with its
  own id. The reason is ``deadline``.
- A model that calls a tool in every round makes exactly 120 requests: the
  120th has no tools, and the reason is ``round_limit``.
- Agents nest at most 3 levels under the chat.
- A background agent waits as ``pending`` while no slot is free.
"""

from __future__ import annotations

import json
import os
import threading
import time as real_time
import uuid

import pytest

import server.agents.run_clock as run_clock
import server.agents.runtime as runtime_mod
import server.chat.engine.runner as runner_mod
from server.agents import journal as journal_mod
from server.security import permissions
from server.tasks import agents as detached
from server.tasks import registry, shell
from tests.golden_harness import (
    ModelRouter,
    offered_tools,
    run_chat_turn,
    text_round,
    tool_results,
    tool_round,
)

START = 50_000.0


class _Clock:
    now = START

    @staticmethod
    def monotonic() -> float:
        return _Clock.now

    def __getattr__(self, name):
        return getattr(real_time, name)


def _minutes() -> float:
    return (_Clock.now - START) / 60


@pytest.fixture
def app_dirs(tmp_path, monkeypatch):
    """A connected project folder, the registry and session storage in tmp,
    the simulated clock, and the run limits as Settings has them."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("# Northwind Bank exporter\n")
    for target in (
        "server.workspace.get_workspace_path",
        "server.workspace.state.get_workspace_path",
        "server.workspace.executors.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(project))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "tasks.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / "perm" / "p.json"))
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    _Clock.now = START
    for module in (runner_mod, runtime_mod):
        monkeypatch.setattr(module, "time", _Clock())
    # The watchdog reads the simulated clock often, so a cut lands at once.
    monkeypatch.setattr(run_clock, "POLL_S", 0.02)
    from server.approval.bootstrap import register_defaults

    register_defaults()
    return project


def _turn(monkeypatch, models: ModelRouter) -> str:
    session_id = f"limits-{uuid.uuid4().hex[:8]}"
    run_chat_turn(
        monkeypatch,
        models,
        {"question": "Check the project [chat]", "session_id": session_id},
    )
    return session_id


def _agent(marker: str, **extra) -> tuple[str, str, dict]:
    brief = {"task": f"Look at the project [{marker}]", "report": "What you found", **extra}
    return (f"call-{marker}", "Agent", brief)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_command_still_running_at_15_minutes_ends_the_run_with_a_paired_result(
    monkeypatch, app_dirs
):
    flag = app_dirs / "started"
    pid_file = app_dirs / "sleep.pid"

    def worker(request: dict, n: int) -> list[dict]:
        # The agent read for 14 minutes, then starts a command that blocks.
        _Clock.now = START + 14 * 60
        command = f"echo $$ > {pid_file} && touch {flag} && sleep 30"
        return tool_round(("bash-1", "Bash", {"command": command, "description": "Wait"}))

    def move_the_clock_past_the_limit() -> None:
        # The command runs: the minute it needs takes the run past 15 minutes.
        for _ in range(500):
            if flag.exists():
                _Clock.now = START + 15 * 60 + 1
                return
            real_time.sleep(0.01)

    models = ModelRouter(
        chat=[tool_round(_agent("worker")), text_round("The worker ran out of time.")],
        worker=worker,
    )
    ticker = threading.Thread(target=move_the_clock_past_the_limit, daemon=True)
    ticker.start()
    started = real_time.monotonic()

    session_id = _turn(monkeypatch, models)

    took = real_time.monotonic() - started
    ticker.join(timeout=1)
    [result] = [json.loads(r) for r in tool_results(models.requests["chat"][-1])]
    assert (result["status"], result["stop_reason"]) == ("killed", "deadline"), result
    assert result["output"].startswith("[Agent stopped - reached time limit]")
    assert "Tools used: Bash x1" in result["output"]
    # The run did not wait for the command: sleep 30 was cut, and killed.
    assert took < 20, took
    pid = int(pid_file.read_text().strip())
    for _ in range(100):
        if not _pid_alive(pid):
            break
        real_time.sleep(0.05)
    assert not _pid_alive(pid), "the command outlived its run"
    # One model request: the cut run never got a report round.
    assert len(models.requests["worker"]) == 1
    # The stored conversation pairs the open call with an interrupted result
    # under its own id, so a resume can send it as it is.
    record = journal_mod.load(result["agent_id"], session_id)
    *_, call_msg, result_msg = record["messages"]
    [call] = [b for b in call_msg["content"] if b["type"] == "tool_use"]
    [paired] = result_msg["content"]
    assert paired["tool_use_id"] == call["id"] == "bash-1"
    assert paired["content"].startswith("Interrupted: the run reached its time limit")
    assert record["meta"]["status"] == "killed"
    assert record["meta"]["stop_reason"] == "deadline"
    assert record["meta"]["run_id"] == result["run_id"]
    row = registry.get_task(result["agent_id"])
    assert row["status"] == "killed"


def test_a_model_that_always_calls_a_tool_makes_exactly_120_requests(monkeypatch, app_dirs):
    (app_dirs / "notes.md").write_text("".join(f"line {i}\n" for i in range(200)))

    def busy(request: dict, n: int) -> list[dict]:
        if "tools" not in request:
            return text_round("FINDINGS: I read 119 lines and ran out of rounds.")
        return tool_round((f"r{n}", "Read", {"path": "notes.md", "offset": n, "limit": 1}))

    models = ModelRouter(
        chat=[tool_round(_agent("busy")), text_round("The reader stopped.")],
        busy=busy,
    )

    _turn(monkeypatch, models)

    [result] = [json.loads(r) for r in tool_results(models.requests["chat"][-1])]
    assert (result["status"], result["stop_reason"]) == ("killed", "round_limit"), result
    assert result["output"].startswith("[Agent stopped - reached the round limit (120)]")
    requests = models.requests["busy"]
    # There is no request 121: the 120th is the report round, without tools.
    assert len(requests) == 120
    assert all("tools" in r for r in requests[:119])
    assert "tools" not in requests[119]
    assert "FINDINGS: I read 119 lines" in result["output"]


def test_agents_nest_at_most_three_levels(monkeypatch, app_dirs):
    def level(marker: str, child: str | None):
        def script(request: dict, n: int) -> list[dict]:
            if n == 1 and child:
                return tool_round(_agent(child))
            if n == 1:
                # The third level calls Agent anyway: it is not offered, and
                # the gate refuses it.
                return tool_round(_agent("l4"))
            return text_round(f"{marker} done: {tool_results(request)[0][:200]}")

        return script

    models = ModelRouter(
        chat=[tool_round(_agent("l1")), text_round("Three levels ran.")],
        l1=level("l1", "l2"),
        l2=level("l2", "l3"),
        l3=level("l3", None),
        l4=[],
    )

    _turn(monkeypatch, models)

    for marker in ("l1", "l2"):
        assert "Agent" in offered_tools(models.requests[marker][0]), marker
    assert "Agent" not in offered_tools(models.requests["l3"][0])
    refused = tool_results(models.requests["l3"][1])[0]
    assert refused.startswith("[Refused] This call did not run. 'Agent' is not one of"), refused
    assert models.requests["l4"] == [], "no fourth level started"
    [result] = [json.loads(r) for r in tool_results(models.requests["chat"][-1])]
    assert result["status"] == "completed"


def test_as_many_background_agents_run_as_the_agent_tool_says(monkeypatch, app_dirs):
    """The model plans parallel work from the Agent tool's text, so the number
    of background agents it says run at a time is the number that do: one
    more waits as pending until a slot frees."""
    import re

    from server.agent_tools.schemas import SPAWN_AGENT_TOOL

    stated = re.search(
        r"The app runs (\d+) background agents at a time", SPAWN_AGENT_TOOL["description"]
    )
    assert stated, "the Agent tool says how many background agents run at a time"
    slots = int(stated.group(1))
    assert slots == detached.DETACHED_CONCURRENCY
    monkeypatch.setattr(detached, "_sem", None)
    markers = [f"bg-{i}" for i in range(slots + 1)]
    release = threading.Event()
    seen: dict = {}

    def slow(marker: str):
        def script(request: dict, n: int) -> list[dict]:
            release.wait(timeout=10)
            return text_round(f"{marker} finished.")

        return script

    def chat(request: dict, n: int) -> list[dict]:
        if n == 1:
            return tool_round(*(_agent(m, background=True, name=m) for m in markers))
        if n == 2:
            ids = [json.loads(r)["task_id"] for r in tool_results(request)]
            # The first ones hold every slot in their model call.
            for _ in range(500):
                if sum(len(models.requests[m]) for m in markers) == slots:
                    break
                real_time.sleep(0.01)
            seen["while_full"] = sorted(registry.get_task(i)["status"] for i in ids)
            release.set()
            return tool_round(("w", "Job", {"action": "wait", "task_ids": ids}))
        seen["after"] = tool_results(request)[0]
        return text_round("All of them reported.")

    models = ModelRouter(chat=chat, **{m: slow(m) for m in markers})

    session_id = _turn(monkeypatch, models)

    assert seen["while_full"] == ["pending"] + ["running"] * slots
    for m in markers:
        assert f"{m} finished." in seen["after"]
    rows = registry.list_tasks(session_id=session_id, kind="agent")
    assert sorted(r["status"] for r in rows) == ["completed"] * len(markers)


def test_an_answer_that_crosses_the_soft_time_limit_is_a_finished_run(monkeypatch, app_dirs):
    """The run ends with the reason the engine acted on. An answer that the
    model gave by itself is complete, also when the round that wrote it
    crossed 90% of the time: no limit forced that round."""

    (app_dirs / "notes.md").write_text("line 1\n")

    def steady(request: dict, n: int) -> list[dict]:
        assert "tools" in request, "no limit forced this round"
        if n == 1:
            _Clock.now = START + 13 * 60
            return tool_round(("r1", "Read", {"path": "notes.md"}))
        # This round starts before the soft limit (13.5 minutes) and ends
        # after it, inside the 15 minutes.
        _Clock.now = START + 14 * 60
        return text_round("FINDINGS: the exporter writes one file per account.")

    models = ModelRouter(
        chat=[tool_round(_agent("steady")), text_round("The agent finished.")],
        steady=steady,
    )

    session_id = _turn(monkeypatch, models)

    [result] = [json.loads(r) for r in tool_results(models.requests["chat"][-1])]
    assert (result["status"], result["stop_reason"]) == ("completed", "completed"), result
    assert result["output"].startswith("FINDINGS: the exporter writes one file per account.")
    record = journal_mod.load(result["agent_id"], session_id)
    assert record["meta"]["stop_reason"] == "completed"
    assert registry.get_task(result["agent_id"])["status"] == "completed"


def test_a_round_that_the_soft_time_limit_forces_is_a_deadline_stop(monkeypatch, app_dirs):
    (app_dirs / "notes.md").write_text("line 1\n")

    def slow(request: dict, n: int) -> list[dict]:
        if n == 1:
            # The read takes the run past the soft limit: the next round is
            # the forced report round.
            _Clock.now = START + 14 * 60
            return tool_round(("r1", "Read", {"path": "notes.md"}))
        return text_round("FINDINGS: I read one file before the time ended.")

    models = ModelRouter(
        chat=[tool_round(_agent("slow")), text_round("The agent ran out of time.")],
        slow=slow,
    )

    _turn(monkeypatch, models)

    [result] = [json.loads(r) for r in tool_results(models.requests["chat"][-1])]
    assert (result["status"], result["stop_reason"]) == ("killed", "deadline"), result
    assert len(models.requests["slow"]) == 2
    assert "FINDINGS: I read one file" in result["output"]
