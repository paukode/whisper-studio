"""Checks on the final report of an agent type, before the run may end.

A prompt asks for a report shape, and a model can still ignore it. A type
whose report a caller reads by a fixed line gets a check here: the report is
sent back to the agent with the reason, once (SEND_BACKS), and the run then
ends with what it wrote. The SubagentStop hooks run after this check, through
the same TurnContext.finish_check, so a hook still sees the final report.

verify: the last line is exactly ``VERDICT: PASS``, ``VERDICT: FAIL`` or
``VERDICT: PARTIAL``, and a PASS agrees with the checks the report lists (no
``RESULT: FAIL`` line, at least one ``RESULT: PASS`` line).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

# How many times one run is sent back for its report shape.
SEND_BACKS = 1

_VERDICT_LINE = re.compile(r"^VERDICT: (PASS|FAIL|PARTIAL)$")
# A check's result line, with any markdown emphasis taken off first.
_RESULT_LINE = re.compile(r"^RESULT:\s*(PASS|FAIL|SKIP)\b", re.IGNORECASE)
_EMPHASIS = re.compile(r"[*_`]")

FinishCheck = Callable[[str, bool], Awaitable[str | None]]


def verdict_problem(report: str) -> str | None:
    """Why a verify report cannot end the run, or None when it can."""
    lines = [line.strip() for line in report.strip().splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    match = _VERDICT_LINE.match(last)
    if match is None:
        return (
            "The last line of your report must be exactly one of these, with nothing "
            "after it: VERDICT: PASS, VERDICT: FAIL, VERDICT: PARTIAL. Write the "
            "whole report again with that last line."
        )
    if match.group(1) != "PASS":
        return None
    plain = (_EMPHASIS.sub("", line).strip() for line in lines)
    results = [m.group(1).upper() for m in map(_RESULT_LINE.match, plain) if m]
    if "FAIL" in results:
        return (
            "Your report says VERDICT: PASS, but it lists a check with RESULT: FAIL. "
            "A PASS needs every check that applies to pass. Correct the verdict or "
            "the check, then write the whole report again."
        )
    if "PASS" not in results:
        return (
            "Your report says VERDICT: PASS, but it lists no check with RESULT: PASS. "
            "A PASS needs at least one check that you ran, with its command and its "
            "output. Run the checks, or give the verdict your evidence supports."
        )
    return None


def with_report_check(ends_with_verdict: bool, hook_check: FinishCheck) -> FinishCheck:
    """The run's finish check: the type's report check, then the SubagentStop
    hooks (``hook_check``). A type with no report rule gets the hooks only."""
    if not ends_with_verdict:
        return hook_check
    sent_back = 0

    async def check(last_message: str, already_sent_back: bool) -> str | None:
        nonlocal sent_back
        if sent_back < SEND_BACKS:
            problem = verdict_problem(last_message)
            if problem:
                sent_back += 1
                return problem
        return await hook_check(last_message, already_sent_back)

    return check
