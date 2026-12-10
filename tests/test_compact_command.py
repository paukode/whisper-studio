"""The /compact command (server/chat/compact_route.py): one summary of the
whole prompt history, kept as a backend-owned compact_summary row that
stands in for every row before it."""

import asyncio
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.openai_bedrock.runtime  # noqa: F401
from server.chat import compaction
from server.chat.compact_route import router
from server.infrastructure import config, oneshot, sessions


@pytest.fixture(autouse=True)
def isolated_models(monkeypatch):
    cfg = {"model_mode": "cloud", "chat_models": {"claude": "global.anthropic.claude-haiku-4-5"}}
    monkeypatch.setattr(config, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr(compaction, "thresholds_for", lambda *a, **k: (100_000, 120_000))
    monkeypatch.setattr("server.chat.compaction_log._append", lambda *a, **k: None)
    return cfg


def history(n=10):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"message {i} " + "x" * 2000}
        for i in range(n)
    ]


def test_the_summary_is_asked_to_keep_the_users_note(monkeypatch):
    summary = Mock(return_value="Short summary.")
    monkeypatch.setattr(oneshot, "one_shot", summary)
    text, before, after = asyncio.run(
        compaction.compact_on_request(history(), "claude", "s1", note="the MCP setup steps")
    )
    prompt = summary.call_args.args[1]
    assert "the MCP setup steps" in prompt
    assert text.startswith(compaction.SUMMARY_HEADER) and "Short summary." in text
    assert after < before


def test_a_summary_that_does_not_shrink_replaces_nothing(monkeypatch):
    monkeypatch.setattr(oneshot, "one_shot", lambda *a, **k: "y" * 50_000)
    with pytest.raises(compaction.CompactionError):
        asyncio.run(compaction.compact_on_request(history(2), "claude", "s1"))


def test_the_compaction_record_names_the_trigger(monkeypatch):
    """/compact is "manual"; the summary after a long turn is "turn-end"
    (server/chat/turn_end_compaction.py)."""
    monkeypatch.setattr(oneshot, "one_shot", lambda *a, **k: "Short summary.")
    triggers = []
    monkeypatch.setattr(
        "server.chat.compaction_log.record_start",
        lambda session_id, trigger, before_chars: triggers.append(trigger),
    )
    asyncio.run(compaction.compact_on_request(history(), "claude", "s1"))
    asyncio.run(compaction.compact_on_request(history(), "claude", "s1", trigger="turn-end"))
    assert triggers == ["manual", "turn-end"]


def test_a_history_too_large_for_the_summary_model_is_summarized_without_tool_results(
    monkeypatch,
):
    """One long turn can be larger than the summary model's window: its tool
    results are cleared for the summary (the calls and every message stay)."""
    summary = Mock(return_value="Short summary.")
    monkeypatch.setattr(oneshot, "one_shot", summary)
    big = "r" * 150_000  # over the 120K-char window the fixture gives
    messages = [
        {"role": "user", "content": "read the log"},
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"p": "a"}}],
        },
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": big}]},
        {"role": "assistant", "content": "the log says the disk is full"},
    ]
    text, before, after = asyncio.run(
        compaction.compact_on_request(messages, "claude", "s1", trigger="turn-end")
    )
    prompt = summary.call_args.args[1]
    assert big not in prompt
    assert compaction.RESULT_CLEARED in prompt
    assert "the log says the disk is full" in prompt
    assert "Short summary." in text and after < before


def test_the_route_appends_a_backend_owned_row(monkeypatch):
    monkeypatch.setattr(oneshot, "one_shot", lambda *a, **k: "Short summary.")
    appended = []

    async def append(session_id, row):
        appended.append((session_id, row))
        return True

    monkeypatch.setattr(sessions, "append_message", append)
    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).post(
        "/api/sessions/s1/compact",
        json={"history": history(), "note": "keep the plan", "model": "claude"},
    )
    assert resp.status_code == 200
    row = resp.json()
    assert row["role"] == "compact_summary"
    assert row["compactSummary"]["note"] == "keep the plan"
    assert row["compactSummary"]["messages"] == 10
    assert appended == [("s1", row)]
    assert row["role"] not in sessions.PROMPT_ROLES  # a frontend save keeps it


def test_a_failed_summary_appends_nothing(monkeypatch):
    monkeypatch.setattr(oneshot, "one_shot", Mock(side_effect=RuntimeError("down")))
    append = Mock()
    monkeypatch.setattr(sessions, "append_message", append)
    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).post(
        "/api/sessions/s1/compact", json={"history": history(), "model": "claude"}
    )
    assert resp.status_code == 502
    append.assert_not_called()


def test_a_conversation_too_short_to_compact_is_refused_in_plain_words(monkeypatch):
    # A summary longer than a short history: not a fault of the model or the
    # service, so the answer says what is true and no row is written.
    monkeypatch.setattr(oneshot, "one_shot", lambda *a, **k: "y" * 50_000)
    ends = []
    monkeypatch.setattr("server.chat.compaction_log.record_end", lambda sid, **kw: ends.append(kw))
    append = Mock()
    monkeypatch.setattr(sessions, "append_message", append)
    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).post(
        "/api/sessions/s1/compact", json={"history": history(2), "model": "claude"}
    )
    assert resp.status_code == 409
    assert "too short to compact" in resp.json()["detail"]
    assert ends[-1]["detail"] == compaction.NOT_SMALLER
    append.assert_not_called()


def test_the_note_is_asked_to_be_shorter_than_the_history():
    assert "shorter than the history" in compaction._SUMMARY_INSTRUCTIONS


def test_the_model_reads_the_summary_and_only_what_follows_it():
    rows = [
        {"role": "user", "content": "old question"},
        {"role": "assistant", "content": "old answer"},
        {"role": "compact_summary", "content": "[Context summary] first"},
        {"role": "user", "content": "middle"},
        {"role": "compact_summary", "content": "[Context summary] second"},
        {"role": "user", "content": "new question"},
        {"role": "cron_event", "content": "ui only"},
    ]
    assert sessions.visible_chat_history(rows) == [
        {"role": "user", "content": "[Context summary] second"},
        {"role": "user", "content": "new question"},
    ]


# ── Every cloud summary obeys the spend caps ─────────────────────────────────


@pytest.fixture
def at_cap(monkeypatch):
    """The session cap is reached, as the budget check reads it."""
    from server.costs import budget

    monkeypatch.setattr(budget, "load_config", lambda: {"max_session_cost_usd": 5.0})
    monkeypatch.setattr(budget, "get_session_usage", lambda sid: {"cost_usd": 5.5})
    monkeypatch.setattr(budget, "today_spend_usd", lambda: 0.0)


def test_compact_after_a_cap_sends_no_call_and_appends_nothing(monkeypatch, at_cap):
    call = Mock(return_value="Short summary.")
    monkeypatch.setattr(oneshot, "one_shot", call)
    append = Mock()
    monkeypatch.setattr(sessions, "append_message", append)
    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).post(
        "/api/sessions/s1/compact", json={"history": history(), "model": "claude"}
    )
    assert resp.status_code == 502
    assert "max_session_cost_usd" in resp.json()["detail"]
    call.assert_not_called()
    append.assert_not_called()


def test_an_in_turn_summary_after_a_cap_sends_no_call(monkeypatch, at_cap):
    """Under pressure the turn goes on with its history unchanged."""
    call = Mock(return_value="Short summary.")
    monkeypatch.setattr(oneshot, "one_shot", call)
    messages = history(14)
    out = asyncio.run(
        compaction.compact_messages_with_claude(
            messages, "unused-id", session_id="s-cap", model_key="claude", trigger="pressure"
        )
    )
    assert out == messages
    call.assert_not_called()


def test_an_on_device_compact_runs_after_a_cap(monkeypatch, at_cap, isolated_models):
    isolated_models["chat_models"]["local_test"] = "local:test"
    monkeypatch.setattr("server.local.runtime.is_local_model", lambda key: key == "local_test")
    call = Mock(return_value="Short summary.")
    monkeypatch.setattr(oneshot, "one_shot", call)
    text, before, after = asyncio.run(compaction.compact_on_request(history(), "local_test", "s1"))
    assert call.call_args.kwargs["engine"] == "local_test"
    assert "Short summary." in text and after < before
