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


# ── argument-only streak ──────────────────────────────────────────────────
# A call approved through a card never reaches after_call with a real result
# (the gate skips it for the request), so the result-based streak stays blind.
# before_call runs in every mode, so the args-only streak still stops the loop.


def test_args_streak_blocks_when_no_result_is_ever_recorded():
    for i in range(lg.ARGS_STREAK_LIMIT - 1):
        assert lg.before_call(SCOPE, "Bash", {"command": "echo hi"}).allow, f"call {i + 1}"
    d = lg.before_call(SCOPE, "Bash", {"command": "echo hi"})
    assert d.allow is False and d.reason == "repeated_args"
    assert "Bash" in d.message and "in a row" in d.message


def test_args_streak_resets_when_arguments_change():
    for i in range(lg.ARGS_STREAK_LIMIT + 2):
        assert lg.before_call(SCOPE, "Bash", {"command": f"echo {i}"}).allow


def test_args_streak_exempts_pollers():
    for _ in range(lg.ARGS_STREAK_LIMIT + 4):
        assert lg.before_call(SCOPE, "Job.status", {"task_id": "t"}).allow


def test_result_streak_is_preferred_when_results_are_recorded():
    # Bypass path: after_call records, so the lower result-based limit fires
    # first and its message still points at the repeated result.
    assert _cycle("Grep", {"pattern": "x"}, "same").allow
    assert _cycle("Grep", {"pattern": "x"}, "same").allow
    d = lg.before_call(SCOPE, "Grep", {"pattern": "x"})
    assert d.allow is False and d.reason == "identical_streak"


def test_executor_stops_an_approval_path_loop(monkeypatch):
    from server.approval.markers import APPROVAL, AppRequest

    req = AppRequest(APPROVAL + "{}")
    for _ in range(lg.ARGS_STREAK_LIMIT - 1):
        st = _run_batch(monkeypatch, "Grep", {"pattern": "x"}, output=req)
        assert st.status == "completed"
    st = _run_batch(monkeypatch, "Grep", {"pattern": "x"}, output=req)
    assert st.status == "skipped" and st.output.startswith("[Loop guard]")
