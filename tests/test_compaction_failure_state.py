"""A failed compaction preserves saved history and closes its live inbox safely."""

import asyncio
import copy

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.chat import compaction
from server.chat.engine import midturn_inbox
from server.chat.engine.policy import TurnPolicy
from server.chat.engine.runner import TurnContext, run_turn
from server.infrastructure.sessions import router as sessions_router
from tests.test_compaction_failure_paths import _Adapter, _assert_failed_once, _history, _run


def test_compaction_failure_never_replaces_saved_session_history(monkeypatch):
    app = FastAPI()
    app.include_router(sessions_router)
    client = TestClient(app)
    session_id = "preserve-compaction-history"
    history = _history()
    response = client.put(
        f"/api/sessions/{session_id}",
        json={
            "id": session_id,
            "title": "Keep this conversation",
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
            "chatHistory": history,
            "segments": [],
            "speakerNames": {},
        },
    )
    assert response.status_code == 200
    stored_before = client.get(f"/api/sessions/{session_id}").json()
    # Every stored row gets an id; the rows are otherwise as saved.
    assert all(row["id"] for row in stored_before["chatHistory"])
    assert [
        {k: v for k, v in row.items() if k != "id"} for row in stored_before["chatHistory"]
    ] == history

    async def fail(*args, **kwargs):
        raise compaction.CompactionError()

    monkeypatch.setattr(compaction, "compact_messages_with_claude", fail)
    current = copy.deepcopy(history)
    frames = _run(_Adapter("overflow"), current, session_id=session_id)
    _assert_failed_once(frames)
    assert current == history
    stored_after = client.get(f"/api/sessions/{session_id}").json()
    assert stored_after["chatHistory"] == stored_before["chatHistory"]
    assert stored_after["title"] == stored_before["title"]


def test_message_received_during_failed_compaction_is_announced_before_done(monkeypatch):
    session_id = "compaction-late-message"
    notifications = []
    midturn_inbox.clear(session_id)
    monkeypatch.setattr(
        "server.notifications.record_notification", lambda **values: notifications.append(values)
    )

    async def fail(*args, **kwargs):
        assert midturn_inbox.push(session_id, "Do not lose this message")
        raise compaction.CompactionError()

    monkeypatch.setattr(compaction, "compact_messages_with_claude", fail)
    history = _history()
    original = copy.deepcopy(history)
    adapter = _Adapter("overflow")

    async def run():
        context = TurnContext(
            session_id=session_id,
            model_key="haiku",
            model_id="global.anthropic.claude-haiku-4-5-20251001-v1:0",
            messages=history,
            adapter=adapter,
            policy=TurnPolicy(max_rounds=20, completion_gate=False),
            loop=asyncio.get_running_loop(),
            executor=None,
            cost_source="chat",
            tool_catalog=lambda: ([], None),
            midturn_inbox=True,
        )
        return [frame async for frame in run_turn(context)]

    try:
        frames = asyncio.run(run())
        _assert_failed_once(frames)
        assert midturn_inbox.UNANSWERED in "".join(frames[:-1])
        assert not midturn_inbox.has_pending(session_id)
        assert not midturn_inbox.push(session_id, "This belongs to the next turn")
        assert history == original
        assert len(adapter.requests) == 1
        assert len(notifications) == 1
        assert notifications[0]["message"] == midturn_inbox.UNANSWERED
    finally:
        midturn_inbox.clear(session_id)
