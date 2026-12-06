"""One mapping from why an agent run ended to the status each side reads.

A run sets only its stop reason. The job (the row, the journal, Job.status)
reads its status from server.agents.outcome.run_status. A workflow script
reads the status of an ``agent()`` call from
server.workflows.agent_adapter.agent_status. The two are not the same word
for a limit stop: the job is ``killed`` and the script reads ``incomplete``.

The reference (docs/arch-ultracode.html, the table ``agent-status-map``)
publishes the mapping, and this file holds the table to the code.
"""

import asyncio
import os
import re

import pytest

from server.agents.outcome import END_STATES, LIMIT_REASONS, STOP_REASONS, run_status
from server.agents.run_result import AgentResult
from server.workflows.agent_adapter import agent_status, run_workflow_agent

DOC = os.path.join(os.path.dirname(os.path.dirname(__file__)), "docs", "arch-ultracode.html")
_ROW = re.compile(
    r"<tr><td><code>(\w+)</code></td><td><code>(\w+)</code></td><td><code>(\w+)</code></td></tr>"
)


def _result(stop_reason: str) -> AgentResult:
    return AgentResult(
        agent_id="a1b2c3",
        agent_type="general",
        output="The ledger has 4 rows.",
        stop_reason=stop_reason,
        notes="[worktree] kept at ledger-fix",
    )


def _published() -> dict[str, tuple[str, str]]:
    """stop_reason -> (job status, script status), as the reference prints it."""
    with open(DOC, encoding="utf-8") as f:
        page = f.read()
    table = page.split('id="agent-status-map"', 1)[1].split("</table>", 1)[0]
    return {reason: (job, script) for reason, job, script in _ROW.findall(table)}


@pytest.mark.parametrize("stop_reason", STOP_REASONS)
def test_the_job_and_the_script_read_one_stop_reason_each_in_its_own_word(stop_reason):
    result = _result(stop_reason)
    job, script = result.status, agent_status(result)

    assert job == run_status(stop_reason) and job in END_STATES
    if stop_reason in LIMIT_REASONS:
        # A limit stop: the job ended early, and the script must not take the
        # partial work for a finished result.
        assert (job, script) == ("killed", "incomplete")
    else:
        # Every other end reads the same on both sides: a cancel is killed
        # for the script too.
        assert script == job
    assert (script == "completed") is (stop_reason == "completed")


@pytest.mark.parametrize("stop_reason", STOP_REASONS)
def test_an_agent_call_of_a_script_carries_the_mapped_status_and_the_reason(
    monkeypatch, stop_reason
):
    async def fake_run_agent(prompt, **kwargs):
        return _result(stop_reason)

    monkeypatch.setattr("server.agents.runtime.run_agent", fake_run_agent)

    answer = asyncio.run(
        run_workflow_agent(
            "Count the ledger rows.",
            {"label": "count"},
            session_id="s-map",
            default_model_id="test-model",
            effort_label=None,
            workspace_path=None,
            run_id="wf-map",
            depth=1,
        )
    )

    assert answer["status"] == agent_status(_result(stop_reason))
    assert answer["stop_reason"] == stop_reason
    assert answer["stopped_early"] is (stop_reason in LIMIT_REASONS)
    # The report and the runtime's notes stay apart.
    assert answer["text"] == "The ledger has 4 rows."
    assert answer["notes"] == "[worktree] kept at ledger-fix"


def test_the_reference_publishes_the_mapping_the_code_has():
    published = _published()
    assert set(published) == set(STOP_REASONS)
    for stop_reason, (job, script) in published.items():
        result = _result(stop_reason)
        assert (job, script) == (result.status, agent_status(result)), stop_reason


def test_the_reference_does_not_say_that_a_limit_stop_is_a_completed_job():
    with open(DOC, encoding="utf-8") as f:
        flat = " ".join(f.read().split())
    assert "keeps <code>status: 'completed'</code> for an agent that a limit stopped" not in flat
