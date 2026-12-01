"""Pure compaction helpers: sizing, idle clearing and tool-pair boundaries."""

import copy

from server.chat.compaction import (
    IDLE_CLEAR_SECONDS,
    KEEP_TOOL_RESULTS,
    RESULT_CLEARED,
    _is_clean_user_start,
    _safe_recent_split,
    clear_idle_tool_results,
    clear_old_tool_results,
    ensure_valid_start,
    estimate_message_size,
    sanitize_tool_pairs,
)


def _tool_result_msg(tid="t1"):
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": tid, "content": "x"}],
    }


def _tool_use_msg(tid="t1"):
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tid, "name": "n", "input": {}}],
    }


def test_is_clean_user_start():
    assert _is_clean_user_start({"role": "user", "content": "hi"}) is True
    assert (
        _is_clean_user_start({"role": "user", "content": [{"type": "text", "text": "hi"}]}) is True
    )
    assert _is_clean_user_start(_tool_result_msg()) is False
    assert _is_clean_user_start({"role": "assistant", "content": "hi"}) is False


def test_ensure_valid_start_drops_orphan_tool_result():
    # A history that begins with a tool_result (its tool_use dropped) is trimmed
    # to the next clean user turn.
    msgs = [_tool_result_msg(), _tool_use_msg("t2"), {"role": "user", "content": "next"}]
    out = ensure_valid_start(msgs)
    assert out[0] == {"role": "user", "content": "next"}
    # An already-clean history is unchanged.
    clean = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    assert ensure_valid_start(clean) == clean


def test_safe_recent_split_never_starts_on_tool_result():
    # Alternating tool turns; the naive boundary would land on a tool_result.
    msgs = []
    for i in range(6):
        msgs.append({"role": "user", "content": f"q{i}"})
        msgs.append(_tool_use_msg(f"t{i}"))
        msgs.append(_tool_result_msg(f"t{i}"))
    split = _safe_recent_split(msgs, keep_recent=8)
    assert _is_clean_user_start(msgs[split]) or split == 0


def test_estimate_size_string_content():
    # len("hello") + 20 per-message overhead.
    assert estimate_message_size([{"role": "user", "content": "hello"}]) == 25


def test_estimate_size_list_content_sums_blocks():
    msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "abc"},
                {"type": "tool_result", "content": "defg"},
            ],
        }
    ]
    # 3 (text) + 4 (content) + 20 overhead.
    assert estimate_message_size(msgs) == 27


def _results_history(count):
    msgs = [{"role": "user", "content": "start"}]
    for i in range(count):
        msgs.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"t{i}", "name": "x", "input": {"n": i}}],
            }
        )
        msgs.append(
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"{i}" * 5000}
                ],
            }
        )
    return msgs


def _result_texts(msgs):
    return [
        b["content"]
        for m in msgs
        if isinstance(m["content"], list)
        for b in m["content"]
        if b.get("type") == "tool_result"
    ]


def test_clearing_keeps_the_newest_results_and_marks_the_older_ones():
    msgs = _results_history(KEEP_TOOL_RESULTS + 4)
    snapshot = copy.deepcopy(msgs)
    out = clear_old_tool_results(msgs)
    assert msgs == snapshot  # the caller's history is never changed
    assert len(out) == len(msgs)
    before, after = _result_texts(msgs), _result_texts(out)
    assert after[-KEEP_TOOL_RESULTS:] == before[-KEEP_TOOL_RESULTS:]
    assert set(after[:-KEEP_TOOL_RESULTS]) == {RESULT_CLEARED}
    # Calls, their arguments and every tool pair stay.
    assert [m for m in out if m["role"] == "assistant"] == [
        m for m in msgs if m["role"] == "assistant"
    ]
    assert sanitize_tool_pairs(out) == out


def test_clearing_with_few_results_returns_the_same_list():
    msgs = _results_history(KEEP_TOOL_RESULTS)
    assert clear_old_tool_results(msgs) is msgs


def test_clearing_twice_gives_the_same_bytes():
    once = clear_old_tool_results(_results_history(KEEP_TOOL_RESULTS + 3))
    assert clear_old_tool_results(once) == once


def test_old_results_are_cleared_only_after_the_idle_time():
    msgs = _results_history(KEEP_TOOL_RESULTS + 4)
    assert clear_idle_tool_results(msgs, 0) is msgs
    assert clear_idle_tool_results(msgs, IDLE_CLEAR_SECONDS - 1) is msgs
    cleared = clear_idle_tool_results(msgs, IDLE_CLEAR_SECONDS)
    assert cleared == clear_old_tool_results(msgs) != msgs


def test_no_compaction_step_shortens_single_results_while_a_turn_runs(monkeypatch):
    """Pressure with no place to cut for a summary leaves the history as it
    is: old tool results are not shortened to make room (prompt cache)."""
    import asyncio

    from server.chat import compaction

    monkeypatch.setattr(compaction, "thresholds_for", lambda *_a, **_k: (1_000, 2_000))
    msgs = _results_history(3)  # one turn, shorter than the kept tail
    out = asyncio.run(compaction.compact_messages_with_claude(msgs, "model-id", model_key="k"))
    assert out == msgs


def test_sanitize_passes_well_formed_history_unchanged():
    msgs = [
        {"role": "user", "content": "hi"},
        _tool_use_msg("t1"),
        _tool_result_msg("t1"),
        {"role": "assistant", "content": "done"},
    ]
    out = sanitize_tool_pairs(msgs)
    assert out == msgs
    # Identity preserved for untouched messages (no needless copies).
    assert out[0] is msgs[0]
    assert out[1] is msgs[1]


def test_sanitize_drops_orphan_tool_result_mid_history():
    # The reported bug: an assistant turn whose tool_use was stripped leaves a
    # dangling tool_result. Bedrock rejects the whole request; sanitize must
    # drop the orphan and keep the surrounding structure intact.
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": [{"type": "text", "text": "partial reply"}]},
        _tool_result_msg("toolu_bdrk_orphan"),  # <- tool_use is gone
        {"role": "user", "content": "q2"},
    ]
    out = sanitize_tool_pairs(msgs)
    # Same count + roles (alternation preserved), no tool_result survives.
    assert [m["role"] for m in out] == ["user", "assistant", "user", "user"]
    blocks = [b for m in out if isinstance(m["content"], list) for b in m["content"]]
    assert all(b.get("type") != "tool_result" for b in blocks)
    # The emptied tool_result message is kept as a placeholder, not dropped.
    assert out[2]["content"] == [{"type": "text", "text": "(omitted)"}]


def test_sanitize_drops_orphan_tool_use_with_no_result():
    # A tool_use never answered by a tool_result in the next message is invalid
    # too — drop it, keep any sibling text.
    msgs = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "thinking"},
                {"type": "tool_use", "id": "t9", "name": "n", "input": {}},
            ],
        },
        {"role": "user", "content": "unrelated follow-up"},  # no tool_result
    ]
    out = sanitize_tool_pairs(msgs)
    assert out[1]["content"] == [{"type": "text", "text": "thinking"}]


def test_sanitize_requires_immediately_preceding_tool_use():
    # A tool_result whose tool_use is two messages back (an intervening
    # assistant message) is still invalid per Bedrock's adjacency rule.
    msgs = [
        _tool_use_msg("t1"),
        {"role": "assistant", "content": [{"type": "text", "text": "interjection"}]},
        _tool_result_msg("t1"),
    ]
    out = sanitize_tool_pairs(msgs)
    # t1's tool_use is now orphaned (next msg has no result) -> dropped.
    assert out[0]["content"] == [{"type": "text", "text": "(omitted)"}]
    # t1's tool_result's preceding message has no tool_use -> dropped.
    assert out[2]["content"] == [{"type": "text", "text": "(omitted)"}]


def test_sanitize_handles_empty_and_string_content():
    assert sanitize_tool_pairs([]) == []
    plain = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    assert sanitize_tool_pairs(plain) == plain
