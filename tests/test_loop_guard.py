"""server.chat.loop_guard: per-turn refusal of identical repeats, repeated
failures, call cycles and per-turn caps, plus its wiring through
execute_tool_batch's guard_scope."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from server import tool_executor as te
from server.chat import loop_guard as lg

SCOPE = "turn-1"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    lg.reset_for_turn(SCOPE)
    monkeypatch.setattr(lg, "enabled", lambda: True)
    monkeypatch.setattr(lg, "caps", lambda: dict(lg.DEFAULT_CAPS))
    yield
    lg.reset_for_turn(SCOPE)


def _cycle(name, args, result, is_error=False):
    d = lg.before_call(SCOPE, name, args)
    if d.allow:
        lg.after_call(SCOPE, name, args, result, is_error=is_error)
    return d


def test_third_identical_call_with_identical_results_is_refused():
    assert _cycle("Grep", {"pattern": "x"}, "same").allow
    assert _cycle("Grep", {"pattern": "x"}, "same").allow
    d = lg.before_call(SCOPE, "Grep", {"pattern": "x"})
    assert d.allow is False and d.reason == "identical_streak"
    assert "same result 2 times" in d.message


def test_second_identical_result_gets_a_notice_and_large_duplicates_a_stub():
    args = {"path": "a.py"}
    big = "x" * (lg.STUB_MIN_CHARS + 10)
    lg.before_call(SCOPE, "Read", args)
    notice, stub = lg.after_call(SCOPE, "Read", args, big, is_error=False)
    assert notice is None and stub is None
    lg.before_call(SCOPE, "Read", args)
    notice, stub = lg.after_call(SCOPE, "Read", args, big, is_error=False)
    assert notice and "number 2" in notice
    assert stub and "Identical to the previous Read result" in stub


def test_a_different_result_resets_the_streak():
    assert _cycle("Grep", {"pattern": "x"}, "one").allow
    assert _cycle("Grep", {"pattern": "x"}, "two").allow
    assert _cycle("Grep", {"pattern": "x"}, "three").allow
    assert lg.before_call(SCOPE, "Grep", {"pattern": "x"}).allow


def test_repeated_identical_failure_is_blocked_after_three():
    for _ in range(lg.FAILURE_STREAK_LIMIT):
        assert _cycle("Bash", {"command": "boom"}, "[Tool Error] no", True).allow
    d = lg.before_call(SCOPE, "Bash", {"command": "boom"})
    assert d.allow is False and d.reason == "repeated_failure"


def test_success_clears_the_failure_count():
    _cycle("Bash", {"command": "c"}, "[Tool Error] no", True)
    _cycle("Bash", {"command": "c"}, "[Tool Error] no", True)
    _cycle("Bash", {"command": "c"}, "ok now", False)
    _cycle("Bash", {"command": "c"}, "[Tool Error] no", True)
    assert lg.before_call(SCOPE, "Bash", {"command": "c"}).allow


def test_repeating_cycle_of_two_calls_is_refused():
    for _ in range(lg.CYCLE_REPEATS):
        assert _cycle("Read", {"path": "a"}, "A").allow
        assert _cycle("Grep", {"pattern": "b"}, "B").allow
    d = lg.before_call(SCOPE, "Read", {"path": "a"})
    assert d.allow is False and d.reason == "cycle"


def test_pollers_are_exempt_from_identical_streaks():
    for _ in range(6):
        assert _cycle("Job.status", {"task_id": "t"}, "running").allow


def test_per_turn_cap_blocks_the_next_call(monkeypatch):
    monkeypatch.setattr(lg, "caps", lambda: {"WebSearch": 2})
    assert _cycle("WebSearch", {"q": "a"}, "r1").allow
    assert _cycle("WebSearch", {"q": "b"}, "r2").allow
    d = lg.before_call(SCOPE, "WebSearch", {"q": "c"})
    assert d.allow is False and d.reason == "cap"


def test_private_stamps_do_not_change_the_argument_identity():
    a = lg.canonical_args({"path": "x", "__session_id__": "s1", "__agent__": True})
    b = lg.canonical_args({"path": "x"})
    assert a == b


def test_empty_scope_or_disabled_flag_never_refuses(monkeypatch):
    assert lg.before_call("", "Grep", {}).allow
    monkeypatch.setattr(lg, "enabled", lambda: False)
    for _ in range(5):
        assert _cycle("Grep", {"pattern": "x"}, "same").allow


def _run_batch(monkeypatch, name, tool_input, output="same", guard_scope=SCOPE):
    async def route(tool_name, call_input, **kw):
        return (output, [])

    monkeypatch.setattr(te, "route_tool", route)
    executor = ThreadPoolExecutor(max_workers=1)

    async def _go():
        return await te.execute_tool_batch(
            [{"id": "t", "name": name, "input": tool_input}],
            # Stub schema for the canned grep response used by the guard tests.
            tool_schemas={
                "Grep": {
                    "type": "object",
                    "properties": {"pattern": {"type": "string"}},
                    "required": ["pattern"],
                    "additionalProperties": False,
                }
            },
            is_concurrent_safe=lambda n: False,
            loop=asyncio.get_running_loop(),
            executor=executor,
            transcript="",
            attachments=None,
            session_id="s1",
            session_denials={},
            model_id="",
            plan_mode=False,
            guard_scope=guard_scope,
        )

    try:
        return asyncio.run(_go())[0]
    finally:
        executor.shutdown(wait=False)


def test_executor_refuses_the_third_identical_call_via_guard_scope(monkeypatch):
    first = _run_batch(monkeypatch, "Grep", {"pattern": "x"})
    second = _run_batch(monkeypatch, "Grep", {"pattern": "x"})
    third = _run_batch(monkeypatch, "Grep", {"pattern": "x"})
    assert first.status == "completed" and "Loop guard" not in first.output
    assert second.status == "completed" and "Loop guard note" in second.output
    assert third.status == "skipped" and third.output.startswith("[Loop guard]")


def test_executor_without_guard_scope_is_unchanged(monkeypatch):
    for _ in range(4):
        st = _run_batch(monkeypatch, "Grep", {"pattern": "x"}, guard_scope="")
        assert st.status == "completed" and st.output == "same"


def _run_approval_round(monkeypatch, name, tool_input, *, result="uid=0(root)", gate="output"):
    """One round of an approval-gated tool, through the real two-phase gate:
    execute_tool_batch sees an approval request (after_call skipped there),
    then process_tool_results resolves it with a stand-in gate_approval that
    either runs it inline (``gate="output"``, returning ``result``) or pauses
    on a card (``gate="pause"``). Returns the ToolState."""
    from server.approval.markers import approval_request
    from server.tool_approvals import OUTPUT, PAUSE, ApprovalStep

    req = approval_request({"action": name, **tool_input})

    async def route(tool_name, call_input, **kw):
        return (req, [])

    async def fake_gate(state, tool_output, sse_events, **kw):
        if gate == "pause":
            return ApprovalStep(PAUSE, card_id="c1")
        return ApprovalStep(OUTPUT, result)

    monkeypatch.setattr(te, "route_tool", route)
    monkeypatch.setattr(te, "gate_approval", fake_gate)
    executor = ThreadPoolExecutor(max_workers=1)

    async def _go():
        states = await te.execute_tool_batch(
            [{"id": "t", "name": name, "input": tool_input}],
            tool_schemas={
                name: {
                    "type": "object",
                    "properties": {"command": {"type": "string"}},
                    "required": ["command"],
                    "additionalProperties": False,
                }
            },
            is_concurrent_safe=lambda n: False,
            loop=asyncio.get_running_loop(),
            executor=executor,
            transcript="",
            attachments=None,
            session_id="s1",
            session_denials={},
            model_id="",
            plan_mode=False,
            guard_scope=SCOPE,
        )
        st = states[0]
        # A call the guard refused never reaches the gate.
        if st.status != "skipped":
            await te.process_tool_results(states, session_id=SCOPE)
        return st

    try:
        return asyncio.run(_go())
    finally:
        executor.shutdown(wait=False)


def test_an_inline_approved_command_that_loops_is_caught(monkeypatch):
    # The field case: an on-device turn ran one Bash command 34 times with the
    # same result. Each call returned an approval request first, so
    # execute_tool_batch skipped the guard, and the request resolved to the
    # real result inline (an allow rule / Auto mode) where nothing recorded it.
    # The guard never built a streak and never refused. It must now.
    cmd = {"command": "id"}
    first = _run_approval_round(monkeypatch, "Bash", cmd)
    assert first.status == "yielded"  # ran inline through the gate
    # execute_tool_batch alone records nothing for a request; the resolved
    # result is recorded in process_tool_results, so one call is now on file.
    assert len(lg._state(SCOPE).calls) == 1
    second = _run_approval_round(monkeypatch, "Bash", cmd)
    assert second.status == "yielded"
    assert len(lg._state(SCOPE).calls) == 2
    third = _run_approval_round(monkeypatch, "Bash", cmd)
    assert third.status == "skipped" and third.output.startswith("[Loop guard]")
    # The refused third call never ran, so it was not recorded.
    assert len(lg._state(SCOPE).calls) == 2


def test_an_approval_request_that_only_pauses_is_never_recorded(monkeypatch):
    # A request that shows a card and waits is not a result: the guard must
    # leave it unrecorded, however many times the model re-issues it.
    for _ in range(4):
        st = _run_approval_round(monkeypatch, "Bash", {"command": "id"}, gate="pause")
        assert st.status == "completed" and te.is_app_request(st.output, te.APPROVAL)
    assert lg._state(SCOPE).calls == []
