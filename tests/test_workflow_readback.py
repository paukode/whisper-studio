"""What the model reads back of a workflow run is bounded.

A field run returned 428,705 characters from one Workflow.status call: the
journal tail it carried holds the full text of every agent. A tool script
that called it in slices then saved the same text five times. Job.output on
the run's task gave the opposite: an excerpt of the return value cut at 4,000
characters, with no way to read the rest.

The contract (server/workflows/readback.py):

- a status answer holds the run's state, one line per agent and the run's
  return value, and it stays within the cap of an ordinary tool result
  whatever the agents wrote;
- a return value over the inline limit is saved to the session's tool
  results one time, and every later read names the same file;
- Workflow.wait and Job.output on the run's task give the return value by
  the same path.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from server.chat import result_store
from server.tasks import registry
from server.tasks.tools import execute_background_task_tool
from server.workflows import journal as jnl
from server.workflows import manager, readback, tools

SID = "chat-readback-0001"
# A marker deep inside every agent's text: an answer that holds it carries
# an agent's transcript.
DEEP = "DEEP-IN-THE-TRANSCRIPT"


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    return tmp_path / "data"


def _agent_text(n: int) -> str:
    body = "\n".join(f"finding {n}.{i}: " + "x" * 200 for i in range(150))
    return f"Agent {n} checked the billing module.\n{body}\n{DEEP}\n{body}"


def _seed_run(run_id: str, result, *, agents: int = 6, status: str = "done") -> None:
    """A stored run with ``agents`` finished agent calls and a return value."""
    with manager._conn() as conn:
        manager._ensure_table(conn)
        conn.execute(
            "INSERT INTO workflow_runs (run_id, name, session_id, status, agents_spawned, "
            "result_json, started_at) VALUES (?,?,?,?,?,?,?)",
            (run_id, "billing-review", SID, status, agents, json.dumps(result), manager._now()),
        )
    journal = jnl.Journal(run_id)
    for n in range(agents):
        stopped = n == 1
        journal.agent_call(
            {
                "seq": n,
                "label": f"review-{n}",
                "status": "incomplete" if stopped else "completed",
                "stop_reason": "round_limit" if stopped else "completed",
                "text": _agent_text(n),
                "output": {"notes": _agent_text(n)},
                "agent_id": f"agent{n:04d}",
            }
        )
    journal.done(result)


def _status(run_id: str) -> tuple[str, dict]:
    raw = tools.execute_workflow_status({"run_id": run_id}, SID)
    return raw, json.loads(raw)


def _saved_files() -> list[str]:
    folder = result_store.session_folder(SID)
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def test_a_status_answer_is_bounded_and_carries_no_agent_transcript():
    _seed_run("run-small", {"verdict": "two defects", "defects": ["rounding", "currency"]})

    raw, view = _status("run-small")

    assert len(raw) <= result_store.cap_for("Workflow.status")
    assert DEEP not in raw
    assert view["status"] == "done"
    # The return value is small: the answer holds it as it is, and no file.
    assert view["result"] == {"verdict": "two defects", "defects": ["rounding", "currency"]}
    assert _saved_files() == []


def test_a_status_answer_has_one_line_for_each_agent():
    _seed_run("run-lines", "ok", agents=4)

    _, view = _status("run-lines")

    lines = view["agents"]
    assert len(lines) == 4
    for n, line in enumerate(lines):
        assert "\n" not in line
        assert f"review-{n}" in line and f"agent{n:04d}" in line
        assert f"Agent {n} checked the billing module." in line
    # The agent a limit stopped says so on its line, and the answer says what
    # that means for its result.
    assert "incomplete" in lines[1] and "round_limit" in lines[1]
    assert not any("incomplete" in line for i, line in enumerate(lines) if i != 1)
    assert "partial" in view["incomplete_note"]


def test_a_run_with_many_agents_keeps_its_answer_within_the_cap():
    _seed_run("run-wide", "ok", agents=readback.AGENT_LINES + 40)

    raw, view = _status("run-wide")

    assert len(raw) <= result_store.cap_for("Workflow.status")
    assert len(view["agents"]) == readback.AGENT_LINES
    assert view["agents_not_listed"] == 40
    # Every agent is still counted by its state.
    assert sum(view["agent_states"].values()) == readback.AGENT_LINES + 40


def test_a_large_return_value_is_saved_one_time_and_read_from_one_file():
    big = {"reports": [_agent_text(n) for n in range(5)]}
    _seed_run("run-big", big)

    raw, view = _status("run-big")

    assert len(raw) <= result_store.cap_for("Workflow.status")
    block = view["result"]
    assert isinstance(block, str) and block.startswith(result_store.SAVED_PREFIX)
    (name,) = _saved_files()
    path = os.path.join(result_store.session_folder(SID), name)
    assert path in block
    with open(path, encoding="utf-8") as f:
        assert json.loads(f.read()) == big

    # A second status call, a wait and the task's output name the same file.
    _status("run-big")
    waited = json.loads(asyncio.run(tools.execute_workflow_wait({"run_ids": ["run-big"]}, SID)))
    assert path in waited["items"][0]["result"]
    assert _saved_files() == [name]


def test_the_output_of_a_workflow_task_is_its_return_value():
    long_report = "Summary of the review.\n" + "\n".join(
        f"defect {i}: the total is wrong for order {i}" for i in range(400)
    )
    assert readback.RETURN_VALUE_CAP > len(long_report) > 4000
    _seed_run("run-out", long_report)
    tid = registry.create_task(
        "workflow", session_id=SID, title="Workflow: billing-review", meta={"run_id": "run-out"}
    )
    run = manager.get_run("run-out")
    registry.finish_task(
        tid, status="completed", result_text=manager._task_result_text("done", run)
    )

    out = execute_background_task_tool("Job.output", {"task_id": tid}, SID)

    # The whole value, not the excerpt the task list shows.
    assert long_report in out
    assert "defect 399" in out


def test_the_output_of_a_workflow_task_saves_a_large_value_to_the_same_file():
    big = [_agent_text(n) for n in range(5)]
    _seed_run("run-out-big", big)
    tid = registry.create_task(
        "workflow", session_id=SID, title="Workflow: billing-review", meta={"run_id": "run-out-big"}
    )
    registry.finish_task(tid, status="completed", result_text="Workflow done: 5 agent(s)")

    out = execute_background_task_tool("Job.output", {"task_id": tid}, SID)
    _, view = _status("run-out-big")

    (name,) = _saved_files()
    path = os.path.join(result_store.session_folder(SID), name)
    assert path in out and path in view["result"]
    assert len(out) <= result_store.cap_for("Job.output")
    assert DEEP not in out
