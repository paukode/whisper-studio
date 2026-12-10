"""Guards against uncontrolled agent fan-out: an Agent call made inside an
agent inherits the calling agent's recursion depth (so a chain of agents hits
run_agent's depth guard), a session-wide cap on concurrently-running agents
refuses a start past the limit instead of launching it, and an agent at the
depth limit does not see delegation tools in its own pool at all. Mirrors a
real incident where one request queued 56 agent slots and blew past a $600
daily cost cap.
"""

import asyncio
import json
from types import SimpleNamespace

from server import agent_tools
from server.agent_tools import spawn as spawn_mod
from server.agents import tools as agent_runtime_tools

BRIEF = {"report": "what you found", "task": "x"}


class _Bus:
    def __init__(self):
        self.events = []

    def publish(self, channel, ev):
        self.events.append((channel, ev))


def _fake_result(**overrides):
    base = dict(
        agent_id="a1",
        agent_type="explore",
        status="completed",
        stop_reason="completed",
        run_id="r1",
        turns_used=1,
        tools_called=[],
        usage={},
        output="done",
        notes="",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _capture(monkeypatch) -> list[dict]:
    monkeypatch.setattr("server.agents.event_bus.event_bus", _Bus())
    monkeypatch.setattr(spawn_mod, "_active_agent_counts", {})
    captured: list[dict] = []

    async def _fake_run_agent(task, **kwargs):
        captured.append(kwargs)
        return _fake_result()

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)
    return captured


def test_an_agent_started_inside_an_agent_runs_one_level_deeper(monkeypatch):
    captured = _capture(monkeypatch)

    asyncio.run(
        agent_tools.execute_spawn_agent(
            BRIEF, "sess1", "model-x", parent_agent_id="caller-id", depth=1
        )
    )

    assert captured[0]["depth"] == 2
    assert captured[0]["parent_agent_id"] == "caller-id"


def test_an_agent_inside_an_agent_cannot_run_in_the_background(monkeypatch):
    captured = _capture(monkeypatch)

    for extra in ({"background": True}, {"isolation": "worktree"}):
        out = asyncio.run(
            agent_tools.execute_spawn_agent(
                {**BRIEF, **extra}, "sess1", "model-x", parent_agent_id="caller-id", depth=1
            )
        )
        assert out.startswith("Error:") and "foreground" in out

    assert captured == []


def test_concurrency_slot_released_after_the_agent_completes(monkeypatch):
    monkeypatch.setattr("server.agents.event_bus.event_bus", _Bus())
    monkeypatch.setattr(spawn_mod, "_active_agent_counts", {})
    seen_during_run = {}

    async def _fake_run_agent(task, **kwargs):
        seen_during_run["count"] = spawn_mod._active_agent_counts.get("sess1")
        return _fake_result()

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)

    asyncio.run(agent_tools.execute_spawn_agent(BRIEF, "sess1", "model-x"))

    assert seen_during_run["count"] == 1
    assert spawn_mod._active_agent_counts.get("sess1", 0) == 0


def test_spawn_agent_refuses_past_concurrency_cap(monkeypatch):
    monkeypatch.setattr("server.agents.event_bus.event_bus", _Bus())
    monkeypatch.setattr(
        spawn_mod,
        "_active_agent_counts",
        {"sess1": spawn_mod.MAX_CONCURRENT_AGENTS_PER_SESSION},
    )

    async def _fake_run_agent(task, **kwargs):
        raise AssertionError("run_agent must not be called past the concurrency cap")

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)

    out = json.loads(asyncio.run(agent_tools.execute_spawn_agent(BRIEF, "sess1", "m")))
    assert out["status"] == "failed"
    assert "Concurrency limit" in out["output"]
    # The reservation must not have moved: nothing ran.
    assert spawn_mod._active_agent_counts["sess1"] == spawn_mod.MAX_CONCURRENT_AGENTS_PER_SESSION


def test_strip_delegation_tools_below_depth_limit_is_a_no_op():
    tools = [{"name": "Agent"}, {"name": "Grep"}]
    out = agent_runtime_tools.strip_delegation_tools_at_depth_limit(tools, depth=2)
    assert out == tools


def test_strip_delegation_tools_at_depth_limit_removes_agent():
    tools = [{"name": "Agent"}, {"name": "Grep"}]
    out = agent_runtime_tools.strip_delegation_tools_at_depth_limit(tools, depth=3)
    assert [t["name"] for t in out] == ["Grep"]


def test_agent_concurrency_cap_matches_the_one_agent_concurrency_knob():
    """See tests/test_audit_remainder.py: AGENT_CALL_CONCURRENCY is the ONE
    knob every agent model call is throttled through, kept equal to
    WORKFLOW_MAX_CONCURRENCY after a real past mismatch let agents get
    dispatched against a too-small pool. A THIRD, independently-chosen
    number here for the Agent tool's own session-wide cap would
    reintroduce exactly that class of bug for this path."""
    from server.agents.providers.base import AGENT_CALL_CONCURRENCY

    assert spawn_mod.MAX_CONCURRENT_AGENTS_PER_SESSION == AGENT_CALL_CONCURRENCY


def test_agent_ignores_a_session_id_in_the_tool_input(monkeypatch):
    captured = _capture(monkeypatch)

    asyncio.run(
        agent_tools.execute_spawn_agent({**BRIEF, "session_id": "other"}, "sess1", "model-x")
    )

    assert captured[0]["session_id"] == "sess1"
