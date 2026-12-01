"""What the tool phase of a round tells the tools and the paused store about
the history (server/chat/engine/tool_rounds.py).
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from server import file_state
from server.chat import compaction, result_store
from server.chat.engine.context import TurnContext
from server.chat.engine.pause import paused_sessions
from server.chat.engine.policy import TurnPolicy
from server.chat.engine.tool_rounds import ToolRound, run_tool_round
from server.chat.resume import resume_messages

SID = "round-history-state"
NUMBERED = "    1\talpha\n    2\tbeta"


def _history():
    return [
        {"role": "user", "content": "look at the notes"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "a", "name": "ws_read_file", "input": {"path": "n.md"}}
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "a", "content": NUMBERED}],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "b", "name": "ws_run_command", "input": {"command": "x"}}
            ],
        },
    ]


def _round(monkeypatch, messages, *, pending, content="ok"):
    import server.tool_executor as TE

    seen = {}

    async def fake_batch(tool_uses, **kw):
        seen["reads"] = file_state.reads_in_context.get()
        return list(tool_uses)

    async def fake_process(states, **kw):
        results = [
            {"type": "tool_result", "tool_use_id": t["id"], "content": content} for t in states
        ]
        return (results, [], pending, False)

    monkeypatch.setattr(TE, "execute_tool_batch", fake_batch)
    monkeypatch.setattr(TE, "process_tool_results", fake_process)
    ctx = TurnContext(
        cost_source="chat",
        session_id=SID,
        model_key="k",
        model_id="k",
        messages=messages,
        adapter=SimpleNamespace(provider="anthropic"),
        policy=TurnPolicy(max_rounds=4, completion_gate=False),
        loop=None,
        executor=None,
        tool_exec_model_id="",
        memory_hooks=lambda msgs: None,
    )
    outcome = ToolRound()
    tool_uses = [b for b in messages[-1]["content"] if b["type"] == "tool_use"]

    async def go():
        async for _ in run_tool_round(
            ctx, messages, tool_uses, outcome, tool_schemas={}, scope_id=SID, round_num=1
        ):
            pass

    asyncio.run(go())
    return seen, outcome


def test_the_batch_knows_which_reads_the_conversation_still_holds(monkeypatch):
    seen, _ = _round(monkeypatch, _history(), pending=True)
    paused_sessions.pop(SID, None)
    assert seen["reads"] == frozenset({("n.md", 1, None)})
    # Outside a batch nothing is known, so no read is ever called a repeat.
    assert file_state.reads_in_context.get() is None


def test_a_cleared_result_is_no_longer_a_read_the_batch_knows(monkeypatch):
    messages = _history()
    messages[2]["content"][0]["content"] = compaction.RESULT_CLEARED
    seen, _ = _round(monkeypatch, messages, pending=True)
    paused_sessions.pop(SID, None)
    assert seen["reads"] == frozenset()


def test_a_pause_records_when_the_model_last_spoke(monkeypatch):
    before = time.time()
    _, outcome = _round(monkeypatch, _history(), pending=True)
    paused = paused_sessions.pop(SID)
    assert outcome.paused
    assert before <= paused["paused_at"] <= time.time()


def _many_results(count):
    messages = [{"role": "user", "content": "go"}]
    for i in range(count):
        messages.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"t{i}", "name": "ws_grep", "input": {}}],
            }
        )
        messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": f"hit {i}"}],
            }
        )
    messages.append(
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "card", "name": "ws_run_command", "input": {}}],
        }
    )
    return messages


def _continue(paused, answer, monkeypatch, tmp_path):
    """The continuation's history, as server/chat/routes.py builds it."""
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path))
    messages = resume_messages([], [{"tool_use_id": "card", "content": answer}], paused)
    result_store.cap_answers(SID, messages)
    return compaction.clear_idle_tool_results(messages, time.time() - paused["paused_at"])


def _paused(age_seconds):
    placeholder = {"type": "tool_result", "tool_use_id": "card", "content": "[Not executed]"}
    return {
        "messages": _many_results(compaction.KEEP_TOOL_RESULTS + 3),
        "pending_tool_results": [placeholder],
        "paused_at": time.time() - age_seconds,
    }


def test_a_card_answered_soon_changes_no_earlier_result(monkeypatch, tmp_path):
    paused = _paused(30)
    earlier = [dict(m) for m in paused["messages"]]
    out = _continue(paused, "Done.", monkeypatch, tmp_path)
    assert out[: len(earlier)] == earlier
    assert out[-1]["content"][0]["content"] == "Done."


def test_a_card_answered_after_the_idle_time_clears_old_results_and_keeps_the_answer(
    monkeypatch, tmp_path
):
    paused = _paused(compaction.IDLE_CLEAR_SECONDS + 5)
    out = _continue(paused, "Done.", monkeypatch, tmp_path)
    texts = [
        b["content"]
        for m in out
        if isinstance(m["content"], list)
        for b in m["content"]
        if b["type"] == "tool_result"
    ]
    assert texts[-1] == "Done."
    assert texts.count(compaction.RESULT_CLEARED) == len(texts) - compaction.KEEP_TOOL_RESULTS
    assert compaction.sanitize_tool_pairs(out) == out


def test_a_cards_large_output_is_capped_when_it_enters_the_history(monkeypatch, tmp_path):
    big = "o" * (result_store.SHELL_CAP + 1)
    out = _continue(_paused(1), big, monkeypatch, tmp_path)
    assert out[-1]["content"][0]["content"].startswith(result_store.SAVED_PREFIX)
