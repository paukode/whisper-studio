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


# ── graceful finalize at the round limit ───────────────────────────────────────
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


def test_round_limit_distills_structured_output(monkeypatch):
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
    assert result.status == "killed"
    assert result.stopped_early is True
    assert "round limit" in result.output.lower()
    # The distillation call left the choice to the model (tool_choice auto),
    # no retry needed since it validated on the first attempt.
    assert fake_old.requests[-1]["tool_choice"] == {"type": "auto"}
    assert len(fake_old.requests) == 1


def test_round_limit_finalizes_text_when_no_schema(monkeypatch):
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
    assert result.status == "killed"
    assert result.stopped_early is True
    # The last round's request must not offer tools at all — Anthropic's
    # is_last_round handling omits the key entirely, so the model had no
    # choice but to answer in text.
    assert not fake_stream.requests[-1].get("tools")


# ── the structured result is paid work: it stays inside the run's limits ─────
#
# The extraction after a run converts its report to the requested schema with
# up to two provider requests. They belong to the run: none starts after the
# run's time is over or the session's cost cap is reached, and a request in
# flight is left at the hard end of the time.

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


class _SimClock:
    """The run's clock, moved by the test."""

    def __init__(self):
        import time as real_time

        self._real = real_time
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(self._real, name)


class _Extractor:
    """The provider adapter of the extraction: counts its requests and gives
    each the reply the test scripted (None: a reply with no object)."""

    def __init__(self, replies: list, on_request=None):
        self.replies = list(replies)
        self.requests = 0
        self._on_request = on_request

    async def invoke(self, **kw):
        from server.agents.providers.base import ProviderTurn

        self.requests += 1
        if self._on_request is not None:
            await self._on_request(self.requests)
        reply = self.replies.pop(0)
        text = "" if isinstance(reply, dict) else "Here is a summary in prose."
        return ProviderTurn(
            text=text,
            tool_calls=[],
            usage=None,
            structured_output=reply if isinstance(reply, dict) else None,
        )


def _simulated_clock(monkeypatch) -> _SimClock:
    import server.agents.run_clock as run_clock
    import server.agents.runtime as runtime_mod
    import server.chat.engine.runner as runner_mod

    clock = _SimClock()
    for module in (runner_mod, runtime_mod):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(run_clock, "POLL_S", 0.01)
    return clock


def _run_with_schema(config: AgentConfig):
    return asyncio.run(
        run_agent(
            "do it",
            config=config,
            session_id="",
            model_id_override="test-model",
            structured_schema=SCHEMA,
        )
    )


def test_a_run_cut_at_its_hard_time_limit_sends_no_extraction_request(monkeypatch):
    clock = _simulated_clock(monkeypatch)
    fake_stream = FakeBedrockClient(
        [
            [
                msg_start(),
                *text_block("The ledger has 4 rows so far."),
                *tool_use_block("t1", "Grep", {"pattern": "x"}, index=1),
                *msg_end(stop_reason="tool_use"),
            ],
        ]
    )
    monkeypatch.setattr("server.chat.engine.anthropic._get_bedrock_client", lambda: fake_stream)
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: None)

    async def blocked_tool(tool_name, tool_input, **kw):
        # The tool takes the run past its whole time and does not return.
        clock.now += 61
        await asyncio.sleep(30)
        return "late", []

    monkeypatch.setattr("server.tool_executor.route_tool", blocked_tool)
    extractor = _Extractor([{"answer": "never asked for"}])
    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: extractor)

    result = _run_with_schema(AgentConfig(agent_type="general", max_turns=5, deadline_seconds=60))

    assert (result.status, result.stop_reason) == ("killed", "deadline")
    assert extractor.requests == 0, "a paid request started after the hard time limit"
    assert result.structured_output is None
    # The caller still gets the partial report.
    assert "The ledger has 4 rows so far." in result.output


def test_the_extraction_starts_no_second_request_after_the_time_ends(monkeypatch):
    clock = _simulated_clock(monkeypatch)
    fake_stream = FakeBedrockClient(
        [[msg_start(), *text_block("FINDINGS: 4 rows."), *msg_end(stop_reason="end_turn")]]
    )
    _patch_common(monkeypatch, fake_stream)

    async def slow_first_request(n: int) -> None:
        # The first request ends after the run's time: its reply has no
        # object, and the repair request must not start.
        clock.now += 61

    extractor = _Extractor([None, {"answer": "too late"}], on_request=slow_first_request)
    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: extractor)

    result = _run_with_schema(AgentConfig(agent_type="general", max_turns=5, deadline_seconds=60))

    assert extractor.requests == 1
    assert result.structured_output is None
    assert "FINDINGS: 4 rows." in result.output


def test_an_extraction_request_in_flight_is_left_at_the_hard_time_limit(monkeypatch):
    # The simulated clock stands still, so the run keeps its whole half
    # second: the request gets that long, then the run goes on without it.
    _simulated_clock(monkeypatch)
    fake_stream = FakeBedrockClient(
        [[msg_start(), *text_block("FINDINGS: 4 rows."), *msg_end(stop_reason="end_turn")]]
    )
    _patch_common(monkeypatch, fake_stream)

    async def never_answers(n: int) -> None:
        await asyncio.sleep(30)

    extractor = _Extractor([{"answer": "never arrives"}], on_request=never_answers)
    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: extractor)
    import time as real_time

    began = real_time.monotonic()

    result = _run_with_schema(AgentConfig(agent_type="general", max_turns=5, deadline_seconds=0.5))

    assert real_time.monotonic() - began < 10, "the run waited for the request"
    assert extractor.requests == 1
    assert result.structured_output is None
    assert "FINDINGS: 4 rows." in result.output


def test_no_extraction_request_starts_over_the_cost_cap(monkeypatch):
    fake_stream = FakeBedrockClient(
        [[msg_start(), *text_block("FINDINGS: 4 rows."), *msg_end(stop_reason="end_turn")]]
    )
    _patch_common(monkeypatch, fake_stream)
    spent = {"over": False}

    def check_budget(session_id):
        if not spent["over"]:
            return None
        from server.costs.budget import BudgetExceeded

        return BudgetExceeded(kind="session", limit=1.0, current=1.2, message="over the cap")

    monkeypatch.setattr("server.costs.budget.check_budget", check_budget)
    monkeypatch.setattr("server.costs.budget.check_budget_soft", lambda *a, **k: None)

    async def cap_reached(n: int) -> None:
        spent["over"] = True

    extractor = _Extractor([None, {"answer": "over budget"}], on_request=cap_reached)
    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: extractor)

    result = _run_with_schema(AgentConfig(agent_type="general", max_turns=5, deadline_seconds=60))

    assert extractor.requests == 1, "the repair request started over the cost cap"
    assert result.structured_output is None


def test_a_round_limit_stop_with_time_left_still_gets_its_structured_result(monkeypatch):
    _simulated_clock(monkeypatch)
    fake_stream = FakeBedrockClient(
        [
            [msg_start(), *tool_use_block("t1", "Grep", {"pattern": "x"}), *msg_end("tool_use")],
            [msg_start(), *text_block("partial progress"), *msg_end(stop_reason="end_turn")],
        ]
    )
    _patch_common(monkeypatch, fake_stream)
    extractor = _Extractor([None, {"answer": "partial but usable"}])
    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: extractor)

    result = _run_with_schema(AgentConfig(agent_type="general", max_turns=2, deadline_seconds=60))

    assert (result.status, result.stop_reason) == ("killed", "round_limit")
    # Both requests ran: the reply with no object, then the repair.
    assert extractor.requests == 2
    assert result.structured_output == {"answer": "partial but usable"}


# ── one deadline, read where the request is sent ─────────────────────────────
#
# The extraction carries the moment at which the run's time ends. That moment
# is read after the cost lookup and again at the provider send, so time that
# the lookup or a wait for a free call slot took cannot let a request start
# late.


def test_time_that_ends_during_the_cost_lookup_starts_no_extraction(monkeypatch):
    clock = _simulated_clock(monkeypatch)
    fake_stream = FakeBedrockClient(
        [[msg_start(), *text_block("FINDINGS: 4 rows."), *msg_end(stop_reason="end_turn")]]
    )
    _patch_common(monkeypatch, fake_stream)
    import server.agents.run_result as run_result

    real_extraction = run_result.distill_run_output
    extracting = {"on": False}

    async def extraction(**kw):
        extracting["on"] = True
        return await real_extraction(**kw)

    def slow_lookup(session_id):
        # The lookup of the extraction takes the run past its time.
        if extracting["on"]:
            clock.now += 61
        return None

    monkeypatch.setattr(run_result, "distill_run_output", extraction)
    monkeypatch.setattr("server.costs.budget.check_budget", slow_lookup)
    extractor = _Extractor([{"answer": "too late"}])
    monkeypatch.setattr("server.agents.providers.get_adapter", lambda key, mid: extractor)

    result = _run_with_schema(AgentConfig(agent_type="general", max_turns=5, deadline_seconds=60))

    assert extractor.requests == 0, "a paid request started after the cost lookup ran late"
    assert result.structured_output is None
    assert "FINDINGS: 4 rows." in result.output


def test_time_that_ends_in_the_claude_call_queue_sends_no_extraction(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    clock = _simulated_clock(monkeypatch)
    fake_stream = FakeBedrockClient(
        [[msg_start(), *text_block("FINDINGS: 4 rows."), *msg_end(stop_reason="end_turn")]]
    )
    _patch_common(monkeypatch, fake_stream)
    provider = _FakeBedrock([{"content": [{"type": "text", "text": '{"answer": "late"}'}]}] * 2)
    monkeypatch.setattr("server.chat.infra._get_bedrock_client", lambda: provider)

    class BusyExecutor(ThreadPoolExecutor):
        """One worker with a call ahead of each new one: the new call waits
        in the queue while the run's time ends."""

        def submit(self, fn, /, *args, **kwargs):
            super().submit(lambda: setattr(clock, "now", clock.now + 61))
            return super().submit(fn, *args, **kwargs)

    busy = BusyExecutor(max_workers=1)
    monkeypatch.setattr("server.agents.providers.anthropic._executor", busy)
    try:
        result = _run_with_schema(
            AgentConfig(agent_type="general", max_turns=5, deadline_seconds=60)
        )
    finally:
        busy.shutdown(wait=True)

    assert provider.requests == [], "the queued request was sent after the run's time"
    assert result.structured_output is None
    assert "FINDINGS: 4 rows." in result.output


def test_time_that_ends_in_the_gpt_call_queue_sends_no_extraction(monkeypatch):
    from types import SimpleNamespace

    import server.agents.providers.openai as gpt
    import server.openai_bedrock.runtime as oai
    from server.agents.providers.base import TurnUsage
    from server.agents.runtime_support import _distill_structured

    posted = []

    async def create(**kwargs):
        posted.append(kwargs)
        raise AssertionError("the request was sent after the run's time")

    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr(oai, "build_client", lambda region: client)
    monkeypatch.setattr(oai, "region_for", lambda model_key: "us-east-2")
    monkeypatch.setattr("server.costs.budget.check_budget", lambda session_id: None)
    clock = _SimClock()

    async def go():
        slots = asyncio.Semaphore(1)
        monkeypatch.setattr(gpt, "_semaphore", slots)
        await slots.acquire()

        async def other_call_ends() -> None:
            # Another call holds the only slot until the run's time is over.
            await asyncio.sleep(0.05)
            clock.now += 61
            slots.release()

        other = asyncio.create_task(other_call_ends())
        out = await _distill_structured(
            gpt.OpenAIBedrockAdapter(model_key="gpt-test", model_id="openai.gpt-test"),
            "sys",
            [{"role": "user", "content": "task"}],
            SCHEMA,
            SimpleNamespace(max_tokens=100),
            TurnUsage(),
            session_id="s-queue",
            model_key="gpt-test",
            source="workflow",
            deadline=clock.now + 60,
            clock=clock.monotonic,
        )
        await other
        return out

    assert asyncio.run(go()) is None
    assert posted == []
