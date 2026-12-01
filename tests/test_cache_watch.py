"""The prompt-cache watch (server/chat/engine/cache_watch.py).

Two halves. The rule: when a call counts as a cache break, which cause it is
given, what an expected reset does, where the result is written. And the
prefix contract the watch exists to check: through the real chat route and
the real request builders of the Claude and GPT adapters, everything a round
sends is a byte-identical prefix of what the next round sends.
"""

import asyncio
import json
import logging
import os
import types

import pytest

from server.chat.engine import cache_watch as cw
from server.chat.engine.events import Usage

LOGGER = "whisper-studio"


@pytest.fixture(autouse=True)
def _fresh_watch(monkeypatch, tmp_path):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    cw.reset_state()
    yield
    cw.reset_state()


class _Adapter:
    """What the watch reads from an adapter: a model key and the convention."""

    def __init__(self, model_key="demo-model", cached_in_input=False):
        self.model_key = model_key
        self.cached_in_input = cached_in_input


def _bound(session="s-1", source="chat", new_turn=False, **kw):
    adapter = _Adapter(**kw)
    cw.bind(adapter, session_id=session, source=source, new_turn=new_turn)
    return adapter


def _request(messages, *, system="You are a demo assistant.", tools=None, **settings):
    return {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 1000,
        **settings,
        "system": system,
        "tools": tools
        if tools is not None
        else [{"name": "read_note", "description": "Read a note.", "input_schema": {}}],
        "messages": messages,
    }


def _call(adapter, body, *, cached, fresh=100, round_num=0):
    """One model call: the request goes out, the usage comes back."""
    cw.sent(adapter, round_num, lambda known: cw.claude_fingerprint(body, known))
    return cw.received(
        adapter, Usage(input_tokens=fresh, output_tokens=10, cache_read_tokens=cached), round_num
    )


def _turn(n_results=1, text="a note " * 40):
    messages = [{"role": "user", "content": "Read the notes, please."}]
    for i in range(n_results):
        messages.append(
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": f"tu_{i}", "name": "read_note", "input": {"n": i}}
                ],
            }
        )
        messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": f"tu_{i}", "content": text}],
            }
        )
    return messages


def _breaks(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(cw.LOG_BREAK)]


# ── The rule ─────────────────────────────────────────────────────────────────


def test_first_call_of_a_key_is_never_a_break(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    usage = _call(_bound(), _request(_turn()), cached=0, fresh=50_000)
    assert usage.detail is None
    assert not _breaks(caplog)


def test_growing_cache_with_an_appended_tail_is_quiet(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=0, fresh=20_000)
    usage = _call(adapter, _request(_turn(2)), cached=20_000, fresh=300, round_num=1)
    assert usage.detail is None
    assert not [r for r in caplog.records if r.getMessage().startswith("[cache ")]


def test_a_small_drop_is_not_a_break(caplog):
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=40_000)
    # 1,500 tokens is under the absolute floor; 4 percent is under the fraction.
    assert _call(adapter, _request(_turn(2)), cached=38_500, round_num=1).detail is None
    assert not _breaks(caplog)


def test_a_drop_past_both_thresholds_is_a_break_with_the_changed_item_named(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    adapter = _bound()
    first = _turn(2)
    _call(adapter, _request(first), cached=40_000)
    # The first tool result is rewritten in the next request.
    later = _turn(3)
    later[2]["content"][0]["content"] = "[shortened]"
    usage = _call(adapter, _request(later), cached=5_000, fresh=36_000, round_num=1)

    note = usage.detail["cache_break"]
    assert note["kind"] == "item"
    assert note["before"] == 40_000 and note["after"] == 5_000
    assert note["lost"] == 40_100 - 5_000  # the earlier prompt, minus what was read
    [line] = _breaks(caplog)
    assert "session=s-1" in line and "model=demo-model" in line and "source=chat" in line
    assert "round=1" in line
    # The item is named by place, role, kind and tool, with both sizes.
    assert "input item 2 of 5" in line
    assert "user tool_result of read_note" in line
    assert f"{len('a note ' * 40) + len('tu_0') + len('tool_result')} chars" in line


def test_zero_cached_tokens_on_a_later_call_is_a_break(caplog):
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=0, fresh=30_000)
    usage = _call(adapter, _request(_turn(2)), cached=0, fresh=30_500, round_num=1)
    assert usage.detail["cache_break"]["cause"] == "prompt unchanged and gap short: provider side"
    assert usage.detail["cache_break"]["kind"] == "time"
    assert len(_breaks(caplog)) == 1


def test_zero_cached_tokens_on_a_small_prompt_is_not_a_break():
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=0, fresh=500)
    assert _call(adapter, _request(_turn(2)), cached=0, fresh=600, round_num=1).detail is None


def test_cached_tokens_inside_the_input_count_are_not_added_twice():
    # The OpenAI convention: 30,000 input tokens, 28,000 of them cached.
    adapter = _bound(cached_in_input=True)
    _call(adapter, _request(_turn(1)), cached=28_000, fresh=30_000)
    usage = _call(adapter, _request(_turn(2)), cached=0, fresh=30_200, round_num=1)
    assert usage.detail["cache_break"]["lost"] == 30_000


def test_an_estimated_count_is_never_judged():
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=30_000)
    cw.sent(adapter, 1, lambda known: cw.claude_fingerprint(_request(_turn(2)), known))
    guessed = Usage(input_tokens=30_000, output_tokens=5, estimated=("input", "output"))
    assert cw.received(adapter, guessed, 1) is guessed


# ── Causes, in their order ───────────────────────────────────────────────────


def _cause(adapter_first, body_first, body_next, **kw):
    _call(adapter_first, body_first, cached=40_000)
    usage = _call(adapter_first, body_next, cached=0, fresh=40_000, round_num=1, **kw)
    return usage.detail["cache_break"]


def test_a_changed_setting_comes_first_and_is_named():
    turn = _turn(1)
    note = _cause(
        _bound(),
        _request(turn, output_config={"effort": "high"}),
        # The system text changed too: the setting still wins.
        _request(turn, output_config={"effort": "max"}, system="Other text."),
    )
    assert note["kind"] == "settings"
    assert "output_config" in note["cause"] and "high" in note["cause"] and "max" in note["cause"]


def test_changed_system_text_names_the_section_and_the_size_change():
    static = {"type": "text", "text": "Fixed rules."}
    note = _cause(
        _bound(),
        _request(_turn(1), system=[static, {"type": "text", "text": "Branch: main"}]),
        _request(_turn(1), system=[static, {"type": "text", "text": "Branch: feature-x"}]),
    )
    assert note["kind"] == "system"
    assert "'dynamic'" in note["cause"] and "'static'" not in note["cause"]
    assert f"{len('feature-x') - len('main'):+d} chars" in note["cause"]


def test_a_system_string_is_split_at_its_headings():
    before = "Intro.\n# Rules\nBe brief.\n# Status\nclean\n"
    after = "Intro.\n# Rules\nBe brief.\n# Status\n2 files changed\n"
    note = _cause(_bound(), _request(_turn(1), system=before), _request(_turn(1), system=after))
    assert "'# Status'" in note["cause"] and "Rules" not in note["cause"]


def test_changed_tools_say_added_removed_and_changed():
    def tool(name, text="Does a thing."):
        return {"name": name, "description": text, "input_schema": {}}

    note = _cause(
        _bound(),
        _request(_turn(1), tools=[tool("alpha"), tool("beta"), tool("gamma")]),
        _request(
            _turn(1), tools=[tool("alpha", "Does another thing."), tool("beta"), tool("delta")]
        ),
    )
    assert note["kind"] == "tools"
    assert "added delta" in note["cause"]
    assert "removed gamma" in note["cause"]
    assert "schema changed for alpha" in note["cause"]


def test_a_moved_cache_checkpoint_is_not_a_change():
    marked = _turn(1)
    marked[-1]["content"][0]["cache_control"] = {"type": "ephemeral", "ttl": "1h"}
    before = cw.claude_fingerprint(_request(marked))
    after = cw.claude_fingerprint(_request(_turn(2)))
    assert cw.compare(before, after).kind == "none"


def test_items_removed_from_the_end_are_named():
    change = cw.compare(
        cw.claude_fingerprint(_request(_turn(2))), cw.claude_fingerprint(_request(_turn(1)))
    )
    assert change.kind == "removed" and "last 2 input items" in change.summary


def test_an_unchanged_prompt_is_explained_by_the_gap(monkeypatch):
    clock = [1_000.0]
    monkeypatch.setattr(cw.time, "monotonic", lambda: clock[0])
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=40_000)
    seen = []
    for gap in (60, cw.GAP_SHORT_S + 60, cw.GAP_LONG_S + 60):
        clock[0] += gap
        usage = _call(adapter, _request(_turn(1)), cached=0, fresh=40_000, round_num=1)
        seen.append(usage.detail["cache_break"]["cause"])
    assert "provider side" in seen[0]
    assert "over 5 minutes" in seen[1]
    assert "over 60 minutes" in seen[2]


# ── Expected resets ──────────────────────────────────────────────────────────


def test_a_new_turn_is_a_reset_and_still_says_what_changed(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    _call(_bound(), _request(_turn(2)), cached=40_000)
    # The next user turn: a new adapter, the history rebuilt as text.
    adapter = _bound(new_turn=True)
    rebuilt = [
        {"role": "user", "content": "Read the notes, please."},
        {"role": "assistant", "content": "Here is what the notes say."},
        {"role": "user", "content": "Thanks. Now the second one."},
    ]
    usage = _call(adapter, _request(rebuilt), cached=3_000, fresh=30_000, round_num=0)

    assert "cache_break" not in usage.detail
    assert usage.detail["cache_reset"]["reason"] == "turn start"
    assert usage.detail["cache_reset"]["kind"] == "item"
    assert not _breaks(caplog)
    [line] = [r for r in caplog.records if r.getMessage().startswith(cw.LOG_RESET)]
    assert line.levelno == logging.INFO
    assert "input item 1 of 5 changed" in line.getMessage()
    # The reset covers one call: the same loss on the next call is a break.
    again = _call(adapter, _request(rebuilt), cached=0, fresh=33_000, round_num=1)
    assert "cache_break" in again.detail


def test_an_announced_reset_covers_the_next_call_of_that_session_only(caplog):
    mine, other = _bound("s-1"), _bound("s-2")
    for adapter in (mine, other):
        _call(adapter, _request(_turn(2)), cached=40_000)
    cw.expect_reset("s-1", "summary compaction (pressure)")
    summary = [{"role": "user", "content": "[Summary of the earlier conversation]"}]
    assert (
        "cache_reset" in _call(mine, _request(summary), cached=0, fresh=9_000, round_num=1).detail
    )
    assert (
        "cache_break" in _call(other, _request(summary), cached=0, fresh=9_000, round_num=1).detail
    )
    assert len(_breaks(caplog)) == 1


def test_a_summary_compaction_announces_itself(monkeypatch):
    from server.chat import compaction

    summary = [{"role": "user", "content": "[Summary]"}]

    async def strategies(messages, *a, **k):
        return summary, "ok", ""

    monkeypatch.setattr(compaction, "_compact_strategies", strategies)
    adapter = _bound()
    _call(adapter, _request(_turn(2)), cached=40_000)
    out = asyncio.run(compaction.compact_messages_with_claude(_turn(2), "m", session_id="s-1"))
    assert out is summary
    usage = _call(adapter, _request(summary), cached=0, fresh=9_000, round_num=1)
    assert usage.detail["cache_reset"]["reason"].startswith("summary compaction")


def test_keys_are_apart_by_scope_model_and_source():
    chat = _bound()
    agent = _Adapter()
    cw.bind(agent, session_id="s-1", scope_id="agent-7", source="agent", new_turn=True)
    _call(chat, _request(_turn(2)), cached=40_000)
    # The agent's own first call shares the session id and starts cold.
    assert _call(agent, _request(_turn(1)), cached=0, fresh=9_000).detail is None


def test_the_learning_review_is_compared_with_the_turn_it_replays():
    from server.memory.review_fork import REVIEW_TURN_BASE

    adapter = _bound()
    turn = _turn(2)
    _call(adapter, _request(turn), cached=40_000, round_num=3)
    review = [*turn, {"role": "user", "content": "What is worth remembering?"}]
    usage = _call(adapter, _request(review), cached=0, fresh=41_000, round_num=REVIEW_TURN_BASE)
    assert usage.detail["cache_break"]["cause"].startswith("prompt unchanged")


def test_tracked_keys_are_bounded():
    for i in range(cw.MAX_KEYS + 5):
        _call(_bound(f"s-{i}"), _request(_turn(1)), cached=10)
    assert len(cw._states) == cw.MAX_KEYS
    assert ("s-0", "demo-model", "chat") not in cw._states


# ── What a break leaves behind ───────────────────────────────────────────────


def _picture_turn():
    turn = _turn(1)
    turn[2]["content"][0]["content"] = [
        {"type": "text", "text": "The chart."},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "QUJD" * 5_000},
        },
    ]
    return turn


def test_a_break_writes_a_diff_file_without_pictures():
    adapter = _bound()
    _call(adapter, _request(_picture_turn()), cached=40_000)
    later = _picture_turn()
    later[2]["content"][0]["content"] = "[picture removed for compaction]"
    usage = _call(adapter, _request(later), cached=0, fresh=20_000, round_num=1)

    note = usage.detail["cache_break"]
    assert "tool_result with image" in note["cause"]
    path = os.path.join(cw.diff_folder(), note["file"])
    text = open(path, encoding="utf-8").read()
    assert "== previous call (round 0) ==" in text and "== this call (round 1) ==" in text
    assert "-" in text and "+" in text and "picture removed for compaction" in text
    assert "QUJDQUJD" not in text
    assert len(text) < 4 * cw.PART_TEXT_CAP


def test_only_the_newest_diff_files_are_kept(monkeypatch):
    monkeypatch.setattr(cw, "KEEP_DIFF_FILES", 3)
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=40_000)
    names = []
    for n in range(6):
        usage = _call(adapter, _request(_turn(1)), cached=0, fresh=40_000, round_num=n + 1)
        names.append(usage.detail["cache_break"]["file"])
    assert sorted(os.listdir(cw.diff_folder())) == sorted(names[-3:])


def test_a_large_picture_is_encoded_once_for_the_hash():
    class Counted(str):
        encodes = 0

        def encode(self, *a, **k):
            Counted.encodes += 1
            return super().encode(*a, **k)

    turn = _picture_turn()
    turn[2]["content"][0]["content"][1]["source"]["data"] = Counted("QUJD" * 5_000)
    adapter = _bound()
    _call(adapter, _request(turn), cached=40_000)
    _call(adapter, _request(turn), cached=40_000, round_num=1)
    assert Counted.encodes == 2  # once per request sent


def test_breaks_reach_the_cost_log_per_session():
    from server.costs import tracker

    adapter = _bound()
    first = _call(adapter, _request(_turn(1)), cached=40_000)
    broke = _call(adapter, _request(_turn(1)), cached=0, fresh=40_000, round_num=1)
    for n, usage in enumerate((first, broke)):
        tracker.record_turn(
            "s-1",
            n,
            "demo-model",
            usage.input_tokens,
            usage.output_tokens,
            cache_read_tokens=usage.cache_read_tokens,
            source="chat",
            detail=usage.detail,
        )
    tracker.record_turn("s-2", 0, "demo-model", 10, 1, source="chat")

    assert tracker.get_session_cache_breaks("s-1") == {
        "breaks": 1,
        "tokens_lost": broke.detail["cache_break"]["lost"],
        "resets": 0,
        "reset_tokens_lost": 0,
    }
    assert tracker.get_session_cache_breaks("s-2")["breaks"] == 0


def test_a_fault_inside_the_watch_never_reaches_the_turn(monkeypatch, caplog):
    adapter = _bound()
    _call(adapter, _request(_turn(1)), cached=40_000)

    def boom(*a, **k):
        raise RuntimeError("watch bug")

    cw.sent(adapter, 1, boom)  # the fingerprint fails
    usage = Usage(input_tokens=40_000)
    assert cw.received(adapter, usage, 1) is usage
    monkeypatch.setattr(cw, "compare", boom)
    cw.sent(adapter, 2, lambda known: cw.claude_fingerprint(_request(_turn(1)), known))
    assert cw.received(adapter, usage, 2) is usage
    assert any("cache watch" in r.getMessage() for r in caplog.records)


def test_an_adapter_no_turn_bound_is_left_alone():
    adapter = _Adapter()
    cw.sent(adapter, 0, lambda known: cw.claude_fingerprint(_request(_turn(1)), known))
    usage = Usage(input_tokens=40_000)
    assert cw.received(adapter, usage, 0) is usage
    assert not cw._states


# ── The prefix contract, through the real request builders ───────────────────

_NOTE = "Dana and Miles are from my team"
_HISTORY = [
    {"role": "user", "content": "Which files did we look at yesterday?"},
    {"role": "assistant", "content": "Two: the plan and the budget sheet."},
]


def _assert_prefix(prints):
    """Every request is a byte-identical prefix of the next one."""
    assert len(prints) >= 3
    for before, after in zip(prints, prints[1:], strict=False):
        change = cw.compare(before, after)
        assert change.kind == "none", change.summary
        assert len(after.items) > len(before.items)
        assert after.chain[: len(before.chain)] == before.chain


def _watch_was_quiet(caplog):
    return not [
        r for r in caplog.records if r.getMessage().startswith(("[cache drift]", "[cache break]"))
    ]


def test_claude_rounds_send_a_byte_identical_prefix(monkeypatch, caplog):
    # A tool call, its result, a note the user sends mid-turn (a reminder on
    # the result message), a second tool call, then the answer.
    from server.chat.engine import midturn_inbox
    from tests.golden_harness import (
        FakeBedrockClient,
        msg_end,
        msg_start,
        run_chat_turn,
        text_block,
        tool_use_block,
    )

    caplog.set_level(logging.INFO, logger=LOGGER)
    call = {"filename": "x.md", "question": "?"}
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("tu_1", "analyze_document", call),
                lambda: midturn_inbox.push("golden-session", _NOTE),
                *msg_end(stop_reason="tool_use"),
            ],
            [
                msg_start(),
                *text_block("One more look."),
                *tool_use_block("tu_2", "analyze_document", {**call, "question": "who?"}, index=1),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("Nothing attached."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "read my file", "history": _HISTORY})

    assert lines[-1] == "[DONE]"
    assert _NOTE in json.dumps(client.requests[1]["messages"][-1])
    _assert_prefix([cw.claude_fingerprint(body) for body in client.requests])
    # The watch saw the same three calls and found nothing to report.
    [state] = cw._states.values()
    assert state.calls == 3 and _watch_was_quiet(caplog)


def test_gpt_rounds_send_a_byte_identical_prefix(monkeypatch, caplog):
    import server.openai_bedrock.runtime as oai
    from server.chat.engine import midturn_inbox
    from tests.golden_harness import run_chat_turn
    from tests.test_engine_openai import FakeEvent, _completed

    caplog.set_level(logging.INFO, logger=LOGGER)

    def tool_call(n):
        return [
            FakeEvent(
                type="response.output_item.added",
                item=FakeEvent(
                    type="function_call", id=f"i{n}", call_id=f"c{n}", name="analyze_document"
                ),
            ),
            FakeEvent(
                type="response.function_call_arguments.done",
                item_id=f"i{n}",
                arguments='{"filename": "x.md", "question": "?"}',
            ),
        ]

    rounds = [
        [*tool_call(1), lambda: midturn_inbox.push("golden-session", _NOTE), _completed()],
        [
            FakeEvent(type="response.reasoning_summary_text.delta", delta="thinking it over"),
            *tool_call(2),
            _completed(),
        ],
        [FakeEvent(type="response.output_text.delta", delta="Nothing attached."), _completed()],
    ]
    captured = []

    class Stream:
        def __init__(self, events):
            self._events = events

        async def __aiter__(self):
            for event in self._events:
                if callable(event):
                    event()
                else:
                    yield event

        async def close(self):
            pass

    async def create(**request):
        captured.append(request)
        return Stream(rounds.pop(0))

    fake = types.SimpleNamespace(responses=types.SimpleNamespace(create=create))
    monkeypatch.setattr(oai, "build_client", lambda region: fake)
    monkeypatch.setattr(oai, "region_for", lambda mk: "us-east-1")

    class NoBedrock:
        def __getattr__(self, name):
            raise AssertionError("a GPT turn must not call Bedrock Claude")

    lines = run_chat_turn(
        monkeypatch,
        NoBedrock(),
        {"model": "gpt6.2-astra", "question": "read my file", "history": _HISTORY},
    )

    assert lines[-1] == "[DONE]"
    assert _NOTE in json.dumps(captured[1]["input"])
    _assert_prefix([cw.responses_fingerprint(request) for request in captured])
    # The cache key and every setting hold for the whole turn.
    assert (
        len({json.dumps(cw.responses_fingerprint(r).settings, sort_keys=True) for r in captured})
        == 1
    )
    [state] = cw._states.values()
    assert state.calls == 3 and _watch_was_quiet(caplog)


def test_answering_a_card_continues_on_the_same_prefix(monkeypatch):
    # A question card stops the turn. The answer comes back in a new request,
    # and the turn goes on with the adapter it paused with: the system text
    # and settings of its first round are sent again unchanged, although the
    # text that is rebuilt per request (here: what memory recalls) moved on.
    from server.chat.engine.pause import paused_sessions
    from tests.golden_harness import (
        FakeBedrockClient,
        msg_end,
        msg_start,
        run_chat_turn,
        text_block,
        tool_use_block,
    )

    paused_sessions.clear()
    recalled = iter(["Recalled: the demo plan.", "Recalled: something else."])

    def split(**kwargs):
        return "Fixed rules. " * 400, next(recalled)

    monkeypatch.setattr("server.prompts.build_system_prompt_split", split)
    client = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block(
                    "tu_q", "ask_user_question", {"question": "Which env?", "options": ["a", "b"]}
                ),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("Going with a."), *msg_end()],
        ]
    )
    run_chat_turn(monkeypatch, client, {"question": "deploy"})
    assert "golden-session" in paused_sessions
    run_chat_turn(
        monkeypatch,
        client,
        {"question": "", "approved_tool_result": {"tool_use_id": "tu_q", "content": "a"}},
    )

    before, after = (cw.claude_fingerprint(body) for body in client.requests)
    assert cw.compare(before, after).kind == "none"
    assert [s.text for s in after.sections][1] == "Recalled: the demo plan."
    assert len(after.items) > len(before.items)
