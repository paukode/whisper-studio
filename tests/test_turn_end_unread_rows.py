"""Which stored rows the summary of a turn does not hold
(server/chat/turn_end_compaction.py unread_rows).

A message from another session, a report or a result is a row of the chat at
once. A turn read it when its request carried the row, when it took the row
from its inbox, or when it read the result with a call of its own. That is a
record of row ids. The time a row came says nothing: a row that came after
the client built its request and before the server got it is older than the
turn, and the turn did not read it.

A row the turn did not read stays after the summary and is named in it, so
the next request holds it one time, also when more than 40 newer rows follow
it and after a second summary.
"""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest

import server.infrastructure.sessions as S
from server.chat import stream_slot, turn_end_compaction
from server.chat.engine import midturn_inbox
from tests.session_helpers import history_of, seed, set_history

T0 = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
SUMMARY = "[Context summary of earlier conversation]\nShort."
CONTEXT = [
    {"role": "user", "content": "build the app"},
    {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
]
PORT = "the port is 8123"


def at(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def user(text: str, seconds: float) -> dict:
    return {"id": f"u-{text}", "role": "user", "content": text, "timestamp": at(seconds)}


def reply(text: str, seconds: float) -> dict:
    return {"id": f"a-{text}", "role": "assistant", "content": text, "timestamp": at(seconds)}


def session_message(text: str, seconds: float) -> dict:
    return {
        "id": f"m-{text}",
        "role": "session_message",
        "content": "",
        "timestamp": at(seconds),
        "sessionMessage": {"from_title": "Other chat", "content": text, "timestamp": at(seconds)},
    }


def task_report(task_id: str, seconds: float) -> dict:
    payload = {
        "task_id": task_id,
        "command": "make all",
        "status": "completed",
        "exit_code": 0,
        "output_tail": f"output of {task_id}",
        "timestamp": at(seconds),
    }
    return {
        "id": f"t-{task_id}",
        "role": "task_report",
        "content": "",
        "timestamp": at(seconds),
        "taskReport": payload,
    }


def agent_report(row_id: str, agent_ids: list[str], seconds: float) -> dict:
    agents = [{"agent_id": a, "name": a, "result": f"report of {a}"} for a in agent_ids]
    return {
        "id": row_id,
        "role": "agent_report",
        "content": "",
        "timestamp": at(seconds),
        "agentReport": {"team_name": "survey", "agents": agents, "timestamp": at(seconds)},
    }


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    from server.agents.event_bus import event_bus

    monkeypatch.setattr(S, "_session_locks", {})
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: None)

    async def compact(messages, model_key, session_id, note="", trigger="manual"):
        return SUMMARY, 400_000, 2_000

    monkeypatch.setattr("server.chat.compaction.compact_on_request", compact)
    turn_end_compaction._running.clear()
    yield
    turn_end_compaction._running.clear()


def new_session(history: list) -> str:
    sid = str(uuid.uuid4())
    seed(sid, history=history)
    return sid


def finish_turn(sid: str, source, since: float, **read) -> dict:
    """The end of a long turn: the handoff, then the summary. Returns the
    stored summary row."""

    async def go():
        await turn_end_compaction.start(sid, source, CONTEXT, "opus", 312_000, at(since), **read)

    asyncio.run(go())
    return [r for r in history_of(sid) if r["role"] == "compact_summary"][-1]


def client_history(rows: list[dict]) -> list[dict]:
    """The history a window sends with its next message after it loaded the
    stored rows again: the rows from the last summary on but the rows it
    names as held, cut to the last 40 conversation rows, with the summary
    and the rows it names as unread kept (src/hooks/chatStream/history.ts
    buildHistoryPayload, tested there)."""
    marks = [i for i, r in enumerate(rows) if r["role"] == "compact_summary"]
    rows = rows[marks[-1] :] if marks else rows
    info = (rows[0].get("compactSummary") or {}) if marks else {}
    unread, held = set(info.get("unread") or []), set(info.get("held") or [])
    rows = [r for r in rows if r.get("id") not in held]
    talk = [i for i, r in enumerate(rows) if r["role"] in ("user", "assistant")]
    start = talk[-40] if len(talk) >= 40 else 0
    below = [r for i, r in enumerate(rows[:start]) if (marks and i == 0) or r.get("id") in unread]
    return [*below, *rows[start:]]


def next_request(sid: str) -> list[str]:
    """The text of each message the model gets with the next request, after
    a reload of the stored chat."""
    sent = client_history(history_of(sid))
    return [str(m.get("content") or "") for m in S.visible_chat_history(sent)]


def times_in(texts: list[str], needle: str) -> int:
    return sum(needle in t for t in texts)


# ── Between the client's request and the server's bind ────────────────────────


def test_a_message_that_came_after_the_client_built_its_request_is_not_read():
    before = [user("first", 0), reply("one", 2)]
    sid = new_session(before)
    # The window builds its request from the rows it has. Then a message from
    # another session is stored. Then the server gets the request and binds
    # the turn: the message is older than the turn, and the turn does not
    # have it.
    request_history = client_history(before)
    late = session_message(PORT, 2.5)
    set_history(sid, [*before, late])
    source = turn_end_compaction.bind_source(0, request_history)
    set_history(sid, [*before, late, user("build", 3), reply("done", 10)])

    row = finish_turn(sid, source, since=8)

    assert row["compactSummary"]["unread"] == [late["id"]]
    assert [r["id"] for r in history_of(sid)] == [
        "u-first",
        "a-one",
        row["id"],
        late["id"],
        "u-build",
        "a-done",
    ]
    texts = next_request(sid)
    assert texts[0] == SUMMARY
    assert times_in(texts, PORT) == 1


def test_a_row_the_request_carried_is_read_whatever_its_time():
    """The control: the same message, in the history the request carried."""
    before = [user("first", 0), session_message(PORT, 1), reply("one", 2)]
    sid = new_session(before)
    source = turn_end_compaction.bind_source(0, client_history(before))
    set_history(sid, [*before, user("build", 3), reply("done", 10)])

    row = finish_turn(sid, source, since=8)

    assert row["compactSummary"]["unread"] == []
    assert history_of(sid)[-1] == row
    assert next_request(sid) == [SUMMARY]


# ── Between tool rounds ───────────────────────────────────────────────────────


def test_a_message_between_tool_rounds_is_not_read_and_an_inbox_result_is():
    before = [user("first", 0), reply("one", 2)]
    sid = new_session(before)
    token = 1.0
    stream_slot.claim(sid, token, fresh=True)
    try:
        source = turn_end_compaction.bind_source(0, client_history(before))
        taken, late = task_report("task-taken", 4), session_message(PORT, 5)
        # A result reaches the inbox of the turn and the next round reads it.
        # A message from another session is only a row: no round reads it.
        assert midturn_inbox.push(
            sid,
            "result",
            kind=midturn_inbox.TASK_REPORT,
            payload={**taken["taskReport"], "row_ids": [taken["id"]]},
        )
        assert len(midturn_inbox.drain(sid, token)) == 1
        set_history(sid, [*before, user("build", 3), taken, late, reply("done", 10)])
        row = finish_turn(sid, source, since=8, read=midturn_inbox.rows_read(sid))
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)

    assert row["compactSummary"]["unread"] == [late["id"]]
    texts = next_request(sid)
    assert times_in(texts, PORT) == 1
    # The result the turn took from its inbox is behind the summary.
    assert times_in(texts, "output of task-taken") == 0


def test_a_result_the_turn_read_with_a_call_of_its_own_is_read():
    sid = new_session([user("build", 0)])
    source = turn_end_compaction.bind_source(0, [])
    waited = task_report("task-waited", 4)
    half = agent_report("r-half", ["agent-a", "agent-b"], 5)
    whole = agent_report("r-whole", ["agent-a"], 6)
    set_history(sid, [user("build", 0), waited, half, whole, reply("done", 10)])

    row = finish_turn(sid, source, since=8, tasks_read=frozenset({"task-waited", "agent-a"}))

    # A report of two agents is read only when the turn read both.
    assert row["compactSummary"]["unread"] == ["r-half"]


def test_a_message_before_a_result_the_turn_read_reaches_the_next_request_alone():
    """A message the turn did not read came before a result it took from its
    inbox. The summary goes before the message, so the result is below the
    summary too: the summary names it as held, and the next request has the
    message one time and not the result."""
    before = [user("first", 0), reply("one", 2)]
    sid = new_session(before)
    token = 1.0
    stream_slot.claim(sid, token, fresh=True)
    try:
        source = turn_end_compaction.bind_source(0, client_history(before))
        late, taken = session_message(PORT, 4), task_report("task-taken", 5)
        assert midturn_inbox.push(
            sid,
            "result",
            kind=midturn_inbox.TASK_REPORT,
            payload={**taken["taskReport"], "row_ids": [taken["id"]]},
        )
        assert len(midturn_inbox.drain(sid, token)) == 1
        set_history(sid, [*before, user("build", 3), late, taken, reply("done", 10)])
        row = finish_turn(sid, source, since=8, read=midturn_inbox.rows_read(sid))
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)

    assert row["compactSummary"]["unread"] == [late["id"]]
    stored = [r["id"] for r in history_of(sid)]
    assert stored.index(row["id"]) < stored.index(late["id"]) < stored.index(taken["id"])
    texts = next_request(sid)
    assert texts[0] == SUMMARY
    assert times_in(texts, PORT) == 1
    assert times_in(texts, "output of task-taken") == 0
    assert times_in(texts, "done") == 0
    assert row["compactSummary"]["held"] == [taken["id"], "a-done"]
    # A turn the server builds from the stored rows (a wake turn, the local
    # stack) reads the same: the message once, no held row.
    from server.infrastructure.sessions import visible_chat_history

    model_texts = "\n".join(str(m.get("content")) for m in visible_chat_history(history_of(sid)))
    assert times_in([model_texts], PORT) == 1
    assert "output of task-taken" not in model_texts
    assert "done" not in model_texts


def test_a_row_the_last_summary_holds_is_not_named_unread_by_the_next():
    """The next summary does not name a row the last one holds, and holds
    the rows the last one holds."""
    sid = new_session([user("build", 0)])
    late, taken = session_message(PORT, 4), task_report("task-taken", 5)
    set_history(sid, [user("build", 0), late, taken, reply("done", 10)])
    first = finish_turn(
        sid, turn_end_compaction.bind_source(0, []), since=8, read=frozenset({taken["id"]})
    )

    request = client_history(history_of(sid))
    assert [r["id"] for r in request] == [first["id"], late["id"]]
    source = turn_end_compaction.bind_source(0, request)
    set_history(sid, [*history_of(sid), user("go on", 200), reply("went on", 210)])
    second = finish_turn(sid, source, since=205)

    assert second["compactSummary"]["unread"] == []
    assert next_request(sid) == [SUMMARY]


# ── More than 40 newer rows, and a second summary ─────────────────────────────


def _long_chat_after_a_summary() -> tuple[str, dict, dict]:
    """A chat whose first long turn did not read a message, and that went on
    for 44 more conversation rows."""
    late = session_message(PORT, 5)
    sid = new_session([user("build", 0), late, reply("done", 10)])
    first = finish_turn(sid, turn_end_compaction.bind_source(0, []), since=8)
    assert first["compactSummary"]["unread"] == [late["id"]]
    more = [(user if i % 2 == 0 else reply)(f"row {i}", 100 + i) for i in range(44)]
    set_history(sid, [*history_of(sid), *more])
    return sid, first, late


def test_a_message_not_read_is_in_the_next_request_with_more_than_40_newer_rows():
    sid, first, late = _long_chat_after_a_summary()
    sent = client_history(history_of(sid))
    assert [r["id"] for r in sent[:2]] == [first["id"], late["id"]]
    assert sum(r["role"] in ("user", "assistant") for r in sent) == 40
    assert times_in(next_request(sid), PORT) == 1


def test_a_message_the_next_turn_read_is_not_named_again():
    sid, _first, late = _long_chat_after_a_summary()
    # The next turn's request carries the message: the turn read it.
    source = turn_end_compaction.bind_source(0, client_history(history_of(sid)))
    assert late["id"] in source.sent
    set_history(sid, [*history_of(sid), user("go on", 200), reply("went on", 210)])

    second = finish_turn(sid, source, since=205)

    assert second["compactSummary"]["unread"] == []
    assert history_of(sid)[-1] == second
    assert next_request(sid) == [SUMMARY]


def test_a_message_no_turn_read_is_named_again_by_the_next_summary():
    sid, first, late = _long_chat_after_a_summary()
    # The request of the next turn has only the last rows: not the summary,
    # not the message.
    tail = history_of(sid)[-6:]
    source = turn_end_compaction.bind_source(0, tail)
    assert late["id"] not in source.sent
    set_history(sid, [*history_of(sid), user("go on", 200), reply("went on", 210)])

    second = finish_turn(sid, source, since=205)

    assert second["compactSummary"]["unread"] == [late["id"]]
    stored = [r["id"] for r in history_of(sid)]
    assert stored.index(first["id"]) < stored.index(second["id"]) < stored.index(late["id"])
    texts = next_request(sid)
    assert texts[0] == SUMMARY
    assert times_in(texts, PORT) == 1


def test_a_row_outside_the_window_of_the_request_stays_where_it_is():
    """A report from long ago that no summary names: the request of the turn
    starts after it. The summary of the turn does not open it again."""
    old = session_message("old news", 1)
    rows = [user("first", 0), old, reply("one", 2)]
    rows += [(user if i % 2 == 0 else reply)(f"row {i}", 10 + i) for i in range(44)]
    sid = new_session(rows)
    request_history = client_history(rows)
    assert old["id"] not in [r["id"] for r in request_history]
    source = turn_end_compaction.bind_source(0, request_history)
    set_history(sid, [*rows, user("build", 100), reply("done", 110)])

    row = finish_turn(sid, source, since=105)

    assert row["compactSummary"]["unread"] == []
    assert history_of(sid)[-1] == row


# ── The producers name the row ────────────────────────────────────────────────


def test_a_session_event_returns_the_id_of_its_row(monkeypatch):
    from server.agents.event_bus import event_bus
    from server.tasks import events

    frames: list = []
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: frames.append(ev))
    monkeypatch.setattr(events, "_server_loop", None)
    row_id = events.emit_session_event(
        "s-ids", role="task_report", payload_key="taskReport", payload={"task_id": "t1"}
    )
    assert row_id and [f["row_id"] for f in frames] == [row_id]
    assert events.emit_session_event("", role="x", payload_key="x", payload={}) == ""


def test_a_command_result_reaches_the_inbox_with_the_id_of_its_row(monkeypatch):
    from server.tasks import wake as task_wake

    sid = f"s-{uuid.uuid4()}"
    monkeypatch.setattr(
        task_wake, "emit_session_event", lambda sid, *, role, payload_key, payload: "row-1"
    )
    monkeypatch.setattr("server.tasks.delivery.undelivered", lambda sid, ids: list(ids))
    monkeypatch.setattr("server.tasks.delivery.read_from_inbox", lambda sid, payloads: [])
    task = {
        "task_id": "t1",
        "kind": "shell",
        "session_id": sid,
        "command": "make all",
        "status": "completed",
        "meta": {task_wake.WAKE_META_KEY: True},
    }
    token = time.monotonic()
    stream_slot.claim(sid, token, fresh=True)
    try:
        assert task_wake.report_finished(task, stopped_on_request=False) == "live"
        assert midturn_inbox.rows_read(sid) == frozenset()
        midturn_inbox.drain(sid, token)
        assert midturn_inbox.rows_read(sid) == {"row-1"}
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)


def test_agent_reports_reach_the_inbox_with_the_ids_of_their_rows(monkeypatch):
    from server.agents import wake
    from server.tasks import events

    woken: list = []
    monkeypatch.setattr(
        events, "emit_session_event", lambda sid, *, role, payload_key, payload: "row-7"
    )
    monkeypatch.setattr(wake, "maybe_wake", lambda sid, payload: woken.append(payload))
    monkeypatch.setattr("server.notifications.record_notification", lambda **kw: None)
    events.emit_agent_report("s-agents", {"team_id": "team-1", "agents": []})
    assert [p["row_ids"] for p in woken] == [["row-7"]]
    # Reports answered together keep the row of each.
    merged = wake._merged([{"row_ids": ["row-7"], "agents": []}, {"row_ids": ["row-8"]}])
    assert merged["row_ids"] == ["row-7", "row-8"]


def test_only_the_turn_on_the_slot_notes_the_tasks_it_read():
    sid = f"s-{uuid.uuid4()}"
    try:
        midturn_inbox.note_tasks_read(sid, ["task-a"])
        assert midturn_inbox.tasks_read(sid) == frozenset()
        stream_slot.claim(sid, 1.0, fresh=True)
        midturn_inbox.note_tasks_read(sid, ["task-a", ""])
        assert midturn_inbox.tasks_read(sid) == {"task-a"}
        # A continuation is the same turn; a new turn starts with nothing.
        stream_slot.claim(sid, 2.0, fresh=False)
        assert midturn_inbox.tasks_read(sid) == {"task-a"}
        stream_slot.claim(sid, 3.0, fresh=True)
        assert midturn_inbox.tasks_read(sid) == frozenset()
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
