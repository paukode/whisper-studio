"""No model call waits more than the call cap, whatever the provider.

Field failure: two GPT calls stayed open for about 15 and 13 minutes, gave
no output, and were then retried. The rule: one call is open for at most
MODEL_CALL_CAP_S from its send, also when it still produces output, and a
stream that sends no bytes for STREAM_IDLE_CUT_S is cut. Both end as a
retryable fault, so the turn loop re-runs the round under its retry rule.

The tests shorten the cap; none waits for the real one.
"""

import asyncio
import time
import types

import httpx
import pytest

import server.chat.engine.anthropic as anthropic_mod
import server.chat.engine.events as EV
import server.chat.engine.runner as runner_mod
import server.infrastructure.model_call_limits as limits
import server.local.server_stream as SS
import server.openai_bedrock.runtime as oai
from server.chat.engine.local import LocalAdapter
from server.chat.engine.openai import OpenAIResponsesAdapter
from tests.golden_harness import (
    FakeBedrockClient,
    msg_end,
    msg_start,
    run_chat_turn,
    text_block,
)

_USER = [{"role": "user", "content": "hi"}]


@pytest.fixture
def short_cap(monkeypatch):
    monkeypatch.setattr(limits, "MODEL_CALL_CAP_S", 0.6)
    monkeypatch.setattr(runner_mod, "_ROUND_RETRY_BACKOFF_S", 0.0)
    return 0.6


async def _collect(agen):
    return [item async for item in agen]


# ── The limits themselves ────────────────────────────────────────────────────


def test_the_cap_is_ten_minutes_and_longer_than_the_idle_cut():
    assert limits.MODEL_CALL_CAP_S == 600
    assert 0 < limits.STREAM_IDLE_CUT_S < limits.MODEL_CALL_CAP_S


def test_claude_and_gpt_streams_share_one_idle_cut(monkeypatch):
    monkeypatch.setattr(oai, "_get_bearer_token", lambda region: "token")
    client = oai.build_client("us-east-1")
    assert client.timeout.read == limits.STREAM_IDLE_CUT_S
    assert anthropic_mod._STREAM_STALL_TIMEOUT_S == limits.STREAM_IDLE_CUT_S


def test_claude_header_wait_is_inside_the_cap(monkeypatch):
    """A Bedrock call holds its headers until the prompt is processed. That
    wait is the client's read timeout, so it must not pass the cap."""
    import server.chat.infra as infra

    seen = {}

    def fake_cached_client(cache, lock, region, service, **kwargs):
        seen["config"] = kwargs["config"]
        return object()

    monkeypatch.setattr(infra, "cached_client", fake_cached_client)
    infra._get_bedrock_client()
    assert seen["config"].read_timeout <= limits.MODEL_CALL_CAP_S


def test_one_shot_gpt_client_waits_less_than_the_cap(monkeypatch):
    monkeypatch.setattr(oai, "_get_bearer_token", lambda region: "token")
    client = oai.build_sync_client("us-east-1")
    assert client.timeout <= limits.MODEL_CALL_CAP_S


# ── capped ───────────────────────────────────────────────────────────────────


def test_capped_stops_a_silent_stream_at_the_deadline_and_closes_it(short_cap):
    closed = []

    async def silent():
        try:
            yield "first"
            await asyncio.sleep(30)
            yield "never"
        finally:
            closed.append(True)

    async def go():
        got = []
        started = time.monotonic()
        with pytest.raises(limits.ModelCallTimeout):
            async for item in limits.capped(silent(), limits.call_deadline()):
                got.append(item)
        return got, time.monotonic() - started

    got, elapsed = asyncio.run(go())
    assert got == ["first"]
    assert closed == [True]
    assert short_cap <= elapsed < 10


def test_capped_stops_a_stream_that_never_goes_quiet(short_cap):
    async def busy():
        while True:
            await asyncio.sleep(0.02)
            yield "piece"

    async def go():
        got = []
        with pytest.raises(limits.ModelCallTimeout):
            async for item in limits.capped(busy(), limits.call_deadline()):
                got.append(item)
        return got

    assert asyncio.run(go())


def test_capped_passes_a_stream_that_ends_in_time(short_cap):
    async def quick():
        yield 1
        yield 2

    async def go():
        return [item async for item in limits.capped(quick(), limits.call_deadline())]

    assert asyncio.run(go()) == [1, 2]


# ── Claude on Bedrock ────────────────────────────────────────────────────────


def _busy_block(block_type: str, delta_type: str, field: str, pieces: int = 60) -> list:
    """An open block whose deltas keep arriving, one each 50 ms."""
    events: list = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": block_type}}
    ]
    for _ in range(pieces):
        events.append(lambda: time.sleep(0.05))
        events.append(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": delta_type, field: "more "},
            }
        )
    return events


def test_claude_stream_that_keeps_thinking_is_stopped_and_the_round_reruns(monkeypatch, short_cap):
    client = FakeBedrockClient(
        [
            [msg_start(), *_busy_block("thinking", "thinking_delta", "thinking")],
            [msg_start(), *text_block("Recovered answer."), *msg_end()],
        ]
    )
    started = time.monotonic()
    lines = run_chat_turn(monkeypatch, client, {"question": "go"})
    joined = "\n".join(lines)

    assert "Recovered answer." in joined
    assert '"error"' not in joined
    assert "Model stream failed; retrying..." in joined
    assert len(client.requests) == 2
    assert time.monotonic() - started >= short_cap


def test_claude_stream_that_keeps_writing_its_answer_ends_at_the_cap(monkeypatch, short_cap):
    """Answer text is already on screen, so the retry rule does not re-run
    the round: the turn ends and names the limit."""
    client = FakeBedrockClient(
        [
            [msg_start(), *_busy_block("text", "text_delta", "text")],
            [msg_start(), *text_block("A second call."), *msg_end()],
        ]
    )
    lines = run_chat_turn(monkeypatch, client, {"question": "go"})
    joined = "\n".join(lines)

    assert limits.call_cap_message() in joined
    assert "A second call." not in joined
    assert len(client.requests) == 1
    assert lines[-1] == "[DONE]"


# ── GPT on Bedrock mantle ────────────────────────────────────────────────────


class _Event:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class _Stream:
    def __init__(self, gen):
        self._gen = gen
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def close(self):
        self.closed = True


def _gpt_adapter(monkeypatch, stream):
    class Responses:
        async def create(self, **kwargs):
            return stream

    monkeypatch.setattr(
        oai, "build_client", lambda region: types.SimpleNamespace(responses=Responses())
    )
    monkeypatch.setattr(oai, "region_for", lambda model_key: "us-east-1")
    return OpenAIResponsesAdapter(
        model_key="gpt6.2-sol",
        model_id="openai.gpt-6.2-sol",
        system_prompt="sys",
        effort_label="high",
    )


def _gpt_round(monkeypatch, gen):
    stream = _Stream(gen)
    adapter = _gpt_adapter(monkeypatch, stream)
    events = asyncio.run(_collect(adapter.stream_round(_USER, [], None, 0, False)))
    return events, stream


def test_gpt_stream_with_no_output_is_stopped_at_the_cap(monkeypatch, short_cap):
    """The field case: the request is accepted, then nothing the model wrote
    ever arrives."""

    async def accepted_then_nothing():
        yield _Event(type="response.created")
        await asyncio.sleep(30)

    started = time.monotonic()
    events, stream = _gpt_round(monkeypatch, accepted_then_nothing)
    elapsed = time.monotonic() - started

    assert isinstance(events[-1], EV.RoundError)
    assert events[-1].retryable
    assert events[-1].message == limits.call_cap_message()
    assert not any(isinstance(e, EV.RoundResult) for e in events)
    assert stream.closed
    assert short_cap <= elapsed < 10


def test_gpt_stream_that_keeps_reasoning_is_stopped_at_the_cap(monkeypatch, short_cap):
    async def reasoning_forever():
        yield _Event(type="response.created")
        while True:
            await asyncio.sleep(0.02)
            yield _Event(type="response.reasoning_summary_text.delta", delta="still thinking ")

    events, stream = _gpt_round(monkeypatch, reasoning_forever)

    assert isinstance(events[-1], EV.RoundError)
    assert events[-1].retryable
    assert stream.closed


def test_gpt_idle_cut_is_a_retryable_fault(monkeypatch):
    """The mantle client raises a read timeout when the stream sent no bytes
    for the idle cut. Its text is empty; the round is still retried."""

    async def cut_by_the_client():
        yield _Event(type="response.created")
        raise httpx.ReadTimeout("")

    events, _ = _gpt_round(monkeypatch, cut_by_the_client)

    assert isinstance(events[-1], EV.RoundError)
    assert events[-1].retryable


def test_gpt_round_that_ends_in_time_is_not_touched(monkeypatch, short_cap):
    async def quick():
        yield _Event(type="response.created")
        yield _Event(type="response.output_text.delta", delta="Hello.")
        yield _Event(
            type="response.completed",
            response=_Event(usage=_Event(input_tokens=3, output_tokens=2)),
        )

    events, _ = _gpt_round(monkeypatch, quick)

    assert isinstance(events[-1], EV.RoundResult)
    assert not any(isinstance(e, EV.RoundError) for e in events)


# ── On-device ────────────────────────────────────────────────────────────────


def _local_round(monkeypatch, fake_stream_round):
    monkeypatch.setattr(SS, "_stream_round", fake_stream_round)
    adapter = LocalAdapter(
        model_key="local_demo",
        base_url="http://127.0.0.1:9999",
        system_prompt="sys",
        thinking_level=None,
        tools_enabled=False,
    )
    return asyncio.run(_collect(adapter.stream_round(_USER, [], None, 0, False)))


def test_local_call_that_keeps_generating_is_stopped_at_the_cap(monkeypatch, short_cap):
    closed = []

    async def generating_forever(base_url, payload):
        try:
            while True:
                await asyncio.sleep(0.02)
                yield ("thinking", "still thinking ")
        finally:
            closed.append(True)

    started = time.monotonic()
    events = _local_round(monkeypatch, generating_forever)

    assert isinstance(events[-1], EV.RoundError)
    assert events[-1].retryable
    assert events[-1].message == limits.call_cap_message()
    assert closed == [True]
    assert short_cap <= time.monotonic() - started < 10


def test_local_transport_fault_stays_terminal(monkeypatch, short_cap):
    async def refused(base_url, payload):
        raise RuntimeError("connection refused")
        yield  # pragma: no cover

    events = _local_round(monkeypatch, refused)

    assert isinstance(events[-1], EV.RoundError)
    assert not events[-1].retryable
