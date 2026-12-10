"""Exercise the real SDK retry loops. Only their HTTP transports are fakes."""

import asyncio
import io
import json
import threading
from types import SimpleNamespace

import httpx2
import openai
import pytest
from botocore.awsrequest import AWSResponse
from botocore.retries.adaptive import ClientRateLimiter
from urllib3.response import HTTPResponse

from server.agents.providers.anthropic import AnthropicBedrockAdapter
from server.agents.providers.base import TurnUsage
from server.agents.providers.openai import OpenAIBedrockAdapter
from server.agents.runtime_support import _distill_structured
from server.chat import infra
from server.costs import budget, tracker
from server.openai_bedrock import runtime as oai
from tests.cost_rows import session_cost_rows


async def _distill(adapter, session, **limits):
    return await _distill_structured(
        adapter,
        "sys",
        [{"role": "user", "content": session}],
        {"type": "object", "required": ["ok"]},
        SimpleNamespace(max_tokens=32),
        TurnUsage(),
        session_id=session,
        model_key=adapter.model_key,
        source="workflow",
        **limits,
    )


@pytest.mark.parametrize("attempt", ["initial", "retry"])
@pytest.mark.parametrize("limit", ["session", "deadline", "under-budget"])
def test_bedrock_dispatch_after_sdk_pacing(monkeypatch, attempt, limit):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setattr(budget, "load_config", lambda: {"max_session_cost_usd": 1.0})
    adapter = AnthropicBedrockAdapter(model_key="sonnet5.5", model_id="anthropic.test")
    entered, release = threading.Event(), threading.Event()
    sends = []
    now = 0

    # Pause at botocore's actual adaptive before-send handler, but control
    # its token wait deterministically. A more-specific before-send hook
    # would run too early. A second session on the same client must pass.
    original = ClientRateLimiter.on_sending_request

    # Client creation binds the handler, so arrange a fresh client below.
    def pacing(limiter, request, **kwargs):
        body = json.loads(request.body)
        if body["messages"][0]["content"] == "queued" and (attempt == "initial" or sends):
            entered.set()
            assert release.wait(10)
        return original(limiter, request, **kwargs)

    monkeypatch.setattr(ClientRateLimiter, "on_sending_request", pacing)
    monkeypatch.setattr(infra, "_BEDROCK_CLIENTS", {})
    client = infra._get_bedrock_client()

    def send(request):
        who = json.loads(request.body)["messages"][0]["content"]
        sends.append(who)
        if attempt == "retry" and sends == ["queued"]:
            status, payload = 429, {"message": "throttled"}
            headers = {"x-amzn-errortype": "ThrottlingException"}
        else:
            status, payload = (
                200,
                {
                    "content": [{"type": "tool_use", "name": "emit_result", "input": {"ok": True}}],
                    "usage": {"input_tokens": 10, "output_tokens": 2},
                },
            )
            headers = {}
        raw = json.dumps(payload).encode()
        headers.update({"content-type": "application/json", "content-length": str(len(raw))})
        return AWSResponse(
            request.url, status, headers, HTTPResponse(io.BytesIO(raw), preload_content=False)
        )

    monkeypatch.setattr(client._endpoint.http_session, "send", send)

    async def run():
        nonlocal now
        queued = asyncio.create_task(_distill(adapter, "queued", deadline=60, clock=lambda: now))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            if limit == "session":
                tracker.record_turn("queued", 1, "sonnet5.5", 500_000, 0, source="chat")
            if limit == "deadline":
                now = 60
            assert await _distill(adapter, "independent") == {"ok": True}
        finally:
            release.set()
        return await queued

    allowed = limit == "under-budget"
    assert asyncio.run(run()) == ({"ok": True} if allowed else None)
    assert sends == (["queued"] if attempt == "retry" else []) + ["independent"] + (
        ["queued"] if allowed else []
    )
    assert sum(r["source"] == "workflow" for r in session_cost_rows("queued")) == int(allowed)


@pytest.mark.parametrize("limit", ["daily", "deadline", "under-budget"])
def test_gpt_rechecks_limits_before_retrying_the_post(monkeypatch, limit):
    monkeypatch.setattr(budget, "load_config", lambda: {"max_daily_cost_usd": 1.0})
    monkeypatch.setattr(oai, "_get_bearer_token", lambda region: "test")
    adapter = OpenAIBedrockAdapter(model_key="gpt-test", model_id="openai.test")
    posts = []
    now = 0

    async def send(request):
        nonlocal now
        posts.append(request.method)
        if len(posts) == 1:
            tracker.record_turn(
                "sibling", 1, "sonnet5.5", 500_000 if limit == "daily" else 1, 0, source="chat"
            )
            if limit == "deadline":
                now = 60
            return httpx2.Response(
                429, headers={"retry-after-ms": "1"}, json={"error": {"message": "throttled"}}
            )
        return httpx2.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"type":"response.output_text.delta","delta":"{\\"ok\\":true}"}\n\ndata: [DONE]\n\n',
        )

    # The app's own client and request hook, over a fake transport.
    monkeypatch.setattr(
        openai,
        "DefaultAsyncHttpx2Client",
        lambda **kw: httpx2.AsyncClient(transport=httpx2.MockTransport(send), **kw),
    )
    allowed = limit == "under-budget"
    assert asyncio.run(_distill(adapter, "queued", deadline=60, clock=lambda: now)) == (
        {"ok": True} if allowed else None
    )
    assert posts == ["POST"] * (2 if allowed else 1)
    assert len(session_cost_rows("queued")) == int(allowed)
