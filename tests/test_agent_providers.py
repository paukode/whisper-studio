"""Provider adapters: selection, canonical conversion, usage, structured output."""

import asyncio
import json

import pytest

from server.agents.providers.base import TurnUsage, get_adapter, model_key_for_id
from server.agents.providers.openai import canonical_to_responses_items


def test_adapter_selection():
    from server.agents.providers.anthropic import AnthropicBedrockAdapter
    from server.agents.providers.openai import OpenAIBedrockAdapter

    assert isinstance(get_adapter("", "global.anthropic.claude-opus-4-8"), AnthropicBedrockAdapter)
    # id-substring fallback: no key needed to route an openai id correctly
    assert isinstance(get_adapter("", "bedrock-mantle.openai.gpt-5.6-sol"), OpenAIBedrockAdapter)


def test_model_key_reverse_lookup(monkeypatch):
    from server.infrastructure import config as config_mod

    real = config_mod.load_config

    def _patched():
        cfg = dict(real())
        cfg["chat_models"] = {"opus4.8": "global.anthropic.claude-opus-4-8"}
        return cfg

    monkeypatch.setattr(config_mod, "load_config", _patched)
    assert model_key_for_id("global.anthropic.claude-opus-4-8") == "opus4.8"
    assert model_key_for_id("unknown-id") == ""


def test_turn_usage_accumulation():
    total = TurnUsage()
    total.add(TurnUsage(input_tokens=100, output_tokens=10, cache_read_tokens=50, cost_usd=0.5))
    total.add(TurnUsage(input_tokens=20, output_tokens=5, cache_creation_tokens=7, cost_usd=0.25))
    assert total.as_dict() == {
        "input_tokens": 120,
        "output_tokens": 15,
        "cache_read_tokens": 50,
        "cache_creation_tokens": 7,
        "cost_usd": 0.75,
    }


def test_a_calls_usage_is_priced_at_its_own_tier():
    # The cost is fixed per call, so a sum of calls never re-prices summed
    # counts that cross a long-context break no call did.
    from server.costs.tracker import call_cost

    counts = {
        "input_tokens": 200_000,
        "output_tokens": 50,
        "cache_read_tokens": 190_000,
        "cache_write_tokens": 0,
    }
    one = TurnUsage.from_counts(counts, "gpt5.6-sol")
    assert one.cost_usd == pytest.approx(call_cost("gpt5.6-sol", 200_000, 50, 190_000))
    total = TurnUsage()
    total.add(one)
    total.add(TurnUsage.from_counts(counts, "gpt5.6-sol"))
    assert total.cost_usd == pytest.approx(2 * one.cost_usd)


def test_canonical_to_responses_items_roundtrip_shapes():
    messages = [
        {"role": "user", "content": "do the thing"},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "hmm", "signature": "s"},
                {"type": "text", "text": "on it"},
                {"type": "tool_use", "id": "call_1", "name": "Grep", "input": {"q": "x"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "match found"}],
        },
    ]
    items = canonical_to_responses_items(messages)
    kinds = [(i.get("type") or i.get("role")) for i in items]
    assert kinds[0] == "user"
    assert "function_call" in kinds
    fc = next(i for i in items if i.get("type") == "function_call")
    assert fc["call_id"] == "call_1"
    assert json.loads(fc["arguments"]) == {"q": "x"}
    # thinking blocks never cross the provider boundary
    assert not any("thinking" in json.dumps(i) for i in items)
    # assistant text precedes its function_call
    assistant_idx = next(
        n for n, i in enumerate(items) if i.get("role") == "assistant" and "on it" in str(i)
    )
    fc_idx = items.index(fc)
    assert assistant_idx < fc_idx


class _FakeBody:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload


class _FakeBedrock:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests: list[dict] = []

    def invoke_model(self, **kwargs):
        self.requests.append(json.loads(kwargs["body"]))
        return {"body": _FakeBody(self._responses.pop(0))}


@pytest.fixture
def anthropic_adapter(monkeypatch):
    from server.agents.providers.anthropic import AnthropicBedrockAdapter

    adapter = AnthropicBedrockAdapter(model_key="opus4.8", model_id="test-model")
    fake = _FakeBedrock(
        [
            {
                "stop_reason": "end_turn",
                "content": [
                    {"type": "thinking", "thinking": "let me think", "signature": "sig"},
                    {"type": "redacted_thinking", "data": "opaque"},
                    {"type": "text", "text": "answer"},
                ],
                "usage": {
                    "input_tokens": 11,
                    "output_tokens": 7,
                    "cache_read_input_tokens": 3,
                    "cache_creation_input_tokens": 2,
                },
            }
        ]
    )
    adapter._bedrock = fake
    return adapter, fake


def test_anthropic_adapter_effort_usage_and_redacted_thinking(anthropic_adapter):
    adapter, fake = anthropic_adapter
    turn = asyncio.run(
        adapter.invoke(
            system="sys",
            messages=[{"role": "user", "content": "q"}],
            tools=[{"name": "t", "description": "d", "input_schema": {"type": "object"}}],
            max_tokens=512,
            effort_label="high",
        )
    )
    body = fake.requests[0]
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "high"}
    from server.costs.tracker import call_cost

    assert turn.usage.as_dict() == {
        "input_tokens": 11,
        "output_tokens": 7,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 2,
        "cost_usd": pytest.approx(call_cost("opus4.8", 11, 7, 3, 2)),
    }
    # redacted_thinking preserved for replay
    types = [b["type"] for b in turn.assistant_blocks]
    assert "redacted_thinking" in types
    assert turn.text == "answer"


def test_anthropic_adapter_structured_call_lets_the_model_call_emit_result(anthropic_adapter):
    adapter, fake = anthropic_adapter
    fake._responses = [
        {
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": "emit_result",
                    "input": {"verdict": "ok"},
                }
            ],
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    ]
    schema = {"type": "object", "properties": {"verdict": {"type": "string"}}}
    turn = asyncio.run(
        adapter.invoke(
            system="sys",
            messages=[{"role": "user", "content": "q"}],
            tools=None,
            max_tokens=256,
            effort_label="high",  # dropped: unset thinking is valid on every catalog model
            force_structured=schema,
        )
    )
    body = fake.requests[-1]
    assert "thinking" not in body
    # Never forced: Opus 5.5, Sonnet 5.5, Fable 5.2 and Mythos 5.2 reject that.
    assert body["tool_choice"] == {"type": "auto"}
    assert body["tools"][0]["input_schema"] == schema
    assert turn.structured_output == {"verdict": "ok"}
    assert turn.tool_calls == []  # emit_result is consumed, not dispatched


def test_openai_tier_can_orchestrate_and_its_ladder_holds_real_rungs_only():
    from server.infrastructure.effort import (
        EFFORT_TIERS,
        can_orchestrate,
        clamp_effort,
        effort_levels_for,
    )
    from server.openai_bedrock.runtime import _EFFORT_MAP

    gpt = {"effort_tier": "openai6"}
    levels = effort_levels_for(gpt, "gpt6.2-astra")
    # The capability is its own answer: it adds no rung to the ladder.
    assert can_orchestrate(gpt, "gpt6.2-astra") is True
    assert levels == EFFORT_TIERS["openai6"]
    assert set(levels) <= set(_EFFORT_MAP)
    # The top rung clamps to itself: nothing sits above it.
    assert clamp_effort(levels[-1], levels) == levels[-1]
    # A model whose entry says it cannot orchestrate keeps the same ladder.
    muted = {**gpt, "supports_ultracode": False}
    assert can_orchestrate(muted, "gpt6.2-astra") is False
    assert effort_levels_for(muted, "gpt6.2-astra") == levels


def test_run_agent_structured_schema_end_to_end(monkeypatch):
    """The loop finishes naturally, then one structured-output call distills a
    validated object into AgentResult.structured_output.

    The main loop now runs through server/chat/engine/runner.py (the shared
    turn engine interactive chat uses), so its OWN model call is scripted
    with the streaming FakeBedrockClient harness (tests/golden_harness.py),
    patched at the chat/engine adapter's own binding. _distill_structured
    (unchanged, out of scope for the migration) still goes through the OLD,
    non-streaming adapter tested elsewhere in this file — a SEPARATE client,
    patched at server.chat's own binding."""
    from server.agents.runtime import run_agent
    from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block

    fake_stream = FakeBedrockClient(
        [
            [
                msg_start(input_tokens=10),
                *text_block("the answer is 4"),
                *msg_end(stop_reason="end_turn", output_tokens=5),
            ]
        ]
    )
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake_stream)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)

    fake_old = _FakeBedrock(
        [
            {
                "stop_reason": "tool_use",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "s1",
                        "name": "emit_result",
                        "input": {"answer": 4},
                    }
                ],
                "usage": {"input_tokens": 8, "output_tokens": 3},
            },
        ]
    )
    monkeypatch.setattr("server.chat.infra._get_bedrock_client", lambda: fake_old)

    schema = {
        "type": "object",
        "properties": {"answer": {"type": "integer"}},
        "required": ["answer"],
    }
    result = asyncio.run(
        run_agent(
            "what is 2+2",
            agent_type="general",
            session_id="",
            model_id_override="test-model",
            structured_schema=schema,
        )
    )
    assert result.status == "completed"
    assert result.structured_output == {"answer": 4}
    # usage aggregated across BOTH calls (main loop turn + distillation)
    assert result.usage["input_tokens"] == 18
    assert result.usage["output_tokens"] == 8
    # the distillation request offered emit_result without forcing it
    body = fake_old.requests[-1]
    assert body["tool_choice"] == {"type": "auto"}
    assert "thinking" not in body


# ── structured distillation under tool_choice auto ───────────────────────────

_ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "integer"}},
    "required": ["answer"],
}


def _emit(result: dict) -> dict:
    return {
        "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "e1", "name": "emit_result", "input": result}],
        "usage": {"input_tokens": 4, "output_tokens": 2},
    }


def _text(text: str) -> dict:
    return {
        "stop_reason": "end_turn",
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 4, "output_tokens": 2},
    }


def _distill(replies):
    from types import SimpleNamespace

    from server.agents.providers.anthropic import AnthropicBedrockAdapter
    from server.agents.runtime_support import _distill_structured

    adapter = AnthropicBedrockAdapter(model_key="sonnet5.5", model_id="test-model")
    adapter._bedrock = _FakeBedrock(replies)
    out = asyncio.run(
        _distill_structured(
            adapter,
            "sys",
            [{"role": "user", "content": "what is 2+2"}],
            _ANSWER_SCHEMA,
            SimpleNamespace(max_tokens=100),
            TurnUsage(),
            session_id="s-distill-auto",
            model_key="sonnet5.5",
            source="agent",
        )
    )
    return out, adapter._bedrock.requests


def _last_user_text(body: dict) -> str:
    content = body["messages"][-1]["content"]
    return content if isinstance(content, str) else json.dumps(content)


def test_distillation_returns_the_object_the_model_emits_under_auto():
    out, requests = _distill([_emit({"answer": 4})])
    assert out == {"answer": 4}
    assert len(requests) == 1
    assert requests[0]["tool_choice"] == {"type": "auto"}
    assert "emit_result" in _last_user_text(requests[0])


def test_a_text_reply_gets_one_retry_that_asks_for_the_call():
    out, requests = _distill([_text("The answer is 4."), _emit({"answer": 4})])
    assert out == {"answer": 4}
    assert len(requests) == 2
    retry = requests[1]
    assert retry["tool_choice"] == {"type": "auto"}
    # The reply is shown back, then the call is asked for by name.
    assert retry["messages"][-2] == {"role": "assistant", "content": "The answer is 4."}
    assert "emit_result" in _last_user_text(retry)


def test_an_invalid_object_gets_the_schema_repair_retry():
    out, requests = _distill([_emit({"answer": "four"}), _emit({"answer": 4})])
    assert out == {"answer": 4}
    assert len(requests) == 2
    repair = _last_user_text(requests[1])
    assert "did not validate" in repair and "emit_result" in repair


def test_two_replies_without_a_valid_object_return_none():
    out, requests = _distill([_text("four"), _text("still four")])
    assert out is None
    assert len(requests) == 2


@pytest.mark.parametrize(
    "reply",
    [
        '{"answer": 4}',
        '  {"answer": 4}\n',
        '```json\n{"answer": 4}\n```',
        'Here is the result:\n\n```\n{"answer": 4}\n```',
    ],
)
def test_a_json_text_answer_on_claude_is_the_structured_object(reply):
    # The ask allows "the required JSON format" as well as the tool, and
    # nothing forces the call: a Claude reply that answers in JSON text is
    # taken, not thrown away (two such answers used to return None).
    out, requests = _distill([_text(reply)])
    assert out == {"answer": 4}
    assert len(requests) == 1


def test_a_json_text_answer_that_fails_the_schema_gets_the_repair_retry():
    out, requests = _distill([_text('{"answer": "four"}'), _text('{"answer": 4}')])
    assert out == {"answer": 4}
    assert len(requests) == 2
    assert "did not validate" in _last_user_text(requests[1])


def test_the_emit_result_call_wins_over_json_in_the_text():
    from server.agents.providers.anthropic import AnthropicBedrockAdapter

    reply = _emit({"answer": 4})
    reply["content"].insert(0, {"type": "text", "text": '{"answer": 5}'})
    adapter = AnthropicBedrockAdapter(model_key="sonnet5.5", model_id="test-model")
    adapter._bedrock = _FakeBedrock([reply])
    turn = asyncio.run(
        adapter.invoke(
            system="s",
            messages=[{"role": "user", "content": "q"}],
            tools=None,
            max_tokens=64,
            force_structured=_ANSWER_SCHEMA,
        )
    )
    assert turn.structured_output == {"answer": 4}


@pytest.mark.parametrize(
    "text",
    ["The answer is 4.", "[1, 2]", '"just a string"', "", '{"answer": 4', "```\nnot json\n```"],
)
def test_text_that_holds_no_json_object_is_not_a_result(text):
    from server.agents.providers.base import structured_from_text

    assert structured_from_text(text) is None


def test_a_plain_text_reply_is_not_read_as_a_result_outside_a_structured_call():
    from server.agents.providers.anthropic import AnthropicBedrockAdapter

    adapter = AnthropicBedrockAdapter(model_key="sonnet5.5", model_id="test-model")
    adapter._bedrock = _FakeBedrock([_text('{"answer": 4}')])
    turn = asyncio.run(
        adapter.invoke(
            system="s", messages=[{"role": "user", "content": "q"}], tools=None, max_tokens=64
        )
    )
    assert turn.structured_output is None


@pytest.mark.parametrize(
    "text",
    [
        'For example:\n```json\n{"answer": 0}\n```\nThe result:\n```json\n{"answer": 4}\n```',
        'The helper:\n```python\nprint(1)\n```\nThe result:\n```json\n{"answer": 4}\n```',
        '{"answer": 4}',
        # A later block in another language is never the answer, even when it
        # happens to parse as JSON.
        'The result:\n```json\n{"answer": 4}\n```\nThe code:\n```python\n{"answer": 0}\n```',
    ],
)
def test_a_text_answer_is_its_last_json_object(text):
    from server.agents.providers.base import structured_from_text

    assert structured_from_text(text) == {"answer": 4}
