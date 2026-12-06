"""The backend log says what decides a gated call: the permission mode.

A field log showed ``session_approvals={'write': 'ask', 'delete': 'ask',
'cli': 'ask'}`` for every tool round of a chat in Bypass permissions, where
nothing asks and the map is never read. The line named a rule that did not
apply, and never the one that did.

So the lines name the mode, and the chat's "for all" answers only in a mode
that reads them (server.security.permissions.resolve_static_decision allows
in bypassPermissions before it reads them).
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from server import tool_executor as te
from server.approval import registry
from server.approval.markers import approval_request
from server.approval.spec import ApprovalOutcome, ApprovalSpec
from server.security.permissions import MODE_ACCEPT_EDITS, MODE_BYPASS, MODE_DEFAULT
from tests.test_ask_user_pause_resume import _State

ANSWERS = {"write": "ask", "delete": "ask", "log-lines": "allow"}
ACTION = "test_log_lines_write"


@pytest.fixture
def gated_call():
    """A tool call whose result is an approval request of category log-lines."""

    async def run(payload):
        return ApprovalOutcome(ok=True, output="Wrote notes.md.")

    registry.register(
        ACTION, ApprovalSpec(category="log-lines", preview="diff", summary="w", executor=run)
    )
    payload = json.dumps({"action": ACTION, "path": "notes.md", "content": "x\n"})
    return _State("toolu_log", "Write.replace", approval_request(payload))


def _lines(caplog, state, mode: str) -> list[str]:
    """The approval lines one tool round logs in ``mode``."""
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="whisper-studio"):
        asyncio.run(
            te.process_tool_results(
                [state],
                session_approvals=dict(ANSWERS),
                config={},
                model_id="test-model",
                recent_messages=[],
                mode=mode,
            )
        )
    return [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith(("process_tool_results:", "approval: action="))
    ]


def test_bypass_lines_name_the_mode_and_no_answer_map(caplog, gated_call):
    lines = _lines(caplog, gated_call, MODE_BYPASS)

    assert len(lines) == 2
    for line in lines:
        assert f"mode={MODE_BYPASS}" in line
        assert "session_approvals" not in line
        assert "'ask'" not in line


@pytest.mark.parametrize("mode", [MODE_DEFAULT, MODE_ACCEPT_EDITS])
def test_a_mode_that_reads_the_answers_logs_them_with_the_mode(caplog, gated_call, mode):
    lines = _lines(caplog, gated_call, mode)

    assert len(lines) == 2
    for line in lines:
        assert f"mode={mode}" in line
        assert f"session_approvals={ANSWERS}" in line
