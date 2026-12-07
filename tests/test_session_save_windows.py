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


def save_result(sid: str, rows: list, history_rev: int = 0) -> S.SaveResult:
    """A whole-history save of a window."""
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


def save(sid: str, rows: list, history_rev: int = 0) -> bool:
    """A whole-history save of a window. True: the window must load again."""
    return save_result(sid, rows, history_rev).stale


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


def test_a_row_changed_in_place_keeps_its_id_and_gets_the_next_version():
    """The client writes an outcome onto a row in place: the row keeps its
    id. The save has the version of the stored row, so the change is taken
    and the answer of the save gives the row's new version."""
    sid = new_session([*OLD, *TURN])
    changed = {**TURN[1], "content": "deployed (stopped)"}
    result = save_result(sid, [*OLD, TURN[0], changed])
    assert result == S.SaveResult(stale=False, revs={"a-deployed": 1})
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed"]
    assert history_of(sid)[3]["content"] == "deployed (stopped)"
    # The window changes the row again, with the version it was given.
    again = {**changed, "content": "deployed (stopped, exit 1)", "rev": 1}
    assert save_result(sid, [*OLD, TURN[0], again]).revs == {"a-deployed": 2}
    assert history_of(sid)[3]["content"] == "deployed (stopped, exit 1)"


def test_a_new_row_at_the_time_of_a_stored_row_is_another_row():
    """A row with a new id never stands in for a stored row, whatever its
    role and time: a window replaces a row only under the row's own id."""
    sid = new_session([*OLD, *TURN])
    other = {**TURN[1], "id": "a-new", "content": "deployed (stopped)"}
    assert save(sid, [*OLD, TURN[0], other]) is True
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed", "a-new"]


# ── Two questions in the same millisecond ─────────────────────────────────────


def test_two_windows_save_different_questions_of_the_same_millisecond():
    """Each window sent a question at the same time and got its reply. The
    stored chat has both questions, both replies and the one summary."""
    asked_a = [user("ports", 30), reply("8123", 31)]
    asked_b = [user("disks", 30), reply("two", 31)]
    assert asked_a[0]["timestamp"] == asked_b[0]["timestamp"]
    sid = new_session([*OLD, summary_row(5)])
    assert save(sid, [*OLD, summary_row(5), *asked_a]) is False
    # Window B never held the question of window A.
    assert save(sid, [*OLD, summary_row(5), *asked_b]) is True
    # Window A saves again and does not hold the question of window B.
    assert save(sid, [*OLD, summary_row(5), *asked_a]) is True
    stored = history_of(sid)
    assert sorted(r["id"] for r in stored if r["role"] == "user") == [
        "u-disks",
        "u-first",
        "u-ports",
    ]
    assert sorted(r["id"] for r in stored if r["role"] == "assistant") == [
        "a-8123",
        "a-one",
        "a-two",
    ]
    assert [r["id"] for r in stored].count("sum-1") == 1
    assert [r["role"] for r in stored].count("compact_summary") == 1
    # A reload of each window is the stored chat, and saves nothing new.
    assert save(sid, stored) is False
    assert history_of(sid) == stored


# ── A question card and its answer ────────────────────────────────────────────


def card(answered: bool) -> dict:
    question = {"question": "Which region?", "options": ["north", "south"]}
    if answered:
        question = {**question, "answered": True, "answer": "north"}
    return {
        "id": "a-card",
        "role": "assistant",
        "content": "",
        "timestamp": at(12),
        "userQuestions": [question],
    }


def stored_card(sid: str) -> dict:
    return next(r for r in history_of(sid) if r["id"] == "a-card")


def test_an_old_copy_of_a_card_does_not_take_out_its_answer():
    start = [*OLD, user("deploy", 10), card(answered=False)]
    sid = new_session(start)
    # Window A answers the card: a change of the row it loaded.
    assert save_result(sid, [*start[:3], card(answered=True)]).revs == {"a-card": 1}
    # Window B loaded the chat before the answer and saves its copy.
    assert save(sid, start) is True
    assert stored_card(sid)["userQuestions"][0]["answer"] == "north"
    # Window B changes its old copy of the row (a result on it): refused too.
    changed = {**card(answered=False), "content": "Pick one."}
    result = save_result(sid, [*start[:3], changed, user("next", 40)])
    assert result == S.SaveResult(stale=True, revs={})
    assert stored_card(sid)["userQuestions"][0]["answer"] == "north"
    assert stored_card(sid)["content"] == ""
    # The other rows of that save are stored.
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-card", "u-next"]


def test_two_windows_answer_the_same_card_and_the_first_answer_stays():
    start = [*OLD, user("deploy", 10), card(answered=False)]
    sid = new_session(start)
    south = card(answered=True)
    south["userQuestions"] = [{**south["userQuestions"][0], "answer": "south"}]
    assert save(sid, [*start[:3], card(answered=True)]) is False
    assert save(sid, [*start[:3], south]) is True
    assert stored_card(sid)["userQuestions"][0]["answer"] == "north"


def test_a_window_that_loaded_the_answer_can_change_the_row():
    start = [*OLD, user("deploy", 10), card(answered=False)]
    sid = new_session(start)
    save(sid, [*start[:3], card(answered=True)])
    loaded = history_of(sid)
    assert loaded[3]["rev"] == 1
    loaded[3] = {**loaded[3], "content": "Thanks."}
    assert save_result(sid, loaded) == S.SaveResult(stale=False, revs={"a-card": 2})
    assert stored_card(sid)["content"] == "Thanks."
    assert stored_card(sid)["userQuestions"][0]["answer"] == "north"


def test_a_retry_of_a_save_gives_the_stored_version_and_the_next_change_is_taken():
    """A save whose answer was lost goes again. The retry says the same as
    the stored rows, so it changes nothing, but its answer gives the stored
    version of the row the first attempt changed. The window sends that
    version with its next change of the row, and the change is taken."""
    start = [*OLD, user("deploy", 10), card(answered=False)]
    sid = new_session(start)
    sent = [*start[:3], card(answered=True)]
    assert save_result(sid, sent).revs == {"a-card": 1}
    # The retry: the window did not get the first answer.
    assert save_result(sid, sent) == S.SaveResult(stale=False, revs={"a-card": 1})
    # A row the save sends with its stored version gets no entry.
    assert save_result(sid, history_of(sid)).revs == {}
    changed = {**card(answered=True), "content": "Thanks.", "rev": 1}
    assert save_result(sid, [*start[:3], changed]) == S.SaveResult(stale=False, revs={"a-card": 2})
    assert stored_card(sid)["content"] == "Thanks."


def test_a_refused_row_gets_no_version():
    """The stored version of a refused row would let the window write its
    old copy over the stored row with its next save."""
    start = [*OLD, user("deploy", 10), card(answered=False)]
    sid = new_session(start)
    save(sid, [*start[:3], card(answered=True)])
    old_copy = {**card(answered=False), "content": "Pick one."}
    assert save_result(sid, [*start[:3], old_copy]) == S.SaveResult(stale=True, revs={})


# ── A row from before rows had ids ────────────────────────────────────────────


def without_id(row: dict) -> dict:
    return {k: v for k, v in row.items() if k != "id"}


def test_a_row_with_no_id_is_the_one_stored_row_of_its_role_and_time():
    sid = new_session([*OLD, *TURN])
    assert save(sid, [*OLD, without_id(TURN[0]), TURN[1]]) is False
    assert ids(sid) == ["u-first", "a-one", "u-deploy", "a-deployed"]


def test_a_row_with_no_id_is_a_new_row_when_two_stored_rows_have_its_role_and_time():
    twin = {**TURN[0], "id": "u-twin", "content": "status"}
    sid = new_session([*OLD, TURN[0], twin, TURN[1]])
    assert save(sid, [*OLD, without_id(TURN[0]), TURN[1]]) is True
    stored = history_of(sid)
    assert [r["id"] for r in stored if r["id"] in ("u-deploy", "u-twin")] == ["u-deploy", "u-twin"]
    assert len(stored) == 6


def test_a_row_with_no_id_does_not_take_the_id_another_saved_row_holds():
    sid = new_session([*OLD, *TURN])
    mine = {**without_id(TURN[0]), "content": "status"}
    assert save(sid, [*OLD, TURN[0], mine, TURN[1]]) is False
    stored = history_of(sid)
    assert [r["content"] for r in stored if r["role"] == "user"] == ["first", "deploy", "status"]
    assert len({r["id"] for r in stored}) == 5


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
    assert resp.json() == {"ok": True, "stale": True, "revs": {}}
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


def test_the_save_route_gives_the_new_version_of_a_row_the_save_changed(client):
    sid = new_session([*OLD, user("deploy", 10), card(answered=False)])
    rows = [*OLD, user("deploy", 10), card(answered=True)]
    resp = client.put(f"/api/sessions/{sid}", json=_body(rows))
    assert resp.json() == {"ok": True, "stale": False, "revs": {"a-card": 1}}
    # The same save again (its answer was lost) changes nothing, and its
    # answer gives the stored version of the row.
    resp = client.put(f"/api/sessions/{sid}", json=_body(rows))
    assert resp.json() == {"ok": True, "stale": False, "revs": {"a-card": 1}}
    assert stored_card(sid)["rev"] == 1
