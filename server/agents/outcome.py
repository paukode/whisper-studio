"""How a job or an agent run ended, in ONE vocabulary.

Every place that records or reports a run reads it from here: AgentResult,
the journal, the agent_tasks row and its task event, the live phase events,
and the text the parent model reads.

A job (an agent, a shell command, a workflow) is in one of five states:

- ``pending``: it waits for a slot and has not started.
- ``running``: it works.
- ``completed``: it finished its work.
- ``killed``: it ended before it finished, at a limit or by a cancel. Its
  output is partial: memory does not count the run as done, and a worktree
  is kept, not applied.
- ``failed``: an error ended it.

``stop_reason`` names why a run ended and is the only thing a run sets.
``run_status`` derives the end state from it, so the two can never disagree.
"""

from __future__ import annotations

from typing import Literal

JOB_STATES = ("pending", "running", "completed", "failed", "killed")
# A job that has not ended: it waits for a slot or it works.
ACTIVE_STATES = ("pending", "running")
END_STATES = ("completed", "failed", "killed")

RunStatus = Literal["completed", "killed", "failed"]

# A limit reason means the run's budget ran out before it finished.
LIMIT_REASONS = ("round_limit", "deadline", "cost_cap", "refused_calls")
STOP_REASONS = ("completed", *LIMIT_REASONS, "cancelled", "failed")

# The task event a finished row emits (server/tasks/events.py).
TASK_EVENTS: dict[RunStatus, str] = {
    "completed": "task_completed",
    "killed": "task_killed",
    "failed": "task_failed",
}


def is_active(status: str | None) -> bool:
    """Whether a job in ``status`` has not ended. Job wait, Stop and the
    admission of a new background agent all read this, so they agree about a
    pending job: a wait holds for it, a Stop cancels it, and it counts to the
    session's cap."""
    return status in ACTIVE_STATES


def run_status(stop_reason: str | None) -> RunStatus:
    """The end state of a run that ended for ``stop_reason``. An unknown or
    missing reason counts as a failure: a run never reads as finished by
    accident."""
    if stop_reason == "completed":
        return "completed"
    if stop_reason in LIMIT_REASONS or stop_reason == "cancelled":
        return "killed"
    return "failed"


def hit_limit(stop_reason: str | None) -> bool:
    """Whether a limit (rounds, time, cost, refused calls) ended the run."""
    return stop_reason in LIMIT_REASONS


def known_reason(stop_reason: str | None) -> str:
    """``stop_reason`` when it is one of STOP_REASONS, else ``failed``."""
    return stop_reason if stop_reason in STOP_REASONS else "failed"
