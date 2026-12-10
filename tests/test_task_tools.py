"""Model-facing background-task tools: status, output, cancel."""

import json
import time

import pytest

from server.executors import EXECUTOR_META
from server.tasks import registry, shell
from server.tasks.tools import (
    BACKGROUND_TASK_TOOL_NAMES,
    execute_background_task_tool,
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(registry, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setattr(shell, "OUTPUT_DIR", str(tmp_path / "background_output"))
    yield


def test_task_status_lists_session_and_running_elsewhere():
    mine = registry.create_task("shell", session_id="s1", title="one")
    theirs = registry.create_task("agent", session_id="s2", title="two")
    done = registry.create_task("shell", session_id="s2", title="three")
    registry.finish_task(done, status="completed", exit_code=0)

    out = json.loads(execute_background_task_tool("Job.status", {}, "s1"))
    assert [t["task_id"] for t in out["session_tasks"]] == [mine]
    assert [t["task_id"] for t in out["running_elsewhere"]] == [theirs]


def test_task_status_specific_id_and_unknown():
    tid = registry.create_task("shell", session_id="s1", title="x", command="echo x")
    registry.finish_task(tid, status="failed", exit_code=2, result_text="boom")
    out = json.loads(execute_background_task_tool("Job.status", {"task_id": tid}, "s1"))
    assert out["status"] == "failed"
    assert out["exit_code"] == 2
    assert out["result_tail"] == "boom"
    msg = execute_background_task_tool("Job.status", {"task_id": "nope"}, "s1")
    assert "No background task" in msg


def test_task_output_tails_the_file(tmp_path):
    out_file = tmp_path / "o.txt"
    out_file.write_text("".join(f"line{i}\n" for i in range(300)))
    tid = registry.create_task("shell", session_id="s1", title="t", output_path=str(out_file))
    text = execute_background_task_tool("Job.output", {"task_id": tid, "tail_lines": 5}, "s1")
    assert "line299" in text
    assert "line294" not in text.split("]\n", 1)[1].splitlines()[0]
    assert text.count("line") == 5


def test_task_output_falls_back_to_result_text():
    tid = registry.create_task("agent", session_id="s1", title="a")
    registry.finish_task(tid, status="completed", result_text="final answer")
    text = execute_background_task_tool("Job.output", {"task_id": tid}, "s1")
    assert "final answer" in text


def test_task_cancel_stops_running_shell(tmp_path):
    info = shell.start_shell_task("sleep 30", cwd=str(tmp_path), session_id="s1")
    time.sleep(0.2)
    msg = execute_background_task_tool("Job.stop", {"task_id": info["task_id"]}, "s1")
    assert "Stop signal sent" in msg
    deadline = time.time() + 3
    while time.time() < deadline and registry.get_task(info["task_id"])["status"] == "running":
        time.sleep(0.05)
    assert registry.get_task(info["task_id"])["status"] == "killed"


def test_task_cancel_rejects_finished():
    tid = registry.create_task("shell", session_id="s1", title="t")
    registry.finish_task(tid, status="completed", exit_code=0)
    msg = execute_background_task_tool("Job.stop", {"task_id": tid}, "s1")
    assert "not running" in msg


def test_read_only_metadata_keeps_status_output_strips_cancel():
    """Agents' read_only filter must keep status/output and strip cancel."""
    assert EXECUTOR_META["Job.status"]["read_only"] is True
    assert EXECUTOR_META["Job.output"]["read_only"] is True
    assert EXECUTOR_META["Job.stop"]["read_only"] is False
    assert {"Job.status", "Job.output", "Job.stop"} <= BACKGROUND_TASK_TOOL_NAMES


def test_task_output_and_cancel_enforce_session_ownership(tmp_path):
    out = tmp_path / "o.txt"
    out.write_text("secret output\n")
    tid = registry.create_task("shell", session_id="owner-s", title="t", output_path=str(out))
    denied = execute_background_task_tool("Job.output", {"task_id": tid}, "intruder-s")
    assert "belongs to another session" in denied
    denied = execute_background_task_tool("Job.stop", {"task_id": tid}, "intruder-s")
    assert "belongs to another session" in denied
    # The owner still passes.
    ok = execute_background_task_tool("Job.output", {"task_id": tid}, "owner-s")
    assert "secret output" in ok


def _cancel_on_worker(monkeypatch, task_id, session_id):
    """Run Job.stop the way tool_router does: on a worker thread, with
    the server loop running."""
    import asyncio

    from server.tasks import events

    async def main():
        monkeypatch.setattr(events, "_server_loop", asyncio.get_running_loop())
        return await asyncio.to_thread(
            execute_background_task_tool, "Job.stop", {"task_id": task_id}, session_id
        )

    return asyncio.run(main())


def test_task_cancel_stops_a_running_workflow(monkeypatch):
    stopped = []

    async def fake_stop_run(run_id):
        stopped.append(run_id)
        return True

    monkeypatch.setattr("server.workflows.manager.stop_run", fake_stop_run)
    tid = registry.create_task("workflow", session_id="s1", title="wf", meta={"run_id": "r1"})
    msg = _cancel_on_worker(monkeypatch, tid, "s1")
    assert stopped == ["r1"]
    assert "Stop signal sent" in msg


# ── a finished agent's output is its report, of its own run ──


def _finished_agent(tmp_path, monkeypatch, report: str, agent_id: str = "ag-out") -> str:
    from server.agents import journal

    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    j = journal.AgentJournal.open(
        agent_id, session_id="s1", task="look", agent_type="general", model="m", run_id="run-1"
    )
    j.event("text", text="working on it")
    j.finish(stop_reason="completed", report=report, turns_used=2)
    return agent_id


def _long_report(last: str) -> str:
    body = "\n".join(f"Finding {i}: the module reads its config once." for i in range(200))
    return f"FINDINGS:\n{body}\n{last}"


def test_a_finished_agent_gives_its_whole_report_then_its_trail(tmp_path, monkeypatch):
    report = _long_report("ONE LINE: the unique closing sentence.")
    assert len(report) > 6000
    tid = _finished_agent(tmp_path, monkeypatch, report)

    text = execute_background_task_tool("Job.output", {"task_id": tid}, "s1")

    assert report in text
    # The progress log follows the report, for a salvage report's trail.
    assert text.index("ONE LINE: the unique closing sentence.") < text.index('"phase": "finished"')


def test_job_output_and_agent_feed_keep_the_reports_original_newlines(tmp_path, monkeypatch):
    from server.agents import journal

    report = "\n" + "a" * 5981 + "\r\nVERDICT: PASS\r\n"
    tid = _finished_agent(tmp_path, monkeypatch, report)

    text = execute_background_task_tool("Job.output", {"task_id": tid}, "s1")

    assert text.partition("\n")[2].partition("\n\n[Progress log")[0] == report
    assert journal.load_feed(tid)["report"] == report


def test_a_running_agent_gives_its_progress_log(tmp_path, monkeypatch):
    from server.agents import journal

    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    j = journal.AgentJournal.open(
        "ag-run", session_id="s1", task="look", agent_type="general", model="m", run_id="run-1"
    )
    j.event("text", text="still reading files")
    text = execute_background_task_tool("Job.output", {"task_id": "ag-run"}, "s1")
    assert "still reading files" in text and "[Progress log" not in text


def test_a_stopped_resume_never_gives_the_previous_runs_report(tmp_path, monkeypatch):
    from server.tasks import agents as task_agents

    tid = _finished_agent(tmp_path, monkeypatch, "FINDINGS: the old run's answer.")
    rec_dir = registry.get_task(tid)["meta"]["journal_dir"]
    # A resume puts the row back with no run id until its record opens
    # (server/tasks/agents.py resume_agent), and is stopped while it waits.
    registry.ensure_active_task(
        tid,
        kind="agent",
        session_id="s1",
        title="look",
        output_path=f"{rec_dir}/events.jsonl",
        meta={"agent_type": "general", "journal_dir": rec_dir},
        pending=True,
    )
    assert task_agents._journal_record(tid, "s1") == ""
    registry.finish_task(tid, status="killed", result_text="[Stopped by user]")

    text = execute_background_task_tool("Job.output", {"task_id": tid}, "s1")
    assert "the old run's answer" not in text
    assert "[Stopped by user]" in text


def test_a_cancelled_run_keeps_the_salvage_report_of_its_own_run(tmp_path, monkeypatch):
    from server.tasks import agents as task_agents

    tid = _finished_agent(tmp_path, monkeypatch, _long_report("ISSUES: 0"))
    rec = task_agents._journal_record(tid, "s1")
    assert rec.startswith("FINDINGS:") and rec.splitlines()[-1] == "ISSUES: 0"
    assert len(rec) <= 6000
