"""What a background summary stands for, and where it is stored
(server/chat/turn_end_compaction.py, server/infrastructure/sessions.py).

- The summary is stored only in the revision of the chat the turn's history
  came from. That revision is bound when the turn starts, not when the
  summary starts.
- A row that came while the turn ran and that the turn did not read stays
  after the summary, so the next prompt holds it one time.
- The time of the stored row agrees with its position.
- A paid summary does not start after a spend cap is reached.

The save of a window that does not hold every stored row is in
tests/test_session_save_windows.py.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest

import server.infrastructure.sessions as S
from server.chat import stream_slot, turn_end_compaction
from server.chat.engine import midturn_inbox
from tests.session_helpers import history_of, seed, set_history

T0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
SUMMARY = "[Context summary of earlier conversation]\nShort."
CONTEXT = [
    {"role": "user", "content": "build the app"},
    {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
]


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


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(S, "_session_locks", {})
    turn_end_compaction._running.clear()
    turn_end_compaction._sources.clear()
    yield
    turn_end_compaction._running.clear()
    turn_end_compaction._sources.clear()


@pytest.fixture
def published(monkeypatch):
    from server.agents.event_bus import event_bus

    got: list = []
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: got.append((sid, ev)))
    return got


@pytest.fixture
def summaries(monkeypatch) -> list:
    """Stand in for the summary model call; holds the calls it got."""
    calls: list = []

    async def compact(messages, model_key, session_id, note="", trigger="manual"):
        calls.append(session_id)
        return SUMMARY, 400_000, 2_000

    monkeypatch.setattr("server.chat.compaction.compact_on_request", compact)
    return calls


def new_session(history: list) -> str:
    sid = str(uuid.uuid4())
    seed(sid, history=history)
    return sid


def clock(monkeypatch, seconds: float) -> None:
    """The server's time, for the bind of a turn and the store of a row."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return T0 + timedelta(seconds=seconds)

    monkeypatch.setattr(turn_end_compaction, "datetime", _Clock)
    monkeypatch.setattr(S, "datetime", _Clock)


def finish_turn(sid: str, prompt_tokens: int = 312_000, since: float = 8) -> None:
    """The end of the turn: the handoff the runner makes, then the summary."""

    async def go():
        task = turn_end_compaction.start(sid, CONTEXT, "opus", prompt_tokens, at(since))
        if task is not None:
            await task

    asyncio.run(go())


def clear_chat(sid: str) -> None:
    """What the Clear of the chat stores (session_versions_routes.py)."""

    def change(session):
        session.chat_history = []
        session.history_rev += 1

    S.update_session(sid, change)


def prompt_texts(sid: str) -> list[str]:
    """The text of each message the next prompt gets from the stored chat."""
    return [str(m.get("content") or "") for m in S.visible_chat_history(history_of(sid))]


# ── The revision is bound when the turn gets its history ──────────────────────


def test_a_clear_before_the_turn_ends_leaves_no_row_and_no_event(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    # Another window clears the chat while the turn still runs: no summary
    # worker is registered yet, so nothing stops one.
    clear_chat(sid)
    finish_turn(sid)
    assert history_of(sid) == []
    assert published == []
    # The stored chat is another revision already: no summary is paid for.
    assert summaries == []


def test_a_clear_while_the_summary_runs_leaves_no_row_and_no_event(monkeypatch, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)

    async def compact(messages, model_key, session_id, note="", trigger="manual"):
        clear_chat(sid)
        return SUMMARY, 400_000, 2_000

    monkeypatch.setattr("server.chat.compaction.compact_on_request", compact)
    finish_turn(sid)
    assert history_of(sid) == []
    assert published == []


def test_a_turn_with_no_bound_revision_gets_no_summary(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid)
    assert summaries == [] and published == []
    turn_end_compaction.bind_source(sid, "0")  # not a revision count
    finish_turn(sid)
    assert summaries == [] and published == []
    assert [r["role"] for r in history_of(sid)] == ["user", "assistant"]


def test_the_bound_revision_is_used_one_time(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    finish_turn(sid)
    finish_turn(sid)
    assert summaries == [sid]


def test_a_continuation_keeps_the_revision_its_turn_started_with(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    # The turn waits on a card. Another window clears the chat, and the
    # answer to the card comes from a window that holds the new revision.
    clear_chat(sid)
    turn_end_compaction.bind_source(sid, 1, new_turn=False)
    finish_turn(sid)
    assert history_of(sid) == []
    assert summaries == [] and published == []


def test_a_continuation_with_no_turn_before_it_binds_its_own_history(summaries, published):
    """The server started again while the card waited: the continuation runs
    on the history its request carries."""
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0, new_turn=False)
    finish_turn(sid)
    assert summaries == [sid]
    assert [r["role"] for r in history_of(sid)][-1] == "compact_summary"


def test_the_chat_request_binds_the_revision_of_its_history(monkeypatch):
    """POST /api/chat hands on the history_rev its request carries, and
    whether the request starts a turn or continues one."""
    from server.chat import routes

    bound: list = []
    monkeypatch.setattr(
        turn_end_compaction,
        "bind_source",
        lambda sid, rev, *, new_turn: bound.append((sid, rev, new_turn)),
    )

    class _Stop(Exception):
        pass

    def stop(*args, **kwargs):
        raise _Stop

    # The request ends right after the turn claimed the session.
    monkeypatch.setattr(routes.asyncio, "Queue", stop)

    class _Request:
        def __init__(self, body):
            self._body = body

        async def json(self):
            return self._body

    def post(body):
        with pytest.raises(_Stop):
            asyncio.run(routes.chat_endpoint(_Request(body)))

    sid = f"bind-{uuid.uuid4()}"
    try:
        post({"question": "build", "session_id": sid, "history": [], "history_rev": 3})
        stream_slot.drop(sid)
        answer = {"tool_use_id": "tu1", "content": "ok", "accepted": True}
        post({"session_id": sid, "history": [], "history_rev": 4, "approved_tool_result": answer})
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
    assert bound == [(sid, 3, True), (sid, 4, False)]


def test_a_new_message_that_skips_a_card_keeps_the_source_of_the_paused_turn(
    monkeypatch, summaries, published
):
    """A message typed while a card waits continues the paused turn on the
    paused messages. A row that came before it is a row the turn did not read."""
    from server.chat import routes

    class _Stop(Exception):
        pass

    def stop(*args, **kwargs):
        raise _Stop

    monkeypatch.setattr(routes.asyncio, "Queue", stop)

    class _Request:
        def __init__(self, body):
            self._body = body

        async def json(self):
            return self._body

    def post(body):
        with pytest.raises(_Stop):
            asyncio.run(routes.chat_endpoint(_Request(body)))

    sid = new_session([user("build", 0)])
    try:
        clock(monkeypatch, 1)
        post({"question": "build", "session_id": sid, "history": [], "history_rev": 0})
        stream_slot.drop(sid)
        routes.paused_sessions[sid] = {
            "messages": [{"role": "user", "content": "build"}],
            "pending_tool_results": [
                {"type": "tool_result", "tool_use_id": "tu1", "content": "pending"}
            ],
        }
        # A message from another session comes at 5 s, while the card waits.
        clock(monkeypatch, 6)
        post(
            {
                "question": "skip that, use npm",
                "session_id": sid,
                "history": [],
                "history_rev": 0,
                "skipped_cards": ["tu1"],
            }
        )
        stream_slot.drop(sid)
        set_history(
            sid,
            [
                user("build", 0),
                session_message("the port is 8123", 5),
                user("skip that, use npm", 6),
                reply("done", 10),
            ],
        )
        clock(monkeypatch, 30)
        finish_turn(sid, since=8)
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
        routes.paused_sessions.pop(sid, None)

    assert sum("the port is 8123" in t for t in prompt_texts(sid)) == 1


# ── A row the turn did not read stays after the summary ───────────────────────


def test_a_message_delivered_between_rounds_reaches_the_next_prompt_once(
    monkeypatch, summaries, published
):
    sid = new_session([user("build", 0)])
    clock(monkeypatch, 1)
    turn_end_compaction.bind_source(sid, 0)
    # Another session sends a message while the turn runs its tools. The row
    # is stored and shown, and the running turn does not read it.
    set_history(sid, [user("build", 0), session_message("the port is 8123", 5), reply("done", 10)])
    clock(monkeypatch, 30)
    finish_turn(sid, since=8)

    stored = history_of(sid)
    assert [r["role"] for r in stored] == [
        "user",
        "compact_summary",
        "session_message",
        "assistant",
    ]
    texts = prompt_texts(sid)
    assert texts[0] == SUMMARY
    assert sum("the port is 8123" in t for t in texts) == 1
    # The windows put the row at the same position: the frame says which rows
    # the summary does not hold.
    ((_, event),) = published
    assert event["row"] == stored[1]
    assert event["row"]["compactSummary"]["unread"] == ["m-the port is 8123"]


def test_a_message_that_was_in_the_history_of_the_turn_is_behind_the_summary(
    monkeypatch, summaries, published
):
    history = [user("first", 0), session_message("old news", 1), reply("one", 2)]
    sid = new_session(history)
    clock(monkeypatch, 3)
    turn_end_compaction.bind_source(sid, 0)
    set_history(sid, [*history, user("build", 3), reply("done", 10)])
    clock(monkeypatch, 30)
    finish_turn(sid, since=8)
    assert [r["role"] for r in history_of(sid)][-1] == "compact_summary"
    assert prompt_texts(sid) == [SUMMARY]


def test_a_report_the_turn_read_from_its_inbox_is_behind_the_summary(
    monkeypatch, summaries, published
):
    sid = new_session([user("build", 0)])
    clock(monkeypatch, 1)
    stream_slot.claim(sid, 1.0, fresh=True)
    try:
        turn_end_compaction.bind_source(sid, 0)
        read, unread = task_report("task-read", 4), task_report("task-late", 6)
        # The first result reaches the running turn, which reads it.
        assert midturn_inbox.push(
            sid, "result", kind=midturn_inbox.TASK_REPORT, payload=read["taskReport"]
        )
        assert [e.kind for e in midturn_inbox.drain(sid)] == [midturn_inbox.TASK_REPORT]
        # The second one comes while the turn waits on a card: no turn reads it.
        set_history(sid, [user("build", 0), read, unread, reply("done", 10)])
        clock(monkeypatch, 30)
        finish_turn(sid, since=8)
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
    assert [r["id"] for r in history_of(sid) if r["role"] != "compact_summary"] == [
        "u-build",
        "t-task-read",
        "t-task-late",
        "a-done",
    ]
    assert [r["role"] for r in history_of(sid)][2] == "compact_summary"
    texts = prompt_texts(sid)
    assert sum("output of task-late" in t for t in texts) == 1
    assert not any("output of task-read" in t for t in texts)


def test_a_new_turn_forgets_what_the_turn_before_it_read():
    sid = f"inbox-{uuid.uuid4()}"
    stream_slot.claim(sid, 1.0, fresh=True)
    try:
        payload = task_report("task-a", 4)["taskReport"]
        midturn_inbox.push(sid, "result", kind=midturn_inbox.TASK_REPORT, payload=payload)
        midturn_inbox.drain(sid)
        assert midturn_inbox.reports_read(sid) == {payload["timestamp"]}
        # A continuation is the same turn.
        stream_slot.claim(sid, 2.0, fresh=False)
        assert midturn_inbox.reports_read(sid) == {payload["timestamp"]}
        stream_slot.claim(sid, 3.0, fresh=True)
        assert midturn_inbox.reports_read(sid) == frozenset()
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)


def test_a_client_save_puts_the_row_before_the_rows_it_does_not_hold():
    """A window that never got the event sends its save: the stored row goes
    back to the same position."""
    message = session_message("the port is 8123", 5)
    row = {
        "id": "sum-1",
        "role": "compact_summary",
        "content": SUMMARY,
        "timestamp": at(5),
        "compactSummary": {"through": at(8), "unread": [message["id"]]},
    }
    rows = [user("build", 0), message, reply("done", 10)]
    sid = new_session([rows[0], row, *rows[1:]])
    S._upsert_session(
        sid,
        title="t",
        custom_title=False,
        generated_title=False,
        created_at=at(0),
        updated_at=at(40),
        segments=[],
        chat_history_frontend=[*rows, user("next", 12)],
        speaker_names={},
    )
    assert [r["id"] for r in history_of(sid)] == [
        "u-build",
        "sum-1",
        "m-the port is 8123",
        "a-done",
        "u-next",
    ]


# ── The time of the row agrees with its position ──────────────────────────────


def _times(sid: str) -> list[datetime]:
    return [datetime.fromisoformat(r["timestamp"]) for r in history_of(sid)]


def test_the_row_is_not_older_than_the_reply_it_follows(monkeypatch, summaries, published):
    # The last model call began at 8 s; its reply row was written at 10 s.
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    clock(monkeypatch, 30)
    finish_turn(sid, since=8)
    stored = history_of(sid)
    assert [r["role"] for r in stored] == ["user", "assistant", "compact_summary"]
    assert _times(sid) == sorted(_times(sid))
    # The limit of what the summary holds is kept apart from the row's time.
    assert stored[-1]["compactSummary"]["through"] == at(8)


def test_the_row_is_not_newer_than_the_row_that_follows_it(monkeypatch, summaries, published):
    history = [user("build", 0), reply("done", 10)]
    sid = new_session(history)
    turn_end_compaction.bind_source(sid, 0)
    # An answer to reports lands while the summary runs.
    answer = {"id": "ans", "role": "agent_answer", "content": "", "timestamp": at(11)}
    set_history(sid, [*history, answer])
    clock(monkeypatch, 30)
    finish_turn(sid, since=8)
    assert [r["role"] for r in history_of(sid)] == [
        "user",
        "assistant",
        "compact_summary",
        "agent_answer",
    ]
    assert _times(sid) == sorted(_times(sid))


# ── A paid summary does not start after a spend cap ───────────────────────────


@pytest.fixture
def spend(monkeypatch):
    """Session and daily spend against caps, as the budget check reads them."""
    from server.costs import budget

    state = {"session": 0.0, "daily": 0.0, "caps": {}}
    monkeypatch.setattr(budget, "load_config", lambda: state["caps"])
    monkeypatch.setattr(budget, "get_session_usage", lambda sid: {"cost_usd": state["session"]})
    monkeypatch.setattr(budget, "today_spend_usd", lambda: state["daily"])
    return state


def _summary_model(monkeypatch, *, on_device: bool) -> None:
    monkeypatch.setattr(
        "server.chat.compaction.summary_runs_on_device", lambda model_key: on_device
    )


@pytest.mark.parametrize(
    "caps,spent",
    [
        ({"max_session_cost_usd": 5.0}, {"session": 5.2}),
        ({"max_daily_cost_usd": 20.0}, {"daily": 20.0}),
    ],
)
def test_a_cloud_summary_does_not_start_after_a_cap(
    monkeypatch, summaries, published, spend, caps, spent
):
    _summary_model(monkeypatch, on_device=False)
    spend["caps"] = caps
    spend.update(spent)
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    finish_turn(sid)
    assert summaries == [] and published == []
    assert [r["role"] for r in history_of(sid)] == ["user", "assistant"]


def test_a_summary_a_cap_stops_leaves_the_reason_in_the_compaction_record(
    monkeypatch, summaries, published, spend
):
    from server.chat.compaction_log import list_compactions

    _summary_model(monkeypatch, on_device=False)
    spend["caps"] = {"max_session_cost_usd": 5.0}
    spend["session"] = 5.2
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    finish_turn(sid)
    records = asyncio.run(list_compactions(sid))["records"]
    assert [(r["event"], r.get("trigger") or r.get("outcome")) for r in records] == [
        ("start", "turn-end"),
        ("end", "unchanged"),
    ]
    assert "max_session_cost_usd" in records[-1]["detail"]


def test_a_cloud_summary_under_the_caps_runs(monkeypatch, summaries, published, spend):
    _summary_model(monkeypatch, on_device=False)
    spend["caps"] = {"max_session_cost_usd": 5.0, "max_daily_cost_usd": 20.0}
    spend.update({"session": 4.9, "daily": 12.0})
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    finish_turn(sid)
    assert summaries == [sid]
    assert [r["role"] for r in history_of(sid)][-1] == "compact_summary"


def test_an_on_device_summary_runs_after_a_cap(monkeypatch, summaries, published, spend):
    _summary_model(monkeypatch, on_device=True)
    spend["caps"] = {"max_session_cost_usd": 5.0}
    spend["session"] = 9.0
    sid = new_session([user("build", 0), reply("done", 10)])
    turn_end_compaction.bind_source(sid, 0)
    finish_turn(sid)
    assert summaries == [sid]
    assert [r["role"] for r in history_of(sid)][-1] == "compact_summary"
