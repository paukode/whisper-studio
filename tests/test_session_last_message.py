"""The session list carries ``lastMessageAt``: the time of the newest user or
assistant message of each session. Only a message moves it; a rename or a
flag change does not. Sessions an older checkout indexed get it from the
newest message in their file (migration 037)."""

import importlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.infrastructure import session_store, sessions
from server.infrastructure.session_store import Session
from server.infrastructure.sessions import router as sessions_router

backfill = importlib.import_module("server.migrations.037_session_last_message_at")

FIRST = "2026-12-01T09:00:00.000Z"
REPLY = "2026-12-01T09:00:05.000Z"
LATER = "2026-12-03T14:30:00.000Z"


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(sessions_router)
    return TestClient(app)


def _messages(*stamps: str) -> list[dict]:
    roles = ("user", "assistant")
    return [
        {"id": f"m{i}", "role": roles[i % 2], "content": f"row {i}", "timestamp": at}
        for i, at in enumerate(stamps)
    ]


def _save(client, sid: str, history: list[dict], **over) -> None:
    body = {
        "id": sid,
        "title": "Plan the trip",
        "createdAt": "2026-11-30T08:00:00.000Z",
        "updatedAt": "2026-11-30T08:00:00.000Z",
        "chatHistory": history,
        "segments": [],
        "speakerNames": {},
        "workspacePath": "",
        **over,
    }
    r = client.put(f"/api/sessions/{sid}", json=body)
    assert r.status_code == 200, r.text


def _row(client, sid: str) -> dict:
    (row,) = [r for r in client.get("/api/sessions").json() if r["id"] == sid]
    return row


def test_a_session_with_no_message_has_no_last_message_time(client):
    _save(client, "empty", [])
    row = _row(client, "empty")
    assert row["lastMessageAt"] == ""
    assert row["createdAt"] == "2026-11-30T08:00:00.000Z"


def test_the_last_message_time_is_the_newest_user_or_assistant_row(client):
    history = _messages(FIRST, REPLY)
    # Rows that are not a chat message do not count, newer or not.
    history.append({"role": "cron_event", "content": "ran", "timestamp": LATER})
    _save(client, "s1", history)
    assert _row(client, "s1")["lastMessageAt"] == REPLY


def test_a_rename_or_a_flag_change_does_not_move_it(client):
    _save(client, "s1", _messages(FIRST, REPLY))
    r = client.patch("/api/sessions/s1/title", json={"title": "New name", "customTitle": True})
    assert r.status_code == 200
    r = client.patch("/api/sessions/s1/flags", json={"pinned": True, "archived": True})
    assert r.status_code == 200
    row = _row(client, "s1")
    assert row["title"] == "New name" and row["pinned"] and row["archived"]
    # The rename moved the edit time, not the last message time.
    assert row["date"] != "2026-11-30T08:00:00.000Z"
    assert row["lastMessageAt"] == REPLY


def test_a_new_message_moves_it(client):
    _save(client, "s1", _messages(FIRST, REPLY))
    _save(client, "s1", _messages(FIRST, REPLY, LATER))
    assert _row(client, "s1")["lastMessageAt"] == LATER


def _older_index_row(session: Session) -> None:
    """Store ``session`` as an older checkout left it: the file on disk and
    an index row with no last message time."""
    sessions.store_session(session)
    with sessions._get_conn() as conn:
        conn.execute("UPDATE sessions SET last_message_at = '' WHERE id = ?", (session.id,))


def test_an_older_session_gets_it_from_the_newest_message_in_its_file():
    _older_index_row(
        Session(id="old", created_at=FIRST, updated_at=LATER, chat_history=_messages(REPLY, FIRST))
    )
    _older_index_row(Session(id="quiet", created_at=FIRST, updated_at=LATER))
    rows = {r["id"]: r for r in sessions.list_session_summaries()}
    assert rows["old"]["lastMessageAt"] == ""

    with sessions._get_conn() as conn:
        backfill.migrate(conn)
    rows = {r["id"]: r for r in sessions.list_session_summaries()}
    # The newest row by time, not the last row of the file.
    assert rows["old"]["lastMessageAt"] == REPLY
    assert rows["quiet"]["lastMessageAt"] == ""

    # A second run changes nothing.
    with sessions._get_conn() as conn:
        backfill.migrate(conn)
    assert {r["id"]: r for r in sessions.list_session_summaries()} == rows


def test_the_backfill_adds_the_column_to_an_older_table_and_skips_lost_files(tmp_path):
    import sqlite3

    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT)")
    conn.execute("INSERT INTO sessions (id, title) VALUES ('gone', 'No file')")
    session_store.save(Session(id="here", chat_history=_messages(FIRST)))
    conn.execute("INSERT INTO sessions (id, title) VALUES ('here', 'On disk')")

    backfill.migrate(conn)

    values = dict(conn.execute("SELECT id, last_message_at FROM sessions").fetchall())
    assert values == {"gone": "", "here": FIRST}


def test_an_index_rebuilt_from_the_files_carries_it():
    session_store.save(Session(id="copied", chat_history=_messages(FIRST, LATER)))
    sessions.rebuild_index()
    (row,) = [r for r in sessions.list_session_summaries() if r["id"] == "copied"]
    assert row["lastMessageAt"] == LATER
