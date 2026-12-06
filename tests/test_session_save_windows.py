"""Two windows of one session, and what a save of one of them can change
(server/infrastructure/sessions.py _upsert_session).

A window holds the user and assistant rows of the turns it ran or loaded. It
does not get the rows another window wrote: the event channel carries only
the rows the server makes (a report, a summary). So a save can come from a
window that never held a stored row. Such a save must not take the row out:
a window takes a row out only through a versions operation, which raises the
revision of the chat.
"""

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.infrastructure.sessions as S
from tests.session_helpers import history_of, seed

SUMMARY = "[Context summary of earlier conversation]\nShort."


def at(seconds: int) -> str:
    return f"2026-12-06T10:00:{seconds:02d}.000Z"


def user(text: str, seconds: int) -> dict:
    return {"id": f"u-{text}", "role": "user", "content": text, "timestamp": at(seconds)}


def reply(text: str, seconds: int) -> dict:
    return {"id": f"a-{text}", "role": "assistant", "content": text, "timestamp": at(seconds)}


def summary_row(seconds: int) -> dict:
    return {
        "id": "sum-1",
        "role": "compact_summary",
        "content": SUMMARY,
        "timestamp": at(seconds),
        "compactSummary": {"background": True, "through": at(seconds), "unread": []},
    }


def new_session(history: list, **fields) -> str:
    sid = str(uuid.uuid4())
    seed(sid, history=history, **fields)
    return sid


def save(sid: str, rows: list, history_rev: int = 0) -> bool:
    """A whole-history save of a window. True: the window must load again."""
    return S._upsert_session(
        sid,
        title="t",
        custom_title=False,
        generated_title=False,
        created_at=at(0),
        updated_at=at(59),
        segments=[],
        chat_history_frontend=[dict(r) for r in rows],
        speaker_names={},
        history_rev=history_rev,
    )


def ids(sid: str) -> list[str]:
    return [r["id"] for r in history_of(sid)]


OLD = [user("first", 0), reply("one", 1)]
TURN = [user("deploy", 10), reply("deployed", 20)]


def test_an_idle_window_that_got_the_summary_does_not_take_out_the_other_windows_turn():
    # Window A ran the turn and saved it, and the summary of that turn is
    # stored. Window B was idle: it holds the rows from before, and the
    # summary the event channel sent it.
    sid = new_session([*OLD, *TURN, summary_row(21)])
    stale = save(sid, [*OLD, summary_row(21)])
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "sum-1"]
    # Window B is told that the stored chat is not its own, so it loads it.
    assert stale is True


def test_each_window_keeps_the_turns_of_the_other():
    sid = new_session([*OLD, *TURN])
    mine = [user("status", 30), reply("green", 40)]
    # Window B never saw the deploy turn and ran a turn of its own.
    assert save(sid, [*OLD, *mine]) is True
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "u-status", "a-green"]
    # Window A still holds only its own turn. Its next save keeps B's turn.
    assert save(sid, [*OLD, *TURN]) is True
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "u-status", "a-green"]
    # A window that loaded the stored chat saves it with no change.
    assert save(sid, history_of(sid)) is False
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "u-status", "a-green"]


def test_a_window_with_no_rows_takes_nothing_out():
    """A window that was opened and not loaded yet gets a report and saves."""
    sid = new_session([*OLD, *TURN])
    report = {"id": "rep", "role": "task_report", "content": "", "timestamp": at(25)}
    assert save(sid, [report]) is True
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "rep"]


def test_a_row_replaced_at_its_time_is_the_same_row():
    """The client writes an outcome onto a row in place: the row has a new
    id and the time of the row it replaces."""
    sid = new_session([*OLD, *TURN])
    replaced = {**TURN[1], "id": "a-new", "content": "deployed (stopped)"}
    assert save(sid, [*OLD, TURN[0], replaced]) is False
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-new"]


def test_a_versions_operation_still_takes_rows_out():
    """An edit or a delete raises the revision: the save of the window that
    ran it holds fewer rows, and that is the chat."""
    sid = new_session([*OLD, *TURN], history_rev=1)
    assert save(sid, OLD, history_rev=0) is True  # sent before the operation
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed"]

    def delete_the_turn(session):
        session.chat_history = [dict(r) for r in OLD]
        session.history_rev += 1

    S.update_session(sid, delete_the_turn)
    assert save(sid, OLD, history_rev=2) is False
    assert ids(sid) == ["u-first", "a-one"]


def test_a_summary_with_the_time_of_another_row_is_not_that_row():
    """The stored summary has the time of the row after it when that row
    came first. A window that holds the other row and not the summary still
    gets the summary kept."""
    answer = {"id": "ans", "role": "agent_answer", "content": "", "timestamp": at(22)}
    summary = {**summary_row(22), "compactSummary": {"through": at(15), "unread": []}}
    sid = new_session([*OLD, *TURN, summary, answer])
    assert save(sid, [*OLD, *TURN, answer]) is False
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "sum-1", "ans"]


# ── The routes ────────────────────────────────────────────────────────────────


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(S.router)
    return TestClient(app)


def _body(rows: list) -> dict:
    return {
        "title": "t",
        "createdAt": at(0),
        "updatedAt": at(59),
        "segments": [],
        "chatHistory": rows,
        "speakerNames": {},
        "historyRev": 0,
    }


def test_the_save_route_tells_the_window_to_load_the_chat_again(client):
    sid = new_session([*OLD, *TURN, summary_row(21)])
    resp = client.put(f"/api/sessions/{sid}", json=_body([*OLD, summary_row(21)]))
    assert resp.json() == {"ok": True, "stale": True}
    stored = client.get(f"/api/sessions/{sid}").json()["chatHistory"]
    assert [r["role"] for r in stored].count("compact_summary") == 1
    assert [r["id"] for r in stored if r["role"] in ("user", "assistant")] == [
        "u-first",
        "a-one",
        "u-deploy",
        "a-deployed",
    ]


def test_the_summaries_route_gives_the_stored_summaries_and_the_revision(client):
    sid = new_session([*OLD, *TURN, summary_row(21), user("next", 30)], history_rev=4)
    resp = client.get(f"/api/sessions/{sid}/summaries")
    assert resp.status_code == 200
    assert resp.json() == {"history_rev": 4, "rows": [summary_row(21)]}


def test_the_summaries_route_has_no_answer_for_a_session_that_is_not_stored(client):
    assert client.get(f"/api/sessions/{uuid.uuid4()}/summaries").status_code == 404
