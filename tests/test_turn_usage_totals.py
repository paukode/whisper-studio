"""The turn totals of the usage frame are the sum of the turn's cost rows.

A model call that ended with no result (a mid-stream fault, a retry) was
still sent and billed, and it gets a cost row. The totals the chat shows
must count it too: before, only a round that returned a result reached them,
so the footer of a turn with failed calls read lower than the cost table.
"""

import json

import pytest

import server.chat.engine.runner as runner_mod
from server.costs.tracker import prompt_token_total
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, run_chat_turn, text_block


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    monkeypatch.setattr(runner_mod, "_ROUND_RETRY_BACKOFF_S", 0.0)


@pytest.fixture
def cost_rows(monkeypatch):
    rows: list[dict] = []
    monkeypatch.setattr("server.costs.tracker.record_turn", lambda **kw: rows.append(kw))
    return rows


def _fault():
    return {"internalServerException": {"message": "boom"}}


def _frames(lines):
    return [json.loads(line) for line in lines if line.startswith("{")]


def _usage_frames(lines):
    return [f["usage"] for f in _frames(lines) if "usage" in f]


def _assert_totals_match_rows(usage, rows):
    assert usage["total_input"] == sum(r["input_tokens"] for r in rows)
    assert usage["total_output"] == sum(r["output_tokens"] for r in rows)
    assert usage["total_cache_read"] == sum(r["cache_read_tokens"] for r in rows)
    assert usage["total_cache_creation"] == sum(r["cache_creation_tokens"] for r in rows)
    assert usage["total_prompt"] == sum(
        prompt_token_total(r["input_tokens"], r["cache_read_tokens"], r["cache_creation_tokens"])
        for r in rows
    )


def test_a_retried_call_counts_in_the_turn_totals(monkeypatch, cost_rows):
    client = FakeBedrockClient(
        [
            [msg_start(input_tokens=40, cache_read=900), _fault()],
            [
                msg_start(input_tokens=60, cache_read=940, cache_creation=20),
                *text_block("Recovered answer."),
                *msg_end(stop_reason="end_turn"),
            ],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "go"})

    assert len(cost_rows) == 2
    usage = _usage_frames(lines)[-1]
    _assert_totals_match_rows(usage, cost_rows)
    # The failed call's prompt is in the total, not only the answered one.
    assert usage["total_prompt"] > usage["context_used"]


def test_a_call_that_ends_the_turn_with_an_error_sends_its_usage_first(monkeypatch, cost_rows):
    client = FakeBedrockClient(
        [[msg_start(input_tokens=40, cache_read=900), *text_block("partial"), _fault()]]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "go"})
    frames = _frames(lines)

    assert len(cost_rows) == 1
    kinds = [
        next(k for k in ("usage", "error") if k in f) for f in frames if {"usage", "error"} & set(f)
    ]
    assert kinds == ["usage", "error"]
    usage = _usage_frames(lines)[-1]
    _assert_totals_match_rows(usage, cost_rows)
    # No answer came back: the frame does not move the context meter.
    assert "context_used" not in usage


def test_a_call_the_provider_never_started_adds_nothing(monkeypatch, cost_rows):
    client = FakeBedrockClient([[_fault()] for _ in range(6)])
    lines = run_chat_turn(monkeypatch, client, {"question": "go"})

    assert cost_rows == []
    assert _usage_frames(lines) == []


def test_a_saved_session_keeps_the_cached_part_of_a_message():
    # The token line of a reloaded session reads the same numbers: the save
    # path stores each message whole, the cached counts of _usage included.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.infrastructure.sessions import router as sessions_router

    app = FastAPI()
    app.include_router(sessions_router)
    client = TestClient(app)
    usage = {
        "input_tokens": 118_400,
        "output_tokens": 2012,
        "cache_read_tokens": 118_000,
        "cache_write_tokens": 396,
    }
    session = {
        "id": "usage-kept",
        "title": "Quarterly report",
        "createdAt": "2026-11-02T08:00:00.000Z",
        "updatedAt": "2026-11-02T08:05:00.000Z",
        "chatHistory": [
            {"role": "user", "content": "summarize it", "timestamp": "2026-11-02T08:00Z"},
            {
                "role": "assistant",
                "content": "Done.",
                "timestamp": "2026-11-02T08:01Z",
                "_usage": usage,
            },
        ],
        "segments": [],
        "speakerNames": {},
    }
    assert client.put("/api/sessions/usage-kept", json=session).status_code == 200
    loaded = client.get("/api/sessions/usage-kept").json()
    assert loaded["chatHistory"][1]["_usage"] == usage
