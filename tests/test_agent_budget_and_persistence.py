"""Two more guards from the same incident (see test_agent_recursion_guards.py
for the recursion/concurrency half):

1. Budget is checked BEFORE dispatching a new team/Agent, not only
   reactively inside that agent's own round loop — so agent N+1 never starts
   once agents 1..N's combined spend already cleared the cap, instead of
   every sibling spending real tokens just to find out on its own.
2. A finished agent's result is written into the durable task registry
   (server/tasks/registry.py) keyed by its own agent_id, the same store a
   detached agent already lands in: so Job.output/Job.status can find it
   later instead of it being gone the moment it scrolls out of context.
"""

import asyncio
from types import SimpleNamespace

from server import agent_tools
from server.agent_tools import spawn as spawn_mod
from server.costs import budget as budget_mod
from server.tasks import registry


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


def _no_budget_cap(monkeypatch):
    monkeypatch.setattr(budget_mod, "check_budget", lambda session_id: None)


def _budget_already_over(monkeypatch):
    exceeded = budget_mod.BudgetExceeded(
        kind="daily",
        limit=600.0,
        current=974.81,
        message="Daily cost $974.81 has reached the limit of $600.00.",
    )
    monkeypatch.setattr(budget_mod, "check_budget", lambda session_id: exceeded)


# ── #1: pre-flight budget check ──────────────────────────────────────────────


def test_spawn_agent_refuses_when_budget_already_exceeded(monkeypatch):
    monkeypatch.setattr("server.agents.event_bus.event_bus", _Bus())
    monkeypatch.setattr(spawn_mod, "_active_agent_counts", {})
    _budget_already_over(monkeypatch)

    async def _fail_if_called(task, **kwargs):
        raise AssertionError("run_agent must not be called once the budget is already exceeded")

    monkeypatch.setattr("server.agents.runtime.run_agent", _fail_if_called)

    import json

    out = json.loads(
        asyncio.run(
            agent_tools.execute_spawn_agent(
                {"report": "what you found", "task": "work"}, "sess1", "m"
            )
        )
    )
    assert out["status"] == "failed"
    assert "Budget exceeded" in out["output"]


def test_nested_spawn_agent_refuses_when_budget_already_exceeded(monkeypatch):
    monkeypatch.setattr(spawn_mod, "_active_agent_counts", {})
    _budget_already_over(monkeypatch)

    async def _fail_if_called(task, **kwargs):
        raise AssertionError("run_agent must not be called once the budget is already exceeded")

    monkeypatch.setattr("server.agents.runtime.run_agent", _fail_if_called)

    out = asyncio.run(
        agent_tools.execute_spawn_agent(
            {"report": "what you found", "task": "work"},
            "sess1",
            "m",
            parent_agent_id="caller-id",
            depth=1,
        )
    )
    assert "Budget exceeded" in out


# ── #2: durable output persistence ──────────────────────────────────────────


def test_spawn_agent_result_lands_in_the_task_registry(monkeypatch):
    monkeypatch.setattr("server.agents.event_bus.event_bus", _Bus())
    monkeypatch.setattr(spawn_mod, "_active_agent_counts", {})
    _no_budget_cap(monkeypatch)

    async def _fake_run_agent(task, **kwargs):
        return _fake_result(agent_id="registry-agent-2", output="Agent output")

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)

    asyncio.run(
        agent_tools.execute_spawn_agent({"report": "what you found", "task": "work"}, "sess1", "m")
    )

    task = registry.get_task("registry-agent-2")
    assert task is not None
    assert task["status"] == "completed"
    assert task["result_text"] == "Agent output"


def test_a_refused_preflight_agent_is_not_persisted(monkeypatch):
    # No agent_id was ever assigned (nothing ran) — nothing to key a registry
    # row by, and _persist_agent_result must not touch the registry at all.
    monkeypatch.setattr("server.agents.event_bus.event_bus", _Bus())
    monkeypatch.setattr(spawn_mod, "_active_agent_counts", {})
    _budget_already_over(monkeypatch)

    def _fail_if_called(*a, **k):
        raise AssertionError("registry.create_task must not be called for a refused pre-flight")

    monkeypatch.setattr(registry, "create_task", _fail_if_called)

    asyncio.run(
        agent_tools.execute_spawn_agent({"report": "what you found", "task": "work"}, "sess1", "m")
    )
