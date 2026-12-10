"""A chat turn that ends large is summarized in the background
(server/chat/turn_end_compaction.py).

Inside a turn, compaction starts at 90% of the input budget. A turn whose
last model call read more than TURN_END_TOKENS prompt tokens ends as usual,
and then one summary of its whole context runs in the background. The
summary is stored as a compact_summary row at its place in the chat and sent
on the session channel: it is the chat's note that the compaction happened,
and the row the next turn starts from. An edit, a delete, a switch or a
Clear of the chat stops it, and a summary that finishes after one of them is
not stored.
"""

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.infrastructure.sessions as S
from server import workspace
from server.chat import turn_end_compaction
from server.chat.compaction import CompactionError
from server.chat.engine import midturn_inbox
from server.chat.engine.events import RoundResult, TextDelta, Usage
from server.chat.engine.policy import TurnPolicy
from server.chat.engine.runner import TurnContext, run_turn
from server.infrastructure.sessions_routes import _session_event_frame
from tests.session_helpers import history_of, seed, set_history

T0 = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
SUMMARY = "[Context summary of earlier conversation]\nShort."


def client_time(seconds: float) -> str:
    """A row time as the client writes it: milliseconds and a Z."""
    when = T0 + timedelta(seconds=seconds)
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def server_time(seconds: float) -> str:
    """A time as the server writes it (datetime.now(UTC).isoformat())."""
    return (T0 + timedelta(seconds=seconds)).isoformat()


def user(text: str, seconds: float) -> dict:
    return {"id": f"u-{text}", "role": "user", "content": text, "timestamp": client_time(seconds)}


def reply(text: str, seconds: float) -> dict:
    return {
        "id": f"a-{text}",
        "role": "assistant",
        "content": text,
        "timestamp": client_time(seconds),
    }


def summary_row(seconds: float, row_id: str = "sum-1") -> dict:
    return {
        "id": row_id,
        "role": "compact_summary",
        "content": SUMMARY,
        "timestamp": server_time(seconds),
    }


CONTEXT = [
    {"role": "user", "content": "build the app"},
    {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    # The session locks are asyncio locks: each test runs its own loop.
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


def fake_summary(monkeypatch, *, fail=False, during=None) -> list:
    """Stand in for the summary model call; ``during`` runs while it runs."""
    calls: list = []

    async def compact(messages, model_key, session_id, note="", trigger="manual"):
        calls.append({"messages": messages, "model_key": model_key, "trigger": trigger})
        if during is not None:
            during()
        if fail:
            raise CompactionError("the summary model did not answer")
        return SUMMARY, 400_000, 2_000

    monkeypatch.setattr("server.chat.compaction.compact_on_request", compact)
    return calls


def start(session_id, context, prompt_tokens, since):
    """The end of a turn whose history came from revision 0 of the chat."""
    source = turn_end_compaction.bind_source(0, [])
    return turn_end_compaction.start(session_id, source, context, "opus", prompt_tokens, since)


def run_start(session_id, context, prompt_tokens, since):
    """The end of a turn in a loop, awaiting the summary it starts."""

    async def go():
        task = start(session_id, context, prompt_tokens, since)
        if task is not None:
            await task
        return task

    return asyncio.run(go())


def new_session(history: list) -> str:
    sid = str(uuid.uuid4())
    seed(sid, history=history)
    return sid


# ── When a summary starts ─────────────────────────────────────────────────────


def test_the_turn_end_limit_is_250k_prompt_tokens():
    assert turn_end_compaction.TURN_END_TOKENS == 250_000


def test_a_turn_at_or_under_the_limit_starts_nothing(monkeypatch, published):
    calls = fake_summary(monkeypatch)
    sid = new_session([user("build", 0), reply("done", 10)])
    assert run_start(sid, CONTEXT, 250_000, server_time(8)) is None
    assert run_start(sid, CONTEXT, 120_000, server_time(8)) is None
    assert run_start("", CONTEXT, 300_000, server_time(8)) is None
    assert run_start(sid, [], 300_000, server_time(8)) is None
    assert calls == [] and published == []
    assert [r["role"] for r in history_of(sid)] == ["user", "assistant"]


# ── The note in the chat ──────────────────────────────────────────────────────


def test_a_turn_over_the_limit_leaves_a_background_summary_row(monkeypatch, published):
    calls = fake_summary(monkeypatch)
    sid = new_session([user("build", 0), reply("done", 10)])
    # The last call began before the reply row was written.
    since = server_time(8)
    assert run_start(sid, CONTEXT, 312_000, since) is not None

    assert calls == [{"messages": CONTEXT, "model_key": "opus", "trigger": "turn-end"}]
    stored = history_of(sid)
    assert [r["role"] for r in stored] == ["user", "assistant", "compact_summary"]
    row = stored[-1]
    assert row["content"] == SUMMARY
    assert isinstance(row["id"], str) and row["id"]
    assert row["compactSummary"] == {
        "note": "",
        "messages": 2,
        "before_chars": 400_000,
        "after_chars": 2_000,
        "background": True,
        "before_tokens": 312_000,
        # What the summary holds: the history up to the turn's last model
        # call, with no row of the turn's time left unread.
        "through": since,
        "unread": [],
        # The row is at the end: no row below it to hold.
        "held": [],
    }
    # The chat is told, with the same row (the same id) and the revision of
    # the chat it was stored in.
    assert published == [(sid, {"type": "compact_summary", "row": row, "history_rev": 0})]


def test_a_message_sent_while_the_summary_ran_stays_after_it(monkeypatch, published):
    history = [user("build", 0), reply("done", 10)]
    sid = new_session(history)
    # The user sends the next message before the summary is back.
    fake_summary(monkeypatch, during=lambda: set_history(sid, [*history, user("next", 12)]))
    run_start(sid, CONTEXT, 312_000, server_time(8))
    stored = history_of(sid)
    assert [r["role"] for r in stored] == ["user", "assistant", "compact_summary", "user"]
    assert stored[-1]["content"] == "next"


def test_a_failed_summary_changes_nothing(monkeypatch, published):
    fake_summary(monkeypatch, fail=True)
    sid = new_session([user("build", 0), reply("done", 10)])
    run_start(sid, CONTEXT, 312_000, server_time(8))
    assert [r["role"] for r in history_of(sid)] == ["user", "assistant"]
    assert published == []


def test_a_summary_that_raises_is_logged_and_never_raised_to_the_turn(monkeypatch, caplog):
    async def broken(*args):
        raise RuntimeError("disk full")

    monkeypatch.setattr(turn_end_compaction, "_summarize", broken)

    async def go():
        task = start("s-broken", CONTEXT, 312_000, server_time(8))
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)  # the done callback runs

    with caplog.at_level(logging.ERROR, logger="whisper-studio"):
        asyncio.run(go())
    assert "Background compaction of session s-broken failed" in caplog.text
    assert "s-broken" not in turn_end_compaction._running


# ── A chat that changed while the summary ran ─────────────────────────────────


def test_a_versions_change_during_the_summary_drops_it(monkeypatch, published):
    """An edit, a delete, a switch or a Clear of the chat raises its
    history_rev. The summary can hold turns that are no longer in the chat,
    so it is not stored and nothing is sent."""
    sid = new_session([user("build", 0), reply("done", 10)])

    def edit_the_last_message():
        def change(session):
            session.chat_history = []
            session.history_rev += 1

        S.update_session(sid, change)

    fake_summary(monkeypatch, during=edit_the_last_message)
    run_start(sid, CONTEXT, 312_000, server_time(8))
    assert history_of(sid) == []
    assert published == []


def test_a_session_that_is_gone_spends_no_summary(monkeypatch, published):
    calls = fake_summary(monkeypatch)
    run_start(str(uuid.uuid4()), CONTEXT, 312_000, server_time(8))
    assert calls == [] and published == []


def _blocking_summaries(monkeypatch) -> list:
    """Summaries that run until they are stopped; returns their session ids."""
    started: list = []

    async def wait_forever(session_id, *args):
        started.append(session_id)
        await asyncio.Event().wait()

    monkeypatch.setattr(turn_end_compaction, "_summarize", wait_forever)
    return started


def test_a_newer_turn_end_summary_stops_the_older_one(monkeypatch):
    _blocking_summaries(monkeypatch)

    async def go():
        older = start("s1", CONTEXT, 312_000, server_time(8))
        await asyncio.sleep(0)
        newer = start("s1", CONTEXT, 330_000, server_time(20))
        await asyncio.sleep(0)
        assert older.cancelled()
        assert not newer.done()
        assert turn_end_compaction._running["s1"].task is newer
        newer.cancel()
        await asyncio.gather(newer, return_exceptions=True)

    asyncio.run(go())


def test_cancel_stops_the_running_summary(monkeypatch):
    _blocking_summaries(monkeypatch)

    async def go():
        task = start("s1", CONTEXT, 312_000, server_time(8))
        await asyncio.sleep(0)
        assert turn_end_compaction.cancel("s1") is True
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert turn_end_compaction.cancel("s1") is False

    asyncio.run(go())
    assert turn_end_compaction.cancel("never-started") is False


# ── The versions routes stop it ───────────────────────────────────────────────

VSID = "sess-turn-end"


@pytest.fixture
def versions_client(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: str(root))
    app = FastAPI()
    app.include_router(S.router)
    client = TestClient(app)
    rows = [user("first", 0), reply("one", 1), user("second", 2), reply("two", 3)]
    resp = client.put(
        f"/api/sessions/{VSID}",
        json={
            "title": "t",
            "createdAt": "2026-12-06T00:00:00Z",
            "updatedAt": "2026-12-06T10:00:05Z",
            "segments": [],
            "chatHistory": rows,
            "speakerNames": {},
            "historyRev": 0,
        },
    )
    assert resp.status_code == 200, resp.text
    return client


@pytest.fixture
def cancels(monkeypatch) -> list:
    got: list = []
    monkeypatch.setattr(
        "server.chat.turn_end_compaction.cancel", lambda sid: got.append(sid) or True
    )
    return got


def test_an_edit_of_the_last_message_stops_the_summary(versions_client, cancels):
    resp = versions_client.post(
        f"/api/sessions/{VSID}/versions/edit", json={"row_id": "u-second", "new_head_id": "u-2b"}
    )
    assert resp.status_code == 200, resp.text
    assert cancels == [VSID]


def test_a_clear_of_the_chat_stops_the_summary(versions_client, cancels):
    resp = versions_client.post(f"/api/sessions/{VSID}/versions/clear", json={})
    assert resp.status_code == 200, resp.text
    assert cancels == [VSID]


# ── Where the row goes ────────────────────────────────────────────────────────


def test_the_row_goes_after_the_reply_of_the_turn_it_summarizes():
    history = [user("build", 0), reply("tool card", 9), reply("done", 10)]
    placed = S.place_compact_summary(history, summary_row(8))
    assert [r["id"] for r in placed] == ["u-build", "a-tool card", "a-done", "sum-1"]


def test_the_row_goes_before_the_first_later_row_that_is_not_a_reply():
    history = [
        user("build", 0),
        reply("done", 10),
        {"id": "rep", "role": "agent_report", "content": "", "timestamp": client_time(11)},
        user("next", 12),
    ]
    placed = S.place_compact_summary(history, summary_row(8))
    assert [r["id"] for r in placed] == ["u-build", "a-done", "sum-1", "rep", "u-next"]


def test_a_time_with_no_zone_is_utc_and_rows_with_no_time_are_passed():
    history = [
        user("build", 0),
        {"id": "no-time", "role": "cron_event", "content": ""},
        {"id": "naive", "role": "user", "content": "x", "timestamp": "2026-12-06T10:00:30"},
    ]
    placed = S.place_compact_summary(history, summary_row(8))
    assert [r["id"] for r in placed] == ["u-build", "no-time", "sum-1", "naive"]


def test_a_row_with_no_time_goes_to_the_end():
    row = {"id": "s", "role": "compact_summary", "content": SUMMARY}
    placed = S.place_compact_summary([user("build", 0), user("next", 12)], row)
    assert [r["id"] for r in placed] == ["u-build", "u-next", "s"]


# ── A client save that does not hold the row yet ──────────────────────────────


def _client_save(sid: str, rows: list) -> None:
    S._upsert_session(
        sid,
        title="t",
        custom_title=False,
        generated_title=False,
        created_at="2026-12-06T00:00:00Z",
        updated_at="2026-12-06T10:00:30Z",
        segments=[],
        chat_history_frontend=rows,
        speaker_names={},
    )


def test_a_client_save_keeps_the_row_at_its_place():
    history = [user("build", 0), reply("done", 10)]
    sid = new_session([*history, summary_row(8)])
    # The window never got the event and sends the next message's save.
    _client_save(sid, [*history, user("next", 12)])
    assert [r["id"] for r in history_of(sid)] == ["u-build", "a-done", "sum-1", "u-next"]


def test_a_client_save_that_holds_the_row_does_not_double_it():
    rows = [user("build", 0), reply("done", 10), summary_row(8), user("next", 12)]
    sid = new_session(rows)
    _client_save(sid, rows)
    assert [r["id"] for r in history_of(sid)] == ["u-build", "a-done", "sum-1", "u-next"]


# ── The session channel ───────────────────────────────────────────────────────


def test_the_event_frame_carries_the_row_and_its_revision():
    row = summary_row(8)
    frame = _session_event_frame({"type": "compact_summary", "row": row, "history_rev": 2})
    assert frame == {"compact_summary": {"row": row, "history_rev": 2}}


# ── The turn hands its context over ───────────────────────────────────────────


class _Answer:
    """One round: an answer, or a tool call, with ``prompt_tokens`` of prompt."""

    provider = "test"

    def __init__(self, prompt_tokens: int, *, tool_call: bool = False, last_attempt: int = 0):
        self.prompt_tokens = prompt_tokens
        self.tool_call = tool_call
        # The prompt of the round's last request, when the round sent more
        # than one and ``prompt_tokens`` is their sum (a local retry).
        self.last_attempt = last_attempt

    async def stream_round(self, messages, tools, core_count, round_num, is_last_round):
        yield TextDelta(text="done")
        usage = Usage(input_tokens=self.prompt_tokens, context_tokens=self.last_attempt)
        if self.tool_call:
            content = [
                {"type": "text", "text": "done"},
                {"type": "tool_use", "id": f"tu{round_num}", "name": "echo", "input": {}},
            ]
            yield RoundResult(stop_reason="tool_use", content=content, usage=usage)
        else:
            content = [{"type": "text", "text": "done"}]
            yield RoundResult(stop_reason="end_turn", content=content, usage=usage)


def _tool_pipeline(monkeypatch, *, pending=False):
    import server.tool_executor as TE

    async def fake_batch(tool_uses, **kw):
        return list(tool_uses)

    async def fake_process(states, **kw):
        results = [{"type": "tool_result", "tool_use_id": t["id"], "content": "ok"} for t in states]
        return (results, [], pending, False)

    monkeypatch.setattr(TE, "execute_tool_batch", fake_batch)
    monkeypatch.setattr(TE, "process_tool_results", fake_process)


@pytest.fixture
def starts(monkeypatch) -> list:
    got: list = []
    monkeypatch.setattr(
        "server.chat.turn_end_compaction.start", lambda *args, **read: got.append(args) or None
    )
    return got


def _turn(sid: str, adapter, *, max_rounds: int = 3, chat: bool = True) -> str:
    midturn_inbox.clear(sid)
    ctx = TurnContext(
        cost_source="chat",
        session_id=sid,
        model_key="k",
        model_id="k",
        messages=[{"role": "user", "content": "build the app"}],
        adapter=adapter,
        policy=TurnPolicy(max_rounds=max_rounds, completion_gate=False),
        loop=None,
        executor=None,
        tool_exec_model_id="",
        midturn_inbox=chat,
    )

    async def go():
        return "".join([c async for c in run_turn(ctx)])

    try:
        return asyncio.run(go())
    finally:
        midturn_inbox.clear(sid)


def test_a_chat_turn_hands_its_whole_context_and_last_prompt_size_on(starts):
    before = datetime.now(UTC)
    out = _turn("turn-answer", _Answer(312_000))
    after = datetime.now(UTC)
    assert out.endswith("data: [DONE]\n\n")
    assert len(starts) == 1
    session_id, _source, context, model_key, prompt_tokens, since = starts[0]
    assert (session_id, model_key, prompt_tokens) == ("turn-answer", "k", 312_000)
    # The context is what the turn ended with: its answer included.
    assert context == [
        {"role": "user", "content": "build the app"},
        {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
    ]
    assert before <= datetime.fromisoformat(since) <= after


def test_a_round_that_asked_twice_hands_on_the_size_of_its_last_request(monkeypatch, starts):
    """A local round that asks again after an empty answer is billed for both
    requests. Neither one was over the limit: the sum must not start a
    summary, and the context readout shows one request."""
    import json

    rows: list[dict] = []
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: rows.append(kw))
    out = _turn("turn-retried", _Answer(260_000, last_attempt=131_000))
    assert [args[4] for args in starts] == [131_000]
    assert 131_000 <= turn_end_compaction.TURN_END_TOKENS < 260_000
    usage = [
        json.loads(line[len("data: ") :])["usage"]
        for line in out.split("\n\n")
        if line.startswith('data: {"usage"')
    ][-1]
    assert usage["context_used"] == 131_000
    # What was billed is the sum, in the frame and in the cost row.
    assert usage["total_prompt"] == 260_000
    assert [r["input_tokens"] for r in rows] == [260_000]


def test_a_turn_at_the_round_cap_hands_its_context_on(monkeypatch, starts):
    _tool_pipeline(monkeypatch)
    out = _turn("turn-cap", _Answer(300_000, tool_call=True), max_rounds=1)
    assert "Reached maximum tool rounds" in out
    assert len(starts) == 1
    context, prompt_tokens = starts[0][2], starts[0][4]
    assert prompt_tokens == 300_000
    assert context[1]["content"][1]["type"] == "tool_use"
    assert context[-1]["content"][0]["type"] == "tool_result"


def test_a_turn_paused_for_approval_hands_nothing_on(monkeypatch, starts):
    _tool_pipeline(monkeypatch, pending=True)
    _turn("turn-paused", _Answer(312_000, tool_call=True), max_rounds=5)
    assert starts == []


def test_a_turn_that_is_not_a_chat_turn_hands_nothing_on(starts):
    _turn("turn-agent", _Answer(312_000), chat=False)
    assert starts == []


def test_a_turn_whose_start_fails_still_ends(monkeypatch, caplog):
    def broken(*args, **read):
        raise RuntimeError("no loop")

    monkeypatch.setattr("server.chat.turn_end_compaction.start", broken)
    with caplog.at_level(logging.ERROR, logger="whisper-studio"):
        out = _turn("turn-broken", _Answer(312_000))
    assert out.endswith("data: [DONE]\n\n")
    assert "Could not start the background compaction" in caplog.text
