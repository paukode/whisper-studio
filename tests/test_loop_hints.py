"""Near-cap wind-down, the token-aware context store and the progress-line
reminder."""

import pytest

from server.chat import loop_hints


@pytest.fixture(autouse=True)
def clean_store():
    with loop_hints._lock:
        loop_hints._context.clear()
    yield


def test_reminder_thresholds():
    assert loop_hints.near_cap_reminder(50) is None
    assert loop_hints.near_cap_reminder(6) is None
    assert "5 tool rounds remain" in loop_hints.near_cap_reminder(5)
    assert loop_hints.near_cap_reminder(4) is None
    assert "final tool round" in loop_hints.near_cap_reminder(1)
    assert loop_hints.near_cap_reminder(0) is None


def test_inject_reminder_appends_text_block():
    messages = [
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "x"}]},
    ]
    assert loop_hints.inject_reminder(messages, "<system-reminder>wind down</system-reminder>")
    assert messages[0]["content"][-1] == {
        "type": "text",
        "text": "<system-reminder>wind down</system-reminder>",
    }


def test_inject_reminder_converts_string_content_in_place():
    messages = [{"role": "user", "content": "original question"}]
    assert loop_hints.inject_reminder(messages, "note")
    assert messages[0]["content"][0] == {"type": "text", "text": "original question"}
    assert messages[0]["content"][1] == {"type": "text", "text": "note"}


def test_inject_reminder_refuses_non_user_tail():
    messages = [{"role": "assistant", "content": [{"type": "text", "text": "hi"}]}]
    assert loop_hints.inject_reminder(messages, "note") is False
    assert len(messages[0]["content"]) == 1


def _used(session_id):
    entry = loop_hints._context.get(session_id)
    return entry["used"] if entry else None


def test_context_store_roundtrip():
    assert _used("s1") is None
    loop_hints.note_prompt_tokens("s1", 120_000, 200_000)
    assert (_used("s1"), loop_hints._context["s1"]["max"]) == (120_000, 200_000)
    # Latest round wins (context is a level, not a sum).
    loop_hints.note_prompt_tokens("s1", 130_000, 200_000)
    assert _used("s1") == 130_000


def test_compaction_nudge_fires_once_at_threshold():
    # Derive both probes from the constant so tuning the fraction (0.8 -> 0.95
    # -> 0.90) can never silently strand this test.
    threshold = int(200_000 * loop_hints.COMPACT_NUDGE_FRACTION)
    loop_hints.note_prompt_tokens("s2", threshold - 1_000, 200_000)
    assert loop_hints.should_nudge_compaction("s2") is False
    loop_hints.note_prompt_tokens("s2", threshold, 200_000)
    assert loop_hints.should_nudge_compaction("s2") is True
    assert loop_hints.should_nudge_compaction("s2") is False  # once per crossing
    loop_hints.note_prompt_tokens("s2", threshold - 1_000, 200_000)
    loop_hints.note_prompt_tokens("s2", threshold, 200_000)
    assert loop_hints.should_nudge_compaction("s2") is True  # crossed again


def test_nudge_fraction_is_the_char_trigger_fraction():
    """The token nudge and the char estimate act at the same point of the
    budget: one in-turn trigger, two measures of the same size."""
    from server.chat.engine.windows import COMPACT_TRIGGER_FRACTION

    assert loop_hints.COMPACT_NUDGE_FRACTION == COMPACT_TRIGGER_FRACTION == 0.90


def test_store_bounded():
    for i in range(loop_hints._MAX_SESSIONS + 10):
        loop_hints.note_prompt_tokens(f"s{i}", 100, 200_000)
    assert len(loop_hints._context) <= loop_hints._MAX_SESSIONS


def test_eviction_is_lru_by_update_not_fifo():
    """An actively-updated session must never be the eviction victim."""
    loop_hints.note_prompt_tokens("busy", 100, 200_000)
    for i in range(loop_hints._MAX_SESSIONS - 1):
        loop_hints.note_prompt_tokens(f"idle{i}", 100, 200_000)
    # Store is full; refresh the oldest-inserted session, then overflow.
    loop_hints.note_prompt_tokens("busy", 200, 200_000)
    loop_hints.note_prompt_tokens("newcomer", 100, 200_000)
    assert _used("busy") == 200  # survived
    assert _used("idle0") is None  # evicted instead


# ── progress-line reminder ───────────────────────────────────────────────


def _prompt(text="fix the button"):
    return {"role": "user", "content": text}


def _round(text="", calls=1):
    content = [{"type": "thinking", "thinking": "plan"}]
    if text:
        content.append({"type": "text", "text": text})
    content += [
        {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": {}} for i in range(calls)
    ]
    return [
        {"role": "assistant", "content": content},
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t0", "content": "ok"}],
        },
    ]


def _turn(*rounds):
    messages = [_prompt()]
    for r in rounds:
        messages += r
    return messages


def test_silent_rounds_count_back_to_the_last_line():
    assert loop_hints.silent_tool_rounds(_turn()) == 0
    assert loop_hints.silent_tool_rounds(_turn(_round(), _round(calls=3))) == 2
    # A line resets the count; thinking alone is not a line.
    assert loop_hints.silent_tool_rounds(_turn(_round(), _round("Found it."), _round())) == 1
    # Whitespace is not a line.
    assert loop_hints.silent_tool_rounds(_turn(_round(), _round("  \n"))) == 2


def test_silent_rounds_stop_at_the_turn_prompt():
    earlier = _turn(_round(), _round()) + [
        {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}
    ]
    messages = earlier + [_prompt("next")] + _round()
    assert loop_hints.silent_tool_rounds(messages) == 1


def test_a_reminder_in_the_tool_results_does_not_end_the_walk():
    messages = _turn(_round(), _round(), _round())
    assert loop_hints.inject_reminder(messages, loop_hints.PROGRESS_LINE_REMINDER)
    messages += _round()
    assert loop_hints.silent_tool_rounds(messages) == 4


def test_the_reminder_comes_at_every_multiple_of_the_threshold():
    n = loop_hints.SILENT_ROUNDS_NUDGE
    fired = [
        k
        for k in range(1, 3 * n + 1)
        if loop_hints.progress_line_reminder(_turn(*[_round() for _ in range(k)]))
    ]
    assert fired == [n, 2 * n, 3 * n]
    assert (
        loop_hints.progress_line_reminder(_turn(*[_round() for _ in range(n - 1)], _round("Line.")))
        is None
    )


def test_the_reminder_names_the_threshold_and_has_no_em_dash():
    text = loop_hints.PROGRESS_LINE_REMINDER
    assert f"{loop_hints.SILENT_ROUNDS_NUDGE} tool rounds" in text
    assert text.startswith("<system-reminder>") and text.endswith("</system-reminder>")
    assert "\N{EM DASH}" not in text
