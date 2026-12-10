"""Golden-frame harness for the chat turn loop.

Drives ``POST /api/chat`` end-to-end with a scripted fake Bedrock client and
captures the exact SSE frame sequence the loop emits. The normalized frames
are pinned as fixtures (tests/golden_fixtures/*.json): they are the acceptance
contract the P2 turn-engine cutover must reproduce frame-for-frame, standing
in for the feature flag the direct-replacement rollout does not have.

Regenerate fixtures intentionally with:

    GOLDEN_RECORD=1 pytest tests/test_engine_golden.py

Normalization scrubs the values that legitimately vary by machine (pricing
lookups, live tool-catalog size) while pinning frame ORDER and SHAPE.
"""

import json
import os
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

# Deterministic executor registry: the app imports every executor module at
# startup; tests import modules piecemeal, so whether AnalyzeDocument (etc.)
# is registered would otherwise depend on which tests ran first in the
# session — making the pinned skill_result frames order-dependent.
import server.executors.content  # noqa: F401: registers AnalyzeDocument et al.

FIXTURES_DIR = os.path.join(os.path.dirname(__file__), "golden_fixtures")

# ── Scripted Bedrock stand-ins ────────────────────────────────────────────────


class FakeBedrockClient:
    """Serves one scripted Anthropic event stream per invoke call, in order.

    ``rounds`` is a list of lists of Anthropic stream events (dicts). A raised
    RuntimeError on exhaustion makes an unexpected extra round fail the test
    loudly instead of hanging.
    """

    def __init__(self, rounds: list[list[dict | BaseException]]):
        self._rounds = list(rounds)
        self.requests: list[dict] = []  # parsed request bodies, for assertions

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        self.requests.append(json.loads(body))
        if not self._rounds:
            raise RuntimeError("FakeBedrockClient: no scripted rounds left")
        return {"body": self._stream(self._rounds.pop(0))}

    @staticmethod
    def _stream(events):
        for ev in events:
            if callable(ev):
                # A side effect at this point of the stream (a message the
                # user sends while the model is still writing).
                ev()
                continue
            if isinstance(ev, BaseException):
                # Connection fault while reading the body (a read timeout, a
                # dropped socket): it raises out of the stream iterator.
                raise ev
            if "type" in ev:
                yield {"chunk": {"bytes": json.dumps(ev).encode()}}
            else:
                # Transport-level event (mid-stream error), delivered outside
                # the chunk envelope exactly as Bedrock does.
                yield ev

    def invoke_model(self, modelId, contentType, accept, body):
        # Compaction summarizer path; deterministic canned summary.
        return {
            "body": _Readable(
                json.dumps(
                    {
                        "content": [{"type": "text", "text": "(scripted summary)"}],
                        "stop_reason": "end_turn",
                    }
                )
            )
        }


class _Readable:
    def __init__(self, text: str):
        self._text = text

    def read(self):
        return self._text


# ── Event script builders (Anthropic stream shapes) ──────────────────────────


def msg_start(input_tokens=100, cache_read=0, cache_creation=0):
    return {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": input_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
            }
        },
    }


def text_block(text, index=0):
    return [
        {"type": "content_block_start", "index": index, "content_block": {"type": "text"}},
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "text_delta", "text": text},
        },
        {"type": "content_block_stop", "index": index},
    ]


def thinking_block(text, index=0):
    return [
        {"type": "content_block_start", "index": index, "content_block": {"type": "thinking"}},
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "thinking_delta", "thinking": text},
        },
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "signature_delta", "signature": "sig=="},
        },
        {"type": "content_block_stop", "index": index},
    ]


def tool_use_block(tool_id, name, tool_input, index=0):
    return [
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {"type": "tool_use", "id": tool_id, "name": name},
        },
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": json.dumps(tool_input)},
        },
        {"type": "content_block_stop", "index": index},
    ]


def msg_end(stop_reason="end_turn", output_tokens=50):
    return [
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": output_tokens},
        },
        {"type": "message_stop"},
    ]


# ── Runner ────────────────────────────────────────────────────────────────────


class ModelRouter:
    """One Bedrock client for a chat and the agents it starts. Each script
    is picked by the [marker] in the first message of a request, so the chat
    and every agent get rounds of their own. A script is a list of rounds,
    or a function of (request, n) that returns the round, for a model that
    reads its tool results before it calls the next tool."""

    def __init__(self, **scripts):
        self.scripts = {k: list(v) if isinstance(v, list) else v for k, v in scripts.items()}
        self.requests: dict[str, list[dict]] = {k: [] for k in scripts}

    def invoke_model_with_response_stream(self, modelId, contentType, accept, body):
        request = json.loads(body)
        first = json.dumps(request["messages"][0])
        for marker, script in self.scripts.items():
            if f"[{marker}]" not in first:
                continue
            self.requests[marker].append(request)
            if callable(script):
                rounds = [script(request, len(self.requests[marker]))]
            else:
                if not script:
                    raise RuntimeError(f"no scripted round left for [{marker}]")
                rounds = [script.pop(0)]
            return FakeBedrockClient(rounds).invoke_model_with_response_stream(
                modelId, contentType, accept, body
            )
        raise RuntimeError(f"a model call no script names: {first[:300]}")

    def invoke_model(self, *a, **kw):  # compaction is not part of these turns
        raise AssertionError("no summary call expected")


def text_round(text: str) -> list[dict]:
    """A model round that writes ``text`` and ends its turn."""
    return [msg_start(), *text_block(text), *msg_end()]


def tool_round(*calls: tuple[str, str, dict]) -> list[dict]:
    """A model round that calls each (id, tool name, input) in one reply."""
    blocks = []
    for i, (tool_id, name, tool_input) in enumerate(calls):
        blocks += tool_use_block(tool_id, name, tool_input, index=i)
    return [msg_start(), *blocks, *msg_end("tool_use")]


def tool_results(request: dict) -> list[str]:
    """The tool_result texts of the last user message of a request, in call
    order."""
    out = []
    for block in request["messages"][-1]["content"]:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            c = block["content"]
            out.append(c if isinstance(c, str) else "".join(x.get("text", "") for x in c))
    return out


def offered_tools(request: dict) -> set[str]:
    """The names of the tools a request offers, deferred ones left out."""
    return {t["name"] for t in request.get("tools", []) if not t.get("defer_loading")}


def run_chat_turn(monkeypatch, fake_client, body):
    """POST /api/chat against a scripted client; return raw SSE data lines."""
    import server.chat.engine.anthropic as engine_anthropic_mod
    import server.chat.routes as routes_mod
    import server.local.route as local_route
    from server.chat import stream_slot

    # Patch every module-level binding of the client getter — the route, the
    # compaction summarizer, and the engine's Anthropic adapter. Missing one
    # would silently send the scripted turn to REAL Bedrock.
    if hasattr(routes_mod, "_get_bedrock_client"):
        monkeypatch.setattr(routes_mod, "_get_bedrock_client", lambda: fake_client)
    # Compaction now uses one_shot, not a private Bedrock fallback binding.
    # Its exact selected model still resolves normally; only transport is fake.
    monkeypatch.setattr("server.chat.infra._get_bedrock_client", lambda: fake_client)
    monkeypatch.setattr(engine_anthropic_mod, "_get_bedrock_client", lambda: fake_client)
    # Keep the turn on the cloud Anthropic branch regardless of local config.
    monkeypatch.setattr(local_route, "local_chat_response", lambda **kw: None)
    # A GPT call no script serves fails here instead of reaching a real model
    # (an agent whose record names no model runs on the default chat model).
    # A test that scripts a GPT client patches these itself first.
    import server.openai_bedrock.runtime as oai_runtime

    def _no_gpt(*_a, **_kw):
        raise AssertionError("a GPT model call in a scripted turn")

    for name in ("build_client", "build_sync_client"):
        if getattr(getattr(oai_runtime, name), "__module__", "") == oai_runtime.__name__:
            monkeypatch.setattr(oai_runtime, name, _no_gpt)

    # Hermetic: a fire-and-forget task (title generation) must not run: it
    # would build its own REAL bedrock client in the background. Closing the coroutine
    # suppresses the un-awaited warning. Patched at the source module so both
    # the route's own spawns and the engine's post-turn hooks are covered.
    import server.infrastructure.async_tasks as async_tasks_mod

    def _swallow(coro, *, name=None):
        coro.close()

        class _T:
            def cancel(self):
                pass

        return _T()

    monkeypatch.setattr(async_tasks_mod, "spawn", _swallow)
    if hasattr(routes_mod, "spawn"):
        monkeypatch.setattr(routes_mod, "spawn", _swallow)

    stream_slot.active_streams.clear()

    app = FastAPI()
    app.include_router(routes_mod.router)
    client = TestClient(app)

    payload = {
        "question": "hello",
        "transcript": "",
        "history": [],
        "session_id": "golden-session",
        # Deterministic: no index grounding, no attachments, cloud model.
        "selected_search_indexes": [],
        "attachment_ids": [],
        "model": "opus5.5",
        **body,
    }
    with client.stream("POST", "/api/chat", json=payload) as resp:
        assert resp.status_code == 200, resp.read()
        raw = b"".join(resp.iter_raw()).decode()
    lines = [ln[len("data: ") :] for ln in raw.splitlines() if ln.startswith("data: ")]
    return lines


# ── Normalization + fixture comparison ────────────────────────────────────────

_SCRUB_KEYS = {
    # Machine-dependent: pricing files and the live tool catalog vary between
    # the dev checkout and CI. Presence and position stay pinned; values don't.
    "estimated_cost_usd": 0,
    # Wall-clock: how long a tool call took (skill_result meta.duration_ms).
    "duration_ms": 0,
}


def _scrub(obj):
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in _SCRUB_KEYS:
                out[k] = _SCRUB_KEYS[k]
            else:
                out[k] = _scrub(v)
        return out
    if isinstance(obj, list):
        return [_scrub(x) for x in obj]
    return obj


def normalize_frames(lines: list[str]) -> list:
    frames = []
    for ln in lines:
        if ln == "[DONE]":
            frames.append("[DONE]")
            continue
        try:
            frames.append(_scrub(json.loads(ln)))
        except json.JSONDecodeError:
            frames.append(ln)
    return frames


def question_id(lines: list[str]) -> str:
    return next(
        json.loads(ln)["user_question"]["tool_use_id"] for ln in lines if '"user_question"' in ln
    )


def assert_golden(name: str, lines: list[str]):
    """Compare normalized frames against the stored fixture; regenerate with
    GOLDEN_RECORD=1."""
    frames = normalize_frames(lines)
    path = os.path.join(FIXTURES_DIR, f"{name}.json")
    if os.environ.get("GOLDEN_RECORD"):
        os.makedirs(FIXTURES_DIR, exist_ok=True)
        with open(path, "w") as f:
            json.dump(frames, f, indent=2)
            f.write("\n")
        return
    assert os.path.exists(path), (
        f"Missing golden fixture {name}.json — run GOLDEN_RECORD=1 pytest "
        f"tests/test_engine_golden.py to record it from the current loop."
    )
    with open(path) as f:
        expected = json.load(f)
    assert frames == expected, (
        f"SSE frames diverged from golden fixture {name}.json. If the change "
        f"is intentional, re-record with GOLDEN_RECORD=1."
    )


class AgentCardPerson:
    """The person in a chat who answers its background agents' cards
    (server/approval/agent_asks.py), over HTTP as the chat's card does: a
    thread reads GET /api/approval/agent-cards and answers each new card
    with POST /api/approval/agent-answer."""

    def __init__(self, session_id: str, approve: bool):
        from server.approval.router import router as approval_router

        app = FastAPI()
        app.include_router(approval_router)
        self.client = TestClient(app)
        self.session_id = session_id
        self.approve = approve
        self.cards: list[dict] = []
        self.replies: list[dict] = []
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.done.is_set():
            got = self.client.get(
                "/api/approval/agent-cards", params={"session_id": self.session_id}
            ).json()
            for card in got["cards"]:
                if any(c["card_id"] == card["card_id"] for c in self.cards):
                    continue
                self.cards.append(card)
                body = {"card_id": card["card_id"], "approved": self.approve}
                self.replies.append(
                    self.client.post("/api/approval/agent-answer", json=body).json()
                )
            time.sleep(0.02)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.done.set()
        self.thread.join(timeout=5)
