"""Checks on the final report of an agent type, before the run may end.

A prompt asks for a report shape, and a model can still ignore it. A type
whose report a caller reads by fixed lines names a rule here
(AgentConfig.report_rule): a report that breaks it is sent back to the agent
with the reason, once (SEND_BACKS), and the run then ends with what it wrote.
The SubagentStop hooks run after this check, through the same
TurnContext.finish_check, so a hook still sees the final report.

verdict (verify): the last line is exactly ``VERDICT: PASS``,
``VERDICT: FAIL`` or ``VERDICT: PARTIAL``, and a PASS agrees with the checks
the report lists (no ``RESULT: FAIL`` line, at least one ``RESULT: PASS``
line).

issues (review): the last line is exactly ``ISSUES: <n>``, the report has n
ISSUE blocks, and each block gives WHERE as a path and a line number, a
FAILS WHEN line, and a SEVERITY of HIGH, MEDIUM or LOW.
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

_ISSUES_LINE = re.compile(r"^ISSUES: (\d+)$")
# A field of an ISSUE block, after a list or heading mark if the model wrote one.
_ISSUE_FIELD = re.compile(r"^[\s>#\-\d.)]*(ISSUE|WHERE|FAILS WHEN|SEVERITY):\s*(.*)$", re.I)
_PATH_AND_LINE = re.compile(r"\S:\d+")
SEVERITIES = ("HIGH", "MEDIUM", "LOW")

FinishCheck = Callable[[str, bool], Awaitable[str | None]]


def _lines(report: str) -> list[str]:
    return [line.strip() for line in report.strip().splitlines() if line.strip()]


def verdict_problem(report: str) -> str | None:
    """Why a verify report cannot end the run, or None when it can."""
    lines = _lines(report)
    match = _VERDICT_LINE.match(lines[-1] if lines else "")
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


def _issue_blocks(lines: list[str]) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    for line in lines:
        field = _ISSUE_FIELD.match(_EMPHASIS.sub("", line))
        if field is None:
            continue
        key, value = field.group(1).upper(), field.group(2).strip()
        if key == "ISSUE":
            blocks.append({"ISSUE": value})
        elif blocks:
            blocks[-1].setdefault(key, value)
    return blocks


def issues_problem(report: str) -> str | None:
    """Why a review report cannot end the run, or None when it can."""
    lines = _lines(report)
    match = _ISSUES_LINE.match(lines[-1] if lines else "")
    if match is None:
        return (
            "The last line of your report must be exactly ISSUES: and the number of "
            "ISSUE blocks, for example ISSUES: 2, or ISSUES: 0 when you found none. "
            "Write the whole report again with that last line."
        )
    blocks = _issue_blocks(lines[:-1])
    if len(blocks) != int(match.group(1)):
        return (
            f"Your report ends with ISSUES: {match.group(1)}, but it has {len(blocks)} "
            "ISSUE blocks. Make the number agree with the blocks, then write the whole "
            "report again."
        )
    for n, block in enumerate(blocks, 1):
        missing = []
        if not _PATH_AND_LINE.search(block.get("WHERE", "")):
            missing.append("a WHERE line with a path and a line number, as /path/file.py:42")
        if not block.get("FAILS WHEN"):
            missing.append("a FAILS WHEN line with the input or the state that fails")
        severity = (block.get("SEVERITY", "").upper().split() or [""])[0].strip(".,;:(")
        if severity not in SEVERITIES:
            missing.append("a SEVERITY line of HIGH, MEDIUM or LOW")
        if missing:
            return (
                f"ISSUE {n} ({block['ISSUE'][:80]}) needs " + " and ".join(missing) + ". "
                "Give each ISSUE block all four lines, or remove an issue that you "
                "cannot connect to a failure. Then write the whole report again."
            )
    return None


RULES: dict[str, Callable[[str], str | None]] = {
    "verdict": verdict_problem,
    "issues": issues_problem,
}


def with_report_check(report_rule: str | None, hook_check: FinishCheck) -> FinishCheck:
    """The run's finish check: the type's report rule, then the SubagentStop
    hooks (``hook_check``). A type with no report rule gets the hooks only."""
    if report_rule is None:
        return hook_check
    problem_of = RULES[report_rule]
    sent_back = 0

    async def check(last_message: str, already_sent_back: bool) -> str | None:
        nonlocal sent_back
        if sent_back < SEND_BACKS:
            problem = problem_of(last_message)
            if problem:
                sent_back += 1
                return problem
        return await hook_check(last_message, already_sent_back)

    return check
