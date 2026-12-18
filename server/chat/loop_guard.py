"""Tool-call loop guardrails: pure, per-turn, side-effect free.

The turn engine already bounds a turn by rounds and by the completion-gate
cap, but nothing noticed the model calling the SAME tool with the SAME
arguments over and over, or cycling through the same small batch of calls.
On-device models do this the most; a 50-round turn of identical greps burns
the whole budget and returns nothing new.

This module tracks, per turn scope, every tool call the executor dispatches
and answers two questions:

``before_call``
    May this call run? It is refused (a synthetic tool result, no dispatch)
    when the same call with the same arguments already returned the same
    result twice in a row, when the same call with the same arguments has been
    attempted several times in a row even if its result was never recorded,
    when the same call already failed three times unchanged, when the last
    rounds repeated a fixed cycle of calls with identical results, or when a
    per-turn cap for a runaway-prone tool (web search, delegation) is exhausted.

    The result-based checks (identical streak, cycle) rely on ``after_call``
    recording each outcome. A call approved through a card does not reach
    ``after_call`` with a real result (the gate skips it for the request, and
    the approved execution does not record), so on its own that check never
    fires outside Bypass. The argument-only streak needs only ``before_call``,
    which runs before every dispatch in every permission mode, so it stops a
    same-command loop that the result-based check would miss.

``after_call``
    Record the outcome. The second identical result in a row gets a short
    notice appended so the model changes course before the refusal, and a
    byte-identical large payload is replaced by a stub that points at the
    earlier result instead of re-entering the context in full.

Pollers (Job.status, Sleep, ...) legitimately repeat, so they are
exempt from the identical-call checks; caps still apply to them.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field

IDENTICAL_STREAK_LIMIT = 3  # the Nth consecutive identical (tool, args, result) call is refused
# the Nth consecutive same (tool, args) call is refused even when the result is
# never recorded (an approval-path call: after_call is skipped for its request).
# Looser than the result-based limit so a legitimate identical retry is tolerated.
ARGS_STREAK_LIMIT = 4
FAILURE_STREAK_LIMIT = 3  # the Nth consecutive identical FAILING call is refused
MAX_CYCLE_PERIOD = 4  # A,B,A,B... up to four distinct calls per cycle
CYCLE_REPEATS = 3  # how many full cycles before the next repeat is refused
STUB_MIN_CHARS = 512  # duplicate payloads at or above this size become a stub
_HISTORY_LIMIT = 256

DEFAULT_CAPS: dict[str, int] = {
    "WebSearch": 50,
    "Agent": 50,
    # Sleep-polling background work wastes a round per check; Job.wait and
    # Workflow.wait block in one call instead. The cap ends a runaway poll.
    "Sleep": 10,
}

# From this many Sleep calls in one turn on, each result carries a note that
# points at the wait tools, before the cap refuses the call.
SLEEP_NOTE_FROM = 3

_WAIT_INSTEAD = (
    "To wait for background work, call Job (action wait) (shell commands, agents) or "
    "Workflow (action wait) (workflow runs): each blocks in one call until the work ends. "
    "Or end the turn: completion wakes you."
)

# Tools whose repeated identical invocation is the point (polling a background
# task, waiting, re-listing). Exempt from streak and cycle checks.
REPEATABLE_TOOLS: frozenset[str] = frozenset(
    {
        "Job.status",
        "Job.output",
        "Job.wait",
        "Workflow.wait",
        "Sleep",
        "Job.list",
        "Workflow.status",
        "Cron.list",
        "Preview.logs",
        "AskUser",
    }
)


@dataclass
class GuardDecision:
    allow: bool = True
    # "identical_streak" | "repeated_args" | "repeated_failure" | "cycle" | "cap" | ""
    reason: str = ""
    message: str = ""


@dataclass
class _Call:
    name: str
    args: str  # canonical argument hash
    result: str  # result hash
    error: bool = False  # failures are governed by the repeated-failure rule only


@dataclass
class _TurnState:
    calls: list[_Call] = field(default_factory=list)
    # Every (name, args) dispatched is ATTEMPTED here, recorded by before_call
    # in every permission mode, so a same-args loop is caught even when calls[]
    # (fed by after_call) never records an approval-path call's result.
    attempts: list[tuple[str, str]] = field(default_factory=list)
    failures: dict[tuple[str, str], int] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    # (name, args) -> the previous byte-identical result hash, for stubbing.
    last_result: dict[tuple[str, str], str] = field(default_factory=dict)


_lock = threading.Lock()
_states: dict[str, _TurnState] = {}
_MAX_SCOPES = 512


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()


def canonical_args(tool_input: dict | None) -> str:
    """Stable hash of a tool call's arguments, ignoring the executor's private
    ``__session_id__`` / ``__agent__`` stamps."""
    if not isinstance(tool_input, dict):
        return _digest(repr(tool_input))
    public = {k: v for k, v in tool_input.items() if not str(k).startswith("__")}
    try:
        return _digest(json.dumps(public, sort_keys=True, default=str))
    except (TypeError, ValueError):
        return _digest(repr(sorted(public.items(), key=lambda kv: str(kv[0]))))


def enabled() -> bool:
    from server.infrastructure.feature_flags import is_enabled

    return is_enabled("tool_loop_guard")


def caps() -> dict[str, int]:
    """Per-turn call caps: DEFAULT_CAPS overlaid with the ``tool_loop_caps``
    config map (a 0 disables a cap). A malformed map raises ValueError."""
    from server.infrastructure.config import load_config

    merged = dict(DEFAULT_CAPS)
    raw = load_config().get("tool_loop_caps") or {}
    if not isinstance(raw, dict):
        raise ValueError("tool_loop_caps must be an object of tool name to call cap.")
    for name, value in raw.items():
        try:
            merged[str(name)] = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"tool_loop_caps.{name} must be an integer, not {value!r}.") from None
    return merged


def reset_for_turn(scope: str) -> None:
    if not scope:
        return
    with _lock:
        _states.pop(scope, None)


def _state(scope: str) -> _TurnState:
    st = _states.get(scope)
    if st is None:
        if len(_states) >= _MAX_SCOPES:
            _states.pop(next(iter(_states)), None)
        st = _TurnState()
        _states[scope] = st
    return st


def _trailing_identical(calls: list[_Call], name: str, args: str) -> int:
    """Length of the trailing run of calls equal to (name, args) whose results
    are all identical to each other."""
    n = 0
    result: str | None = None
    for c in reversed(calls):
        if c.name != name or c.args != args or c.error:
            break
        if result is None:
            result = c.result
        elif c.result != result:
            break
        n += 1
    return n


def _trailing_same_args(attempts: list[tuple[str, str]], name: str, args: str) -> int:
    """Length of the trailing run of attempts equal to (name, args), ignoring
    the result (which an approval-path call never records). Counts the current
    attempt, already appended by the caller."""
    n = 0
    for nm, ar in reversed(attempts):
        if nm != name or ar != args:
            break
        n += 1
    return n


def _cycle_period(calls: list[_Call], name: str, args: str) -> int | None:
    """If the upcoming call continues a cycle of period p (2..MAX_CYCLE_PERIOD)
    that has already repeated CYCLE_REPEATS times with identical results,
    return p; else None."""
    for p in range(2, MAX_CYCLE_PERIOD + 1):
        need = p * CYCLE_REPEATS
        if len(calls) < need:
            continue
        window = calls[-need:]
        periodic = all(
            (window[i].name, window[i].args, window[i].result)
            == (window[i % p].name, window[i % p].args, window[i % p].result)
            for i in range(need)
        )
        if not periodic:
            continue
        # The cycle must contain more than one distinct call (a plain streak
        # is handled by _trailing_identical) and the upcoming call must be
        # the next element of it.
        distinct = {(c.name, c.args) for c in window[:p]}
        if len(distinct) < 2:
            continue
        nxt = window[-p]
        if nxt.name == name and nxt.args == args:
            return p
    return None


def before_call(scope: str, tool_name: str, tool_input: dict | None) -> GuardDecision:
    """Decide whether a tool call may run. Never raises."""
    if not scope or not enabled():
        return GuardDecision()
    args = canonical_args(tool_input)
    with _lock:
        st = _state(scope)
        # Recorded in every mode, before any early return, so the args-only
        # streak below sees the full run even for approval-path calls.
        st.attempts.append((tool_name, args))
        if len(st.attempts) > _HISTORY_LIMIT:
            del st.attempts[: len(st.attempts) - _HISTORY_LIMIT]
        st.counts[tool_name] = st.counts.get(tool_name, 0) + 1
        cap = caps().get(tool_name, 0)
        if cap and st.counts[tool_name] > cap:
            advice = (
                _WAIT_INSTEAD
                if tool_name == "Sleep"
                else "Work with the results you already have and give the user your answer."
            )
            return GuardDecision(
                allow=False,
                reason="cap",
                message=(
                    f"[Loop guard] {tool_name} has been called {cap} times this turn, which is "
                    f"the per-turn cap. This looks like a runaway loop. {advice}"
                ),
            )
        fails = st.failures.get((tool_name, args), 0)
        if fails >= FAILURE_STREAK_LIMIT:
            return GuardDecision(
                allow=False,
                reason="repeated_failure",
                message=(
                    f"[Loop guard] Blocked {tool_name}: the same call failed {fails} times with "
                    "identical arguments. Repeating it unchanged will fail again. Change the "
                    "arguments, use a different tool, or explain the blocker to the user."
                ),
            )
        if tool_name in REPEATABLE_TOOLS:
            return GuardDecision()
        streak = _trailing_identical(st.calls, tool_name, args)
        if streak >= IDENTICAL_STREAK_LIMIT - 1 and streak > 0:
            return GuardDecision(
                allow=False,
                reason="identical_streak",
                message=(
                    f"[Loop guard] Stopped {tool_name}: the same call with identical arguments "
                    f"already returned the same result {streak} times in a row. The result is "
                    "above in this conversation; use it, change the arguments, or change "
                    "strategy instead of repeating the call."
                ),
            )
        period = _cycle_period(st.calls, tool_name, args)
        if period:
            return GuardDecision(
                allow=False,
                reason="cycle",
                message=(
                    f"[Loop guard] Stopped {tool_name}: the last {period * CYCLE_REPEATS} tool "
                    f"calls repeated the same cycle of {period} calls with identical arguments and "
                    "identical results. Repeating the batch unchanged is not progress; change "
                    "the approach or report what blocks you."
                ),
            )
        # Result-independent net for a same-command loop whose results the gate
        # never recorded (an approval-path call: after_call is skipped). Only
        # attempts NOT backed by a recorded result count, so a call that returns
        # a DIFFERENT result each time (real progress) is never caught here, and
        # a recorded identical loop is left to the result-based check above
        # (lower limit, better message). Runs last.
        same_args = _trailing_same_args(st.attempts, tool_name, args)
        recorded = 0
        for c in reversed(st.calls):
            if c.name != tool_name or c.args != args:
                break
            recorded += 1
        unrecorded = same_args - recorded
        if unrecorded >= ARGS_STREAK_LIMIT:
            return GuardDecision(
                allow=False,
                reason="repeated_args",
                message=(
                    f"[Loop guard] Stopped {tool_name}: the same call with identical arguments "
                    f"has run {unrecorded - 1} times in a row already with no new result. "
                    "Repeating it is not making progress; use what it returned, change the "
                    "arguments, or change strategy instead of calling it again."
                ),
            )
    return GuardDecision()


def after_call(
    scope: str,
    tool_name: str,
    tool_input: dict | None,
    output: str,
    *,
    is_error: bool,
) -> tuple[str | None, str | None]:
    """Record an executed call. Returns ``(notice, stub)``: ``notice`` is text
    to append to the result when the model is one repeat away from a refusal;
    ``stub`` replaces the whole output when it is a large byte-identical
    duplicate of the previous same-args result."""
    if not scope or not enabled():
        return None, None
    args = canonical_args(tool_input)
    text = output if isinstance(output, str) else str(output)
    result = _digest(text)
    with _lock:
        st = _state(scope)
        key = (tool_name, args)
        if is_error:
            st.failures[key] = st.failures.get(key, 0) + 1
        else:
            st.failures.pop(key, None)
        prev_result = st.last_result.get(key)
        st.last_result[key] = result
        st.calls.append(_Call(tool_name, args, result, error=is_error))
        if len(st.calls) > _HISTORY_LIMIT:
            del st.calls[: len(st.calls) - _HISTORY_LIMIT]
        if tool_name == "Sleep" and st.counts.get("Sleep", 0) >= SLEEP_NOTE_FROM:
            return (
                f"\n\n[Loop guard note: Sleep call number {st.counts['Sleep']} this turn. "
                f"{_WAIT_INSTEAD}]",
                None,
            )
        if tool_name in REPEATABLE_TOOLS:
            return None, None
        streak = _trailing_identical(st.calls, tool_name, args)
    notice = None
    stub = None
    if streak >= 2:
        notice = (
            f"\n\n[Loop guard note: this is consecutive identical call number {streak} to "
            f"{tool_name} with identical arguments and the same result. Do not repeat it; "
            "change the arguments, use a different tool, or proceed with what you have.]"
        )
        if prev_result == result and len(text) >= STUB_MIN_CHARS:
            stub = (
                f"[Identical to the previous {tool_name} result with the same arguments "
                f"({len(text)} chars, not repeated). Refer to that earlier result.]"
            )
    return notice, stub


__all__ = [
    "ARGS_STREAK_LIMIT",
    "CYCLE_REPEATS",
    "DEFAULT_CAPS",
    "FAILURE_STREAK_LIMIT",
    "IDENTICAL_STREAK_LIMIT",
    "MAX_CYCLE_PERIOD",
    "REPEATABLE_TOOLS",
    "SLEEP_NOTE_FROM",
    "STUB_MIN_CHARS",
    "GuardDecision",
    "after_call",
    "before_call",
    "canonical_args",
    "caps",
    "reset_for_turn",
]
