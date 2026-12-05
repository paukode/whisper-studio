"""How an agent run ended, in one vocabulary (server/agents/outcome.py).

The stop reason is the only outcome a run sets; its status follows from it,
so the result, the journal, the task row and its event can never disagree.
A limit stop used to read "completed" in the task list while the live card
said "turn limit". A job is pending, running, completed, failed or killed.
"""

from __future__ import annotations

import pytest

from server.agents import journal as journal_mod
from server.agents.outcome import LIMIT_REASONS, STOP_REASONS, run_status
from server.agents.runtime import AgentResult
from server.tasks import registry


@pytest.mark.parametrize("reason", STOP_REASONS)
def test_every_stop_reason_has_one_status(reason):
    result = AgentResult(agent_id="a", agent_type="general", output="", stop_reason=reason)
    assert result.status == run_status(reason)
    assert result.stopped_early is (reason in LIMIT_REASONS)
    # Partial work is never reported as finished.
    assert (result.status == "completed") is (reason == "completed")


def test_an_unknown_reason_never_reads_as_finished():
    assert run_status("something new") == "failed"
    assert run_status(None) == "failed"


@pytest.mark.parametrize(
    ("reason", "status", "event"),
    [
        ("completed", "completed", "task_completed"),
        ("round_limit", "killed", "task_killed"),
        ("deadline", "killed", "task_killed"),
        ("cancelled", "killed", "task_killed"),
        ("failed", "failed", "task_failed"),
    ],
)
def test_the_journal_row_and_event_follow_the_stop_reason(monkeypatch, reason, status, event):
    emitted = []
    monkeypatch.setattr(
        "server.tasks.events.emit_task_event",
        lambda session_id, name, row: emitted.append((name, row["status"])),
    )
    j = journal_mod.AgentJournal.open(
        f"outcome-{reason}", session_id="s-outcome", task="t", agent_type="general", model="m"
    )
    j.finish(stop_reason=reason, report="r", turns_used=3)

    meta = journal_mod.load(f"outcome-{reason}", "s-outcome")["meta"]
    assert (meta["status"], meta["stop_reason"]) == (status, reason)
    assert registry.get_task(f"outcome-{reason}")["status"] == status
    assert emitted[-1] == (event, status)


def test_the_status_of_a_record_follows_its_reason():
    # A status that disagrees with the reason reads as the reason says.
    row = journal_mod.record_outcome(
        {"status": "completed", "stop_reason": "round_limit", "rounds": 9}
    )
    assert row == {"status": "killed", "stop_reason": "round_limit", "turns_used": 9}
    # No reason at all: the run was cut off by a cancel.
    assert journal_mod.record_outcome({})["status"] == "killed"


def test_a_resumed_row_is_owned_by_this_process(monkeypatch):
    tid = registry.create_task("agent", session_id="s-own", title="t", task_id="own-1")
    registry.finish_task(tid, status="killed")
    with registry._get_conn() as conn:
        conn.execute("UPDATE agent_tasks SET owner_pid=1 WHERE task_id=?", (tid,))
    monkeypatch.setattr(registry.os, "getpid", lambda: 4242)

    registry.ensure_running_task(tid, kind="agent", session_id="s-own", title="t")

    row = registry.get_task(tid)
    assert row["status"] == "running"
    assert row["owner_pid"] == 4242
