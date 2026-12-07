"""A report from agents the user stopped is kept, but wakes nobody.

When the turn that launched an agent is stopped, the agent is stopped too
and its salvage report lands as an agent_report row the next turn reads. That row must not start a wake turn: an answer appearing in
a session right after the user pressed Stop is one they did not ask for.
Reports from agents that ran on their own (background, resumed) still wake the
parent, since nobody stopped anything there.
"""

import asyncio

import pytest

from server.agents import wake


@pytest.fixture
def rows_and_wakes(monkeypatch):
    rows: list = []
    wakes: list = []
    monkeypatch.setattr(
        "server.tasks.events.emit_session_event",
        lambda sid, **kw: rows.append((sid, kw)),
    )
    monkeypatch.setattr(wake, "maybe_wake", lambda sid, payload: wakes.append((sid, payload)))
    monkeypatch.setattr("server.notifications.record_notification", lambda **kw: None)
    return rows, wakes


def _agent_reports(rows):
    return [kw["payload"] for _, kw in rows if kw.get("role") == "agent_report"]


@pytest.mark.parametrize("over_limit", [False, True], ids=["fitting", "cut"])
def test_a_stopped_spawn_keeps_its_report_without_waking_the_parent(
    monkeypatch, tmp_path, rows_and_wakes, over_limit
):
    from server.agent_tools import spawn as spawn_mod
    from server.agents import journal

    rows, wakes = rows_and_wakes
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    record = journal.AgentJournal.open(
        "ag1", session_id="stopped-sess", task="look around", agent_type="general", model="m"
    )
    report = "A\r\n" + "x" * 6001 if over_limit else "\n" + "a" * 5981 + "\r\nVERDICT: PASS\r\n"
    record.finish(stop_reason="cancelled", report=report, turns_used=1)

    async def _run():
        run_task = asyncio.ensure_future(asyncio.sleep(0))
        await run_task
        await spawn_mod._deliver_orphaned_spawn(
            "stopped-sess", "team-1", "scout", "general", "look around", "ag1", run_task
        )

    asyncio.run(_run())
    [payload] = _agent_reports(rows)
    result = payload["agents"][0]["result"]
    if over_limit:
        head, mark, last = result.splitlines()
        assert head == "A" and last == "x" * 1000
        assert "5003 characters of the report cut here" in mark
    else:
        assert result == report
    assert wakes == []


def test_a_background_agent_report_still_wakes_the_parent(rows_and_wakes):
    from server.tasks.events import emit_agent_report

    rows, wakes = rows_and_wakes
    payload = {"team_name": "Background agent: x", "agents": [{"name": "general"}]}
    emit_agent_report("idle-sess", payload)
    assert len(_agent_reports(rows)) == 1
    assert [sid for sid, _ in wakes] == ["idle-sess"]
