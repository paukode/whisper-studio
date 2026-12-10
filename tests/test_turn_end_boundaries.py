"""What a background summary stands for, and where it is stored
(server/chat/turn_end_compaction.py, server/infrastructure/sessions.py).

- The summary is stored only in the revision of the chat the turn's history
  came from. That revision is bound to the turn when the turn starts, and
  the turn hands it back at its end: nothing looks it up by the session.
- A row the turn did not read stays after the summary, so the next prompt
  holds it one time. What the turn read is a record: the ids of the rows its
  request carried and the ids of the rows it took from its inbox.
- The time of the stored row agrees with its position.
- A paid summary is refused at its dispatch after a spend cap is reached;
  an on-device summary still runs.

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
    yield
    turn_end_compaction._running.clear()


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
    """The server's time, for the store of a row."""

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return T0 + timedelta(seconds=seconds)

    monkeypatch.setattr(S, "datetime", _Clock)


def bind(history_rev, history=(), **kw):
    """The source the route binds to a turn whose request carries ``history``."""
    return turn_end_compaction.bind_source(history_rev, list(history), **kw)


def finish_turn(
    sid: str,
    source,
    prompt_tokens: int = 312_000,
    since: float = 8,
    context: list = CONTEXT,
    **read,
) -> None:
    """The end of the turn: the handoff the runner makes, then the summary."""

    async def go():
        task = turn_end_compaction.start(
            sid, source, context, "opus", prompt_tokens, at(since), **read
        )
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


# ── The revision is bound to the turn when it gets its history ───────────────


def test_a_clear_before_the_turn_ends_leaves_no_row_and_no_event(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    source = bind(0)
    # Another window clears the chat while the turn still runs: no summary
    # worker is registered yet, so nothing stops one.
    clear_chat(sid)
    finish_turn(sid, source)
    assert history_of(sid) == []
    assert published == []
    # The stored chat is another revision already: no summary is paid for.
    assert summaries == []


def test_a_clear_while_the_summary_runs_leaves_no_row_and_no_event(monkeypatch, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    source = bind(0)

    async def compact(messages, model_key, session_id, note="", trigger="manual"):
        clear_chat(sid)
        return SUMMARY, 400_000, 2_000

    monkeypatch.setattr("server.chat.compaction.compact_on_request", compact)
    finish_turn(sid, source)
    assert history_of(sid) == []
    assert published == []


def test_a_turn_with_no_bound_revision_gets_no_summary(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, None)
    assert summaries == [] and published == []
    assert bind("0") is None  # not a revision count
    assert bind(True) is None
    finish_turn(sid, bind("0"))
    assert summaries == [] and published == []
    assert [r["role"] for r in history_of(sid)] == ["user", "assistant"]


def test_a_source_is_of_one_turn_and_never_changes():
    first, second = bind(0, [user("build", 0)]), bind(0, [user("build", 0)])
    assert first.turn_id != second.turn_id and first.seq < second.seq
    assert first.sent == {"u-build"}
    with pytest.raises(AttributeError):
        first.history_rev = 1


def test_a_continuation_keeps_the_source_its_turn_started_with(summaries, published):
    sid = new_session([user("build", 0), reply("done", 10)])
    source = bind(0)
    # The turn waits on a card. Another window clears the chat, and the
    # answer to the card comes from a window that holds the new revision.
    clear_chat(sid)
    assert bind(1, resumed=source) is source
    finish_turn(sid, bind(1, resumed=source))
    assert history_of(sid) == []
    assert summaries == [] and published == []


def test_a_continuation_with_no_turn_before_it_binds_its_own_history(summaries, published):
    """The server started again while the card waited: the continuation runs
    on the history its request carries."""
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0, resumed=None))
    assert summaries == [sid]
    assert [r["role"] for r in history_of(sid)][-1] == "compact_summary"


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _Stop(Exception):
    pass


@pytest.fixture
def post(monkeypatch):
    """POST /api/chat up to the point the turn has claimed the session and
    has its source; returns what the route bound for each request."""
    from server.chat import routes

    bound: list = []
    real = turn_end_compaction.bind_source

    def spy(history_rev, history, *, resumed=None):
        source = real(history_rev, history, resumed=resumed)
        bound.append(source)
        return source

    monkeypatch.setattr(turn_end_compaction, "bind_source", spy)

    def stop(*args, **kwargs):
        raise _Stop

    # The request ends right after the turn claimed the session.
    monkeypatch.setattr(routes.asyncio, "Queue", stop)

    def send(body):
        with pytest.raises(_Stop):
            asyncio.run(routes.chat_endpoint(_Request(body)))
        return bound[-1]

    return send


def test_the_chat_request_binds_the_revision_and_the_rows_of_its_history(post):
    """POST /api/chat binds the history_rev and the row ids its request
    carries. A continuation with no paused turn binds its own."""
    sid = f"bind-{uuid.uuid4()}"
    history = [user("first", 0), session_message("old news", 1), reply("one", 2)]
    try:
        first = post({"question": "build", "session_id": sid, "history": history, "history_rev": 3})
        stream_slot.drop(sid)
        answer = {"tool_use_id": "tu1", "content": "ok", "accepted": True}
        second = post(
            {"session_id": sid, "history": [], "history_rev": 4, "approved_tool_result": answer}
        )
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
    assert (first.history_rev, first.sent) == (3, {"u-first", "m-old news", "a-one"})
    assert (second.history_rev, second.sent) == (4, frozenset())
    assert first.turn_id != second.turn_id


@pytest.mark.parametrize("skips", [False, True])
def test_a_continuation_gets_the_source_of_the_paused_turn(post, skips):
    """The answer to a card, and a message typed while a card waits, continue
    the paused turn on the paused messages, with the source of that turn."""
    from server.chat import routes

    sid = new_session([user("build", 0)])
    try:
        first = post({"question": "build", "session_id": sid, "history": [], "history_rev": 0})
        stream_slot.drop(sid)
        # What the runner keeps when the turn stops for a card.
        routes.paused_sessions[sid] = {
            "messages": [{"role": "user", "content": "build"}],
            "pending_tool_results": [
                {"type": "tool_result", "tool_use_id": "tu1", "content": "pending"}
            ],
            "turn_source": first,
            "card_calls": {"shown-card": "tu1"},
        }
        body = {"session_id": sid, "history": [user("build", 0)], "history_rev": 5}
        if skips:
            body |= {"question": "skip that, use npm", "skipped_cards": ["shown-card"]}
        else:
            body["approved_tool_result"] = {
                "tool_use_id": "shown-card",
                "content": "ok",
                "accepted": True,
            }
        assert post(body) is first
        stream_slot.drop(sid)
        # A new message with no card to skip is a new turn.
        fresh = post({"question": "next", "session_id": sid, "history": [], "history_rev": 5})
        assert fresh is not first and fresh.history_rev == 5
    finally:
        stream_slot.drop(sid)
        midturn_inbox.clear(sid)
        routes.paused_sessions.pop(sid, None)


def test_a_turn_that_stops_for_a_card_keeps_its_source_in_the_paused_state(monkeypatch):
    import server.tool_executor as TE
    from server.chat.engine.events import RoundResult, TextDelta, Usage
    from server.chat.engine.pause import paused_sessions
    from server.chat.engine.policy import TurnPolicy
    from server.chat.engine.runner import TurnContext, run_turn

    async def fake_batch(tool_uses, **kw):
        return list(tool_uses)

    async def fake_process(states, **kw):
        results = [
            {"type": "tool_result", "tool_use_id": t["id"], "content": "wait"} for t in states
        ]
        return (results, [], True, False)

    monkeypatch.setattr(TE, "execute_tool_batch", fake_batch)
    monkeypatch.setattr(TE, "process_tool_results", fake_process)

    class _Asks:
        provider = "test"

        async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
            yield TextDelta(text="one moment")
            content = [{"type": "tool_use", "id": "tu1", "name": "echo", "input": {}}]
            yield RoundResult(stop_reason="tool_use", content=content, usage=Usage())

    sid = f"pause-{uuid.uuid4()}"
    source = bind(0)
    ctx = TurnContext(
        cost_source="chat",
        session_id=sid,
        model_key="k",
        model_id="k",
        messages=[{"role": "user", "content": "build the app"}],
        adapter=_Asks(),
        policy=TurnPolicy(max_rounds=3, completion_gate=False),
        loop=None,
        executor=None,
        tool_exec_model_id="",
        midturn_inbox=True,
        turn_source=source,
    )

    async def go():
        return [c async for c in run_turn(ctx)]

    try:
        asyncio.run(go())
        assert paused_sessions[sid]["turn_source"] is source
    finally:
        paused_sessions.pop(sid, None)
        midturn_inbox.clear(sid)


# ── A row the turn did not read stays after the summary ───────────────────────


def test_a_message_delivered_between_rounds_reaches_the_next_prompt_once(
    monkeypatch, summaries, published
):
    sid = new_session([user("build", 0)])
    source = bind(0, [])
    # Another session sends a message while the turn runs its tools. The row
    # is stored and shown, and the running turn does not read it.
    set_history(sid, [user("build", 0), session_message("the port is 8123", 5), reply("done", 10)])
    clock(monkeypatch, 30)
    finish_turn(sid, source, since=8)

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
    source = bind(0, history)
    set_history(sid, [*history, user("build", 3), reply("done", 10)])
    clock(monkeypatch, 30)
    finish_turn(sid, source, since=8)
    assert [r["role"] for r in history_of(sid)][-1] == "compact_summary"
    assert history_of(sid)[-1]["compactSummary"]["unread"] == []
    assert prompt_texts(sid) == [SUMMARY]


def test_a_report_the_turn_read_from_its_inbox_is_behind_the_summary(
    monkeypatch, summaries, published
):
    sid = new_session([user("build", 0)])
    stream_slot.claim(sid, 1.0, fresh=True)
    try:
        source = bind(0, [])
        read, unread = task_report("task-read", 4), task_report("task-late", 6)
        # The first result reaches the running turn, which reads it. The
        # producer names the row of the result (server/tasks/wake.py).
        assert midturn_inbox.push(
            sid,
            "result",
            kind=midturn_inbox.TASK_REPORT,
            payload={**read["taskReport"], "row_ids": [read["id"]]},
        )
        assert [e.kind for e in midturn_inbox.drain(sid, 1.0)] == [midturn_inbox.TASK_REPORT]
        # The second one comes while the turn waits on a card: no turn reads it.
        set_history(sid, [user("build", 0), read, unread, reply("done", 10)])
        clock(monkeypatch, 30)
        finish_turn(sid, source, since=8, read=midturn_inbox.rows_read(sid))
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
        row = task_report("task-a", 4)
        payload = {**row["taskReport"], "row_ids": [row["id"]]}
        midturn_inbox.push(sid, "result", kind=midturn_inbox.TASK_REPORT, payload=payload)
        midturn_inbox.drain(sid, 1.0)
        assert midturn_inbox.rows_read(sid) == {row["id"]}
        # A continuation is the same turn.
        stream_slot.claim(sid, 2.0, fresh=False)
        assert midturn_inbox.rows_read(sid) == {row["id"]}
        stream_slot.claim(sid, 3.0, fresh=True)
        assert midturn_inbox.rows_read(sid) == frozenset()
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
    clock(monkeypatch, 30)
    finish_turn(sid, bind(0), since=8)
    stored = history_of(sid)
    assert [r["role"] for r in stored] == ["user", "assistant", "compact_summary"]
    assert _times(sid) == sorted(_times(sid))
    # The limit of what the summary holds is kept apart from the row's time.
    assert stored[-1]["compactSummary"]["through"] == at(8)


def test_the_row_is_not_newer_than_the_row_that_follows_it(monkeypatch, summaries, published):
    history = [user("build", 0), reply("done", 10)]
    sid = new_session(history)
    source = bind(0, history)
    # An answer to reports lands while the summary runs.
    answer = {"id": "ans", "role": "agent_answer", "content": "", "timestamp": at(11)}
    set_history(sid, [*history, answer])
    clock(monkeypatch, 30)
    finish_turn(sid, source, since=8)
    assert [r["role"] for r in history_of(sid)] == [
        "user",
        "assistant",
        "compact_summary",
        "agent_answer",
    ]
    assert _times(sid) == sorted(_times(sid))


# ── A paid summary is refused at its dispatch after a spend cap ────────────

# Large enough that a short summary makes it smaller.
BIG_CONTEXT = [
    {"role": "user", "content": "build the app " + "x" * 4000},
    {"role": "assistant", "content": [{"type": "text", "text": "done " + "y" * 4000}]},
]


@pytest.fixture
def spend(monkeypatch):
    """Session and daily spend against caps, as the budget check reads them."""
    from server.costs import budget

    state = {"session": 0.0, "daily": 0.0, "caps": {}}
    monkeypatch.setattr(budget, "load_config", lambda: state["caps"])
    monkeypatch.setattr(budget, "get_session_usage", lambda sid: {"cost_usd": state["session"]})
    monkeypatch.setattr(budget, "today_spend_usd", lambda: state["daily"])
    return state


@pytest.fixture
def dispatch(monkeypatch) -> dict:
    """The real compact_on_request and summarize_messages, with the summary
    model's key, its place (cloud or this Mac) and the model call stubbed.
    ``calls`` holds the keyword arguments of each one_shot call."""
    from server.chat import compaction

    state: dict = {"local": False, "calls": [], "resolved": 0}

    def resolve(model_key):
        state["resolved"] += 1
        return "summary-model"

    def one_shot(system, user, **kw):
        state["calls"].append(kw)
        return "Short."

    monkeypatch.setattr(compaction, "_summary_model_key", resolve)
    monkeypatch.setattr(compaction, "thresholds_for", lambda *a, **k: (100_000, 120_000))
    monkeypatch.setattr("server.local.runtime.is_local_model", lambda key: state["local"])
    monkeypatch.setattr("server.infrastructure.oneshot.one_shot", one_shot)
    return state


def _roles(sid: str) -> list:
    return [r["role"] for r in history_of(sid)]


@pytest.mark.parametrize(
    "caps,spent",
    [
        ({"max_session_cost_usd": 5.0}, {"session": 5.2}),
        ({"max_daily_cost_usd": 20.0}, {"daily": 20.0}),
    ],
)
def test_a_cloud_summary_is_not_sent_after_a_cap(
    monkeypatch, dispatch, published, spend, caps, spent
):
    spend["caps"] = caps
    spend.update(spent)
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0), context=BIG_CONTEXT)
    assert dispatch["calls"] == [] and published == []
    assert _roles(sid) == ["user", "assistant"]


def test_a_summary_a_cap_stops_leaves_the_reason_in_the_compaction_record(
    monkeypatch, dispatch, published, spend
):
    from server.chat.compaction_log import list_compactions

    spend["caps"] = {"max_session_cost_usd": 5.0}
    spend["session"] = 5.2
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0), context=BIG_CONTEXT)
    records = asyncio.run(list_compactions(sid))["records"]
    assert [(r["event"], r.get("trigger") or r.get("outcome")) for r in records] == [
        ("start", "turn-end"),
        ("end", "error"),
    ]
    assert "max_session_cost_usd" in records[-1]["detail"]


def test_a_cap_reached_while_the_summary_is_prepared_stops_the_call(
    monkeypatch, dispatch, published, spend
):
    """The caps are read at the dispatch, not before the preparation: spend
    recorded while the summary input is built still stops the call."""
    from server.chat import compaction

    spend["caps"] = {"max_session_cost_usd": 5.0, "max_daily_cost_usd": 20.0}
    spend.update({"session": 1.0, "daily": 1.0})
    real_extras = compaction._summary_extras

    def extras_then_spend(messages, session_id):
        spend["daily"] = 20.5  # another session's call lands now
        return real_extras(messages, session_id)

    monkeypatch.setattr(compaction, "_summary_extras", extras_then_spend)
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0), context=BIG_CONTEXT)
    assert dispatch["calls"] == [] and published == []
    assert _roles(sid) == ["user", "assistant"]


def test_the_summary_model_is_resolved_once_and_that_model_is_called(
    monkeypatch, dispatch, published, spend
):
    spend["caps"] = {"max_session_cost_usd": 5.0}
    spend["session"] = 1.0
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0), context=BIG_CONTEXT)
    assert dispatch["resolved"] == 1
    assert [(c["engine"], c["cloud_model_key"]) for c in dispatch["calls"]] == [
        ("cloud", "summary-model")
    ]
    assert _roles(sid)[-1] == "compact_summary"


def test_a_cloud_summary_under_the_caps_runs(monkeypatch, dispatch, published, spend):
    spend["caps"] = {"max_session_cost_usd": 5.0, "max_daily_cost_usd": 20.0}
    spend.update({"session": 4.9, "daily": 12.0})
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0), context=BIG_CONTEXT)
    assert len(dispatch["calls"]) == 1
    assert _roles(sid)[-1] == "compact_summary"


def test_an_on_device_summary_runs_after_a_cap(monkeypatch, dispatch, published, spend):
    dispatch["local"] = True
    spend["caps"] = {"max_session_cost_usd": 5.0}
    spend["session"] = 9.0
    sid = new_session([user("build", 0), reply("done", 10)])
    finish_turn(sid, bind(0), context=BIG_CONTEXT)
    assert [c["engine"] for c in dispatch["calls"]] == ["summary-model"]
    assert _roles(sid)[-1] == "compact_summary"
