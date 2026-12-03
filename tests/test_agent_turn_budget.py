"""Agent turn/time budget: the Settings limits + graceful finalize.

Two behaviours guarded here:

1. Every agent type runs on the one round limit and time limit in Settings
   (server/infrastructure/run_limits.py, resolved by get_agent_config): no
   preset carries numbers of its own. Time spent waiting on child agents does not
   count against the limit (tests/test_agent_child_wait.py).

2. When an agent exhausts its turn budget the loop must still yield a usable
   result: for a schema caller it distills structured output (previously the
   turn-limit path skipped distillation, so `structured_output` came back None
   and surfaced to workflow scripts as a null `agent()` result); for a plain
   caller it does one no-tools pass to extract a final answer.
"""

import asyncio
import json
from unittest.mock import AsyncMock

from server.agent_tools.schemas import SPAWN_AGENT_TOOL, TEAM_CREATE_TOOL
from server.agents.config import AGENT_TYPES, AgentConfig, get_agent_config, with_run_limits
from server.agents.runtime import run_agent
from tests.golden_harness import FakeBedrockClient, msg_end, msg_start, text_block, tool_use_block

# ── every type runs on the Settings limits ───────────────────────────────────


def _settings(monkeypatch, **values) -> None:
    monkeypatch.setattr("server.infrastructure.config.load_config", lambda: dict(values))


def test_no_preset_carries_a_limit_of_its_own():
    """One control: a preset that hard-coded rounds or time would quietly
    override Settings, the way a per-model region pin did."""
    for name, preset in AGENT_TYPES.items():
        assert preset.deadline_seconds is None, name
        assert preset.max_turns is None, name


def test_every_spawnable_type_takes_the_settings_limits(monkeypatch):
    _settings(monkeypatch, round_limit=33, time_limit_minutes=4)
    for name in AGENT_TYPES:
        cfg = get_agent_config(name)
        assert cfg.max_turns == 33, name
        assert cfg.deadline_seconds == 4 * 60, name


def test_invalid_settings_read_as_the_shipped_defaults(monkeypatch):
    from server.infrastructure.config import DEFAULTS

    for bad in (0, -5, "abc", None, True):
        _settings(monkeypatch, round_limit=bad, time_limit_minutes=bad)
        cfg = get_agent_config("general")
        assert cfg.max_turns == DEFAULTS["round_limit"], bad
        assert cfg.deadline_seconds == 60 * DEFAULTS["time_limit_minutes"], bad


def test_the_retired_agent_limits_block_has_no_effect(monkeypatch):
    _settings(
        monkeypatch,
        round_limit=33,
        time_limit_minutes=4,
        agent_limits={"default": {"max_turns": 7}, "explore": {"deadline_seconds": None}},
    )
    explore = get_agent_config("explore")
    assert (explore.max_turns, explore.deadline_seconds) == (33, 4 * 60)


def test_a_limit_set_on_a_config_built_in_code_is_kept(monkeypatch):
    _settings(monkeypatch, round_limit=33, time_limit_minutes=4)
    cfg = with_run_limits(AgentConfig(agent_type="general", max_turns=2, deadline_seconds=5))
    assert (cfg.max_turns, cfg.deadline_seconds) == (2, 5)


# ── graceful finalize at the turn limit ───────────────────────────────────────
#
# The agent loop now runs through server/chat/engine/runner.py — the same
# shared turn engine interactive chat uses — so its own model calls are
# scripted with the streaming FakeBedrockClient harness (tests/golden_
# harness.py), patched at the chat/engine adapter's own Bedrock-client
# binding. _distill_structured (unchanged, out of scope for the migration —
# chat/engine's adapters have no forced-tool-call equivalent yet) still goes
# through the OLD, non-streaming server.agents.providers adapter system, so
# it needs the OLD _FakeBedrock/_FakeBody shape patched at server.chat's own
# binding — the two are independent clients for independent call paths.


class _FakeBody:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._data


class _FakeBedrock:
    """Replays canned responses; records each request body. Backs the OLD
    non-streaming adapter system (server.agents.providers), used only by
    _distill_structured now."""

    def __init__(self, responses: list[dict]):
        self._responses = list(responses)
        self.requests: list[dict] = []

    def invoke_model(self, **kwargs):
        self.requests.append(json.loads(kwargs["body"]))
        return {"body": _FakeBody(self._responses.pop(0))}


def _patch_common(monkeypatch, fake_stream):
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake_stream)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)
    monkeypatch.setattr("server.tool_executor.route_tool", AsyncMock(return_value=("ok", [])))


def test_turn_limit_distills_structured_output(monkeypatch):
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
    }
    # Round 0: a tool call. Round 1 is max_turns=2's forced-no-tools last
    # round (the engine omits tools from that request entirely — see
    # server/chat/engine/anthropic.py's is_last_round handling), so a real
    # model has nothing left to call and just answers in text.
    fake_stream = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("t1", "Grep", {"pattern": "x"}),
                *msg_end(stop_reason="tool_use"),
            ],
            [msg_start(), *text_block("partial progress"), *msg_end(stop_reason="end_turn")],
        ]
    )
    _patch_common(monkeypatch, fake_stream)

    # The distillation pass (OLD adapter system) offers emit_result, never forced.
    structured_resp = {
        "stop_reason": "tool_use",
        "content": [
            {
                "type": "tool_use",
                "id": "s1",
                "name": "emit_result",
                "input": {"answer": "partial but usable"},
            }
        ],
    }
    fake_old = _FakeBedrock([structured_resp])
    monkeypatch.setattr("server.chat.infra._get_bedrock_client", lambda: fake_old)

    cfg = AgentConfig(agent_type="general", max_turns=2, deadline_seconds=None)
    result = asyncio.run(
        run_agent(
            "do it",
            config=cfg,
            session_id="",
            model_id_override="test-model",
            structured_schema=schema,
        )
    )
    assert result.structured_output == {"answer": "partial but usable"}
    assert result.status == "stopped"
    assert result.stopped_early is True
    assert "turn limit" in result.output.lower()
    # The distillation call left the choice to the model (tool_choice auto),
    # no retry needed since it validated on the first attempt.
    assert fake_old.requests[-1]["tool_choice"] == {"type": "auto"}
    assert len(fake_old.requests) == 1


def test_turn_limit_finalizes_text_when_no_schema(monkeypatch):
    # Round 0: a tool call. Round 1 is the forced-no-tools last round — the
    # model has nothing left to call, so its own answer IS the final text
    # (the engine's own last-round handling replaces the pre-migration
    # loop's separate manual "out of budget, give your best answer" pass).
    fake_stream = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block("t1", "Grep", {"pattern": "x"}),
                *msg_end(stop_reason="tool_use"),
            ],
            [
                msg_start(),
                *text_block("Here is my best summary so far."),
                *msg_end(stop_reason="end_turn"),
            ],
        ]
    )
    _patch_common(monkeypatch, fake_stream)

    cfg = AgentConfig(agent_type="general", max_turns=2, deadline_seconds=None)
    result = asyncio.run(
        run_agent(
            "do it",
            config=cfg,
            session_id="",
            model_id_override="test-model",
        )
    )
    assert "best summary" in result.output
    assert result.status == "stopped"
    assert result.stopped_early is True
    # The last round's request must not offer tools at all — Anthropic's
    # is_last_round handling omits the key entirely, so the model had no
    # choice but to answer in text.
    assert not fake_stream.requests[-1].get("tools")
