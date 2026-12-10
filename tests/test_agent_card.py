"""A blocking Agent call gets a card of its own, so the UI renders the rich
per-agent tool log (the pinned team_started/team_completed frames, and the
card id passed to run_agent as team_id), instead of the detail-less
AgentCard summary.
"""

import asyncio
import json
from types import SimpleNamespace

from server import agent_tools


class _Bus:
    def __init__(self):
        self.events = []

    def publish(self, channel, ev):
        self.events.append((channel, ev))


def test_spawn_agent_emits_its_card(monkeypatch):
    bus = _Bus()
    monkeypatch.setattr("server.agents.event_bus.event_bus", bus)
    captured = {}

    async def _fake_run_agent(task, **kwargs):
        captured.update(kwargs, task=task)
        return SimpleNamespace(
            agent_id="a1",
            agent_type="general",
            status="completed",
            stop_reason="completed",
            run_id="r1",
            turns_used=3,
            tools_called=["Grep"],
            usage={},
            output="done",
            notes="",
        )

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)

    out = json.loads(
        asyncio.run(
            agent_tools.execute_spawn_agent(
                {"report": "what you found", "task": "Catalog the docs"},
                "sess1",
                "model-x",
                effort_label="high",
            )
        )
    )

    # run_agent received the card id + agent_name so its per-agent events fold.
    assert captured["team_id"]
    assert captured["agent_name"] == "Catalog the docs"
    # The tool result carries the card id (the chat view anchors the row on it).
    assert out["card_id"] == captured["team_id"]

    phases = [(ch, ev.get("phase"), ev.get("team_id")) for ch, ev in bus.events]
    assert ("sess1", "team_started", captured["team_id"]) in phases
    assert ("sess1", "team_completed", captured["team_id"]) in phases

    started = next(ev for ch, ev in bus.events if ev.get("phase") == "team_started")
    assert started["agents"][0]["task"].startswith("Catalog the docs\n\n## Report back")
    assert started["agents"][0]["role"] == "team"


def test_spawn_label_truncates_and_takes_first_line():
    from server.agent_tools.spawn import _spawn_label

    assert _spawn_label("short task") == "short task"
    assert _spawn_label("first line\nsecond line") == "first line"
    long = "x" * 100
    out = _spawn_label(long)
    assert out.endswith("…") and len(out) <= 60


def test_spawn_agent_registers_a_stoppable_run(monkeypatch):
    # While the agent runs, _live_runs[card_id] must hold the cancellable task
    # so Stop (cancel_task, then stop_live_run) works. After completion the
    # run is removed.
    import asyncio

    from server.agent_tools.spawn import _live_runs

    bus = _Bus()
    monkeypatch.setattr("server.agents.event_bus.event_bus", bus)
    seen = {}

    async def _fake_run_agent(task, **kwargs):
        tid = kwargs["team_id"]
        seen["registered_while_running"] = "task" in _live_runs.get(tid, {})
        return SimpleNamespace(
            agent_id="a1",
            agent_type="general",
            status="completed",
            stop_reason="completed",
            run_id="r1",
            turns_used=1,
            tools_called=[],
            usage={},
            output="ok",
            notes="",
        )

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)
    out = json.loads(
        asyncio.run(
            agent_tools.execute_spawn_agent(
                {"report": "what you found", "task": "work"}, "sess1", "m"
            )
        )
    )
    assert seen["registered_while_running"] is True
    assert out["card_id"] not in _live_runs


def test_spawn_agent_card_end_fires_on_exception(monkeypatch):
    # run_agent raising must still publish team_completed, or the card is
    # persisted stuck at "running" forever.
    import asyncio

    import pytest

    bus = _Bus()
    monkeypatch.setattr("server.agents.event_bus.event_bus", bus)

    async def _boom(task, **kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr("server.agents.runtime.run_agent", _boom)
    with pytest.raises(RuntimeError):
        asyncio.run(
            agent_tools.execute_spawn_agent(
                {"report": "what you found", "task": "work"}, "sess1", "m"
            )
        )
    assert any(ev.get("phase") == "team_completed" for _ch, ev in bus.events)


def test_spawn_agent_preflight_failure_publishes_failed_row(monkeypatch):
    # Pre-flight failures (retention gate, no cloud model) return failed with
    # NO per-agent events: the card must get a synthetic failed event so the
    # row doesn't sit pending forever under a completed card.
    import asyncio

    bus = _Bus()
    monkeypatch.setattr("server.agents.event_bus.event_bus", bus)

    async def _gated(task, **kwargs):
        return SimpleNamespace(
            agent_id="",
            agent_type="general",
            status="failed",
            stop_reason="failed",
            run_id="r1",
            turns_used=0,
            tools_called=[],
            usage={},
            output="[Data retention required] enable retention",
            notes="",
        )

    monkeypatch.setattr("server.agents.runtime.run_agent", _gated)
    asyncio.run(
        agent_tools.execute_spawn_agent({"report": "what you found", "task": "work"}, "sess1", "m")
    )
    failed = [ev for _ch, ev in bus.events if ev.get("phase") == "failed"]
    assert failed and "retention" in failed[0]["error"].lower()


def test_a_background_agent_gets_no_card(monkeypatch):
    # Background runs stream to their own private channel (task-events) and
    # show in the header's task list, not as a card in the chat.
    bus = _Bus()
    monkeypatch.setattr("server.agents.event_bus.event_bus", bus)
    monkeypatch.setattr("server.tasks.agents.start_detached_agent", lambda task, **k: "task-xyz")
    out = json.loads(
        asyncio.run(
            agent_tools.execute_spawn_agent(
                {"report": "what you found", "task": "bg work", "background": True},
                "sess1",
                "model-x",
            )
        )
    )
    assert out["task_id"] == "task-xyz"
    assert not any(ev.get("phase") == "team_started" for _ch, ev in bus.events)


def test_spawn_agent_publishes_on_the_turn_event_channel(monkeypatch):
    """A turn with its own event channel (a delegated run) must see the whole
    agent story there: the scaffold, and the per-turn progress the runtime
    emits, which means run_agent has to be told the channel too. Seen live:
    without it only team_started and team_completed reached that channel."""
    bus = _Bus()
    monkeypatch.setattr("server.agents.event_bus.event_bus", bus)
    captured = {}

    async def _fake_run_agent(task, **kwargs):
        captured.update(kwargs, task=task)
        return SimpleNamespace(
            agent_id="a1",
            agent_type="general",
            status="completed",
            stop_reason="completed",
            run_id="r1",
            turns_used=1,
            tools_called=[],
            usage={},
            output="done",
            notes="",
        )

    monkeypatch.setattr("server.agents.runtime.run_agent", _fake_run_agent)

    asyncio.run(
        agent_tools.execute_spawn_agent(
            {"report": "what you found", "task": "Review protocol.py"},
            "chat-sid",
            "model-x",
            event_channel="run:r1",
        )
    )
    assert captured["event_channel"] == "run:r1"
    assert captured["session_id"] == "chat-sid"  # registry and costs stay with the session
    channels = {ch for ch, _ in bus.events}
    assert channels == {"run:r1"}
    phases = [ev.get("phase") for _, ev in bus.events]
    assert phases == ["team_started", "team_completed"]
