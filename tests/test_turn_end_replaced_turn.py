"""A turn that was replaced leaves nothing in the chat of the turn after it
(server/chat/turn_end_compaction.py, server/chat/engine/midturn_inbox.py).

A turn carries its own source (its id, the revision of the chat and the rows
of its history) and the token it holds the session's slot with. When a Clear
and a reset took the session from it and a new turn started, the old turn
still runs to its end. At that end it must not read the inbox of the new
turn, must not stop or take the summary of the new turn, and must write no
row and send no event.
"""

import asyncio
import uuid

import pytest

import server.infrastructure.sessions as S
from server.chat import stream_slot, turn_end_compaction
from server.chat.engine import midturn_inbox
from server.chat.engine.events import RoundResult, TextDelta, Usage
from server.chat.engine.policy import TurnPolicy
from server.chat.engine.runner import TurnContext, run_turn
from server.chat.session_reset import reset_turn_state
from tests.session_helpers import history_of, seed, set_history

SUMMARY = "[Context summary of earlier conversation]\nShort."
OLD_TOKEN, NEW_TOKEN = 1.0, 2.0


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    import server.tool_executor as TE

    monkeypatch.setattr(S, "_session_locks", {})
    turn_end_compaction._running.clear()

    async def fake_batch(tool_uses, **kw):
        return list(tool_uses)

    async def fake_process(states, **kw):
        results = [{"type": "tool_result", "tool_use_id": t["id"], "content": "ok"} for t in states]
        return (results, [], False, False)

    monkeypatch.setattr(TE, "execute_tool_batch", fake_batch)
    monkeypatch.setattr(TE, "process_tool_results", fake_process)
    yield
    turn_end_compaction._running.clear()


@pytest.fixture
def published(monkeypatch):
    from server.agents.event_bus import event_bus

    got: list = []
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: got.append((sid, ev)))
    return got


class _Summaries:
    """Stands in for the summary model call. ``gate`` holds a call open."""

    def __init__(self, monkeypatch):
        self.calls: list[list] = []
        self.gate: asyncio.Event | None = None
        monkeypatch.setattr("server.chat.compaction.compact_on_request", self._compact)

    async def _compact(self, messages, model_key, session_id, note="", trigger="manual"):
        self.calls.append(messages)
        if self.gate is not None:
            await self.gate.wait()
        return SUMMARY, 400_000, 2_000


@pytest.fixture
def summaries(monkeypatch) -> _Summaries:
    return _Summaries(monkeypatch)


class _Model:
    """Two rounds: a tool call, then the answer. ``hold`` stops the first
    round until the test lets it go. Keeps the text of each request."""

    provider = "test"

    def __init__(self, answer: str, *, hold: bool = False):
        self.answer = answer
        self.requests: list[str] = []
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        if not hold:
            self.gate.set()

    async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
        self.requests.append(_text(messages))
        self.entered.set()
        await self.gate.wait()
        usage = Usage(input_tokens=312_000)
        if round_num == 0:
            content = [{"type": "tool_use", "id": f"tu-{self.answer}", "name": "echo", "input": {}}]
            yield RoundResult(stop_reason="tool_use", content=content, usage=usage)
            return
        yield TextDelta(text=self.answer)
        content = [{"type": "text", "text": self.answer}]
        yield RoundResult(stop_reason="end_turn", content=content, usage=usage)


def _text(messages) -> str:
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            out.append(content)
        elif isinstance(content, list):
            out.extend(str(b.get("text") or b.get("content") or "") for b in content)
    return "\n".join(out)


def _turn(sid: str, model: _Model, question: str, token: float, history_rev: int) -> TurnContext:
    """What the route does for a new chat turn: the slot, then the source."""
    stream_slot.claim(sid, token, fresh=True)
    return TurnContext(
        cost_source="chat",
        session_id=sid,
        model_key="k",
        model_id="k",
        messages=[{"role": "user", "content": question}],
        adapter=model,
        policy=TurnPolicy(max_rounds=4, completion_gate=False),
        loop=None,
        executor=None,
        tool_exec_model_id="",
        midturn_inbox=True,
        slot_token=token,
        turn_source=turn_end_compaction.bind_source(history_rev, []),
    )


async def _run(ctx: TurnContext) -> str:
    return "".join([chunk async for chunk in run_turn(ctx)])


def _clear_and_reset(sid: str) -> None:
    """Clear of the chat, as the versions route does it: the stored chat is a
    new revision, the summary that runs stops, the turn state is dropped."""

    def change(session):
        session.chat_history = []
        session.history_rev += 1

    S.update_session(sid, change)
    turn_end_compaction.cancel(sid)
    reset_turn_state(sid)


def _summary_rows(sid: str) -> list[dict]:
    return [r for r in history_of(sid) if r["role"] == "compact_summary"]


def _new_session() -> str:
    sid = f"replaced-{uuid.uuid4()}"
    seed(sid, history=[{"id": "u-old", "role": "user", "content": "the old plan"}])
    return sid


def _result_for_the_new_turn(sid: str) -> None:
    payload = {"task_id": "task-new", "row_ids": ["t-new"]}
    assert midturn_inbox.push(
        sid, "output of the new command", kind=midturn_inbox.TASK_REPORT, payload=payload
    )


def test_an_old_turn_that_ends_after_a_clear_leaves_the_new_turn_alone(summaries, published):
    sid = _new_session()
    old, new = _Model("old answer", hold=True), _Model("new answer")

    async def go():
        # Turn A stops in its first model call.
        turn_a = asyncio.create_task(_run(_turn(sid, old, "the old plan", OLD_TOKEN, 0)))
        await old.entered.wait()
        # Clear and reset, then turn B starts and something lands in its inbox.
        _clear_and_reset(sid)
        ctx_b = _turn(sid, new, "the new plan", NEW_TOKEN, 1)
        set_history(sid, [{"id": "u-new", "role": "user", "content": "the new plan"}])
        _result_for_the_new_turn(sid)

        # A runs to its end: a tool round, the read of the inbox, its answer,
        # the close of the inbox and the handoff of its context.
        old.gate.set()
        assert (await turn_a).endswith("data: [DONE]\n\n")
        await asyncio.sleep(0)
        assert len(old.requests) == 2
        assert not any("output of the new command" in text for text in old.requests)
        assert sid not in turn_end_compaction._running
        assert summaries.calls == [] and published == []
        assert _summary_rows(sid) == []
        # The inbox of B is as it was: open, with its entry.
        assert midturn_inbox.has_pending(sid, NEW_TOKEN)
        assert midturn_inbox.push(sid, "") is True

        # B reads its inbox and ends with one summary of its own history.
        assert (await _run(ctx_b)).endswith("data: [DONE]\n\n")
        assert "output of the new command" in new.requests[1]
        await turn_end_compaction._running[sid].task

    try:
        asyncio.run(go())
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)

    (context,) = summaries.calls
    assert "the new plan" in _text(context) and "new answer" in _text(context)
    assert "old" not in _text(context)
    (row,) = _summary_rows(sid)
    assert row["content"] == SUMMARY
    ((_, event),) = [(s, e) for s, e in published if e.get("type") == "compact_summary"]
    assert event["row"] == row and event["history_rev"] == 1


def test_an_old_turn_does_not_stop_the_summary_of_the_new_turn(summaries, published):
    sid = _new_session()
    old, new = _Model("old answer", hold=True), _Model("new answer")

    async def go():
        turn_a = asyncio.create_task(_run(_turn(sid, old, "the old plan", OLD_TOKEN, 0)))
        await old.entered.wait()
        _clear_and_reset(sid)
        ctx_b = _turn(sid, new, "the new plan", NEW_TOKEN, 1)
        set_history(sid, [{"id": "u-new", "role": "user", "content": "the new plan"}])
        # B ends first. Its summary still runs when A ends.
        summaries.gate = asyncio.Event()
        await _run(ctx_b)
        stream_slot.release(sid, NEW_TOKEN, stopped=False)
        summary_b = turn_end_compaction._running[sid].task
        await asyncio.sleep(0)

        old.gate.set()
        await turn_a
        await asyncio.sleep(0)
        assert turn_end_compaction._running[sid].task is summary_b
        assert not summary_b.done()
        summaries.gate.set()
        await summary_b

    try:
        asyncio.run(go())
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)

    assert len(summaries.calls) == 1 and "old" not in _text(summaries.calls[0])
    assert len(_summary_rows(sid)) == 1
    assert len([e for _, e in published if e.get("type") == "compact_summary"]) == 1


def test_a_turn_that_lost_the_slot_reads_and_closes_nothing():
    sid = f"lost-{uuid.uuid4()}"
    try:
        stream_slot.claim(sid, OLD_TOKEN, fresh=True)
        stream_slot.claim(sid, NEW_TOKEN, fresh=True)
        midturn_inbox.push(sid, "for the new turn")
        assert midturn_inbox.drain(sid, OLD_TOKEN) == []
        assert midturn_inbox.has_pending(sid, OLD_TOKEN) is False
        assert midturn_inbox.has_user_message(sid, OLD_TOKEN) is False
        assert midturn_inbox.close_if_empty(sid, OLD_TOKEN) is True
        assert midturn_inbox.close_and_take(sid, OLD_TOKEN) == []
        assert midturn_inbox.close_and_announce(sid, OLD_TOKEN) == []
        # Nothing was closed and nothing was taken.
        assert midturn_inbox.push(sid, "and one more") is True
        assert [e.text for e in midturn_inbox.drain(sid, NEW_TOKEN)] == [
            "for the new turn",
            "and one more",
        ]
        # After a reset nobody holds the session: the old turn still gets nothing.
        reset_turn_state(sid)
        midturn_inbox.push(sid, "after the reset")
        assert midturn_inbox.drain(sid, OLD_TOKEN) == []
        assert midturn_inbox.has_pending(sid)
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)


def test_an_older_source_never_stops_the_summary_of_a_newer_one(monkeypatch):
    async def wait_forever(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(turn_end_compaction, "_summarize", wait_forever)
    context = [{"role": "user", "content": "build"}]

    async def go():
        older = turn_end_compaction.bind_source(0, [])
        newer = turn_end_compaction.bind_source(0, [])
        running = turn_end_compaction.start("s-order", newer, context, "k", 312_000, "")
        await asyncio.sleep(0)
        assert turn_end_compaction.start("s-order", older, context, "k", 312_000, "") is None
        assert not running.cancelled() and not running.done()
        assert turn_end_compaction._running["s-order"].task is running
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    asyncio.run(go())
