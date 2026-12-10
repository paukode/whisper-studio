"""A chat request sent before a Clear is refused (server/chat/request_rev.py).

The request carries the history_rev of the chat the client held. When it
arrives after a Clear raised the stored revision, nothing of it may be queued
into the running turn, start a turn, reach a model, or be stored or published
with the turn that replaced the cleared one. A request of the current
revision still steers the running turn or starts a new one.
"""

import asyncio
import json
import time
import uuid

import pytest
from fastapi.responses import JSONResponse

import server.infrastructure.sessions as S
from server.chat import request_rev, routes, stream_slot, turn_end_compaction
from server.chat.engine import midturn_inbox
from tests.local_chat_stack import LOCAL_KEY, FakeRequest, client, install_local_stack
from tests.session_helpers import history_of, seed
from tests.test_turn_end_replaced_turn import (
    SUMMARY,
    _clear_and_reset,
    _Model,
    _run,
    _Summaries,
    _text,
    _turn,
)

OLD_ROW = {"id": "u-old", "role": "user", "content": "the cleared plan"}
STALE = "words typed before the clear"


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


@pytest.fixture
def summaries(monkeypatch) -> _Summaries:
    return _Summaries(monkeypatch)


def _cleared_session() -> str:
    """A chat at revision 0 that a Clear took to revision 1."""
    sid = f"stale-{uuid.uuid4()}"
    seed(sid, history=[OLD_ROW])
    _clear_and_reset(sid)
    assert S.load_session(sid).history_rev == 1
    return sid


def _refused(answer) -> bool:
    if not isinstance(answer, JSONResponse) or answer.status_code != 409:
        return False
    data = json.loads(answer.body)
    return data["error_code"] == request_rev.STALE_HISTORY and data["history_rev"] == 1


@pytest.mark.parametrize("midturn", [False, True])
def test_a_request_from_before_the_clear_never_reaches_the_replacement_turn(
    summaries, published, midturn
):
    """Clause 1: the replacement turn runs when the old request arrives."""
    sid = _cleared_session()
    new = _Model("new answer", hold=True)
    stale = {"question": STALE, "session_id": sid, "history": [OLD_ROW], "history_rev": 0}
    current = {"question": "steer now", "session_id": sid, "midturn": True, "history_rev": 1}
    if midturn:
        stale = {"question": STALE, "session_id": sid, "midturn": True, "history_rev": 0}

    async def go():
        token = time.monotonic()
        turn_b = asyncio.create_task(_run(_turn(sid, new, "the new plan", token, 1)))
        await new.entered.wait()
        assert stream_slot.is_live(sid)
        assert _refused(await routes.chat_endpoint(FakeRequest(stale)))
        assert not midturn_inbox.has_pending(sid)
        # Clause 3: a message of the current revision still steers the turn.
        answer = await routes.chat_endpoint(FakeRequest(current))
        assert json.loads(answer.body) == {"queued_into_running_turn": True}
        new.gate.set()
        assert (await turn_b).endswith("data: [DONE]\n\n")
        await turn_end_compaction._running[sid].task

    try:
        asyncio.run(go())
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)

    assert len(new.requests) == 2
    assert not any(STALE in text for text in new.requests)
    assert "steer now" in new.requests[1]
    (context,) = summaries.calls
    assert STALE not in _text(context) and "the cleared plan" not in _text(context)
    rows = [r for r in history_of(sid) if r["role"] == "compact_summary"]
    assert [r["content"] for r in rows] == [SUMMARY]
    assert STALE not in json.dumps(history_of(sid))
    assert published and STALE not in json.dumps(published)


def _post(sid: str, question: str, history_rev: int):
    return client().post(
        "/api/chat",
        json={
            "question": question,
            "session_id": sid,
            "history": [OLD_ROW],
            "model": LOCAL_KEY,
            "history_rev": history_rev,
        },
    )


def test_a_request_from_before_the_clear_starts_no_turn(monkeypatch):
    """Clause 2: no turn runs when the old request arrives."""
    stack = install_local_stack(monkeypatch)
    sid = _cleared_session()
    before = S.load_session(sid)
    try:
        r = _post(sid, STALE, 0)
        assert r.status_code == 409
        assert r.json()["error_code"] == request_rev.STALE_HISTORY
        assert r.json()["history_rev"] == 1
        assert stack.requests == [] and stack.turns["started"] == 0
        assert sid not in stream_slot.active_streams
        assert not midturn_inbox.has_pending(sid)
        after = S.load_session(sid)
        assert (after.chat_history, after.history_rev) == (before.chat_history, 1)
        assert sid not in turn_end_compaction._running
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)


def test_a_request_of_the_current_revision_starts_its_turn(monkeypatch):
    """Clause 3: a new turn of the current revision runs as before."""
    stack = install_local_stack(monkeypatch)
    sid = _cleared_session()
    try:
        r = _post(sid, "a new question", 1)
        assert r.status_code == 200 and "Hi there!" in r.text
        assert "a new question" in json.dumps(stack.requests[0]["messages"])
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)


def test_a_request_with_no_revision_counts_as_revision_zero(monkeypatch):
    stack = install_local_stack(monkeypatch)
    sid = _cleared_session()
    try:
        r = client().post(
            "/api/chat", json={"question": STALE, "session_id": sid, "model": LOCAL_KEY}
        )
        assert r.status_code == 409 and stack.requests == []
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)


def test_a_message_queued_before_the_clear_is_dropped_by_its_reset():
    """A message the old turn accepted is gone after the Clear and its reset:
    the replacement turn's inbox starts empty."""
    sid = f"stale-{uuid.uuid4()}"
    seed(sid, history=[OLD_ROW])
    try:
        stream_slot.claim(sid, time.monotonic(), fresh=True)
        assert midturn_inbox.push(sid, STALE)
        _clear_and_reset(sid)
        assert not midturn_inbox.has_pending(sid)
        stream_slot.claim(sid, time.monotonic(), fresh=True)
        assert not midturn_inbox.has_pending(sid)
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
