"""A resume runs the script of an earlier run again, so it passes the gate of a
new script (server/workflows/resume.py): only the chat that started the run
can resume it, a run that still runs cannot be resumed, and the card shows
as for a new script unless the user approved these bytes in this session.
"""

import asyncio

import pytest

from tests.test_workflow_workspace_pinning import (  # noqa: F401 (fixture)
    HARNESS_OK,
    _connect_tmp_path,
    _ManagerDBTestBase,
)

pytestmark = pytest.mark.skipif(not HARNESS_OK, reason="node/harness missing")

_SCRIPT = (
    "export const meta = { name: 'resumable', description: 'no agents', phases: ['a'] }\n"
    "phase('a')\nreturn { ok: 1 }\n"
)


def _mode(monkeypatch, mode: str) -> None:
    from server.security import permissions as P

    monkeypatch.setattr(P, "load_permissions", lambda: {"mode": mode})


def _run(tool_input: dict, session_id: str):
    from server.workflows.tools import execute_workflow_run

    return asyncio.run(execute_workflow_run(tool_input, session_id, "", None))


def _finished_run(monkeypatch, session_id: str = "chat-a") -> str:
    """A run of `session_id` that ended, started without a card (Auto mode)."""
    from server.workflows import manager

    _mode(monkeypatch, "auto")
    _, side = _run({"script": _SCRIPT}, session_id)
    run_id = side[0]["workflow_started"]["run_id"]
    manager._live.pop(run_id, None)
    return run_id


class _StillRunning:
    """What the run list reads of a live run."""

    in_flight: dict = {}

    def live_counters(self) -> dict:
        return {}


class TestResumeGate(_ManagerDBTestBase):
    def test_another_chat_cannot_resume_a_run(self, monkeypatch):
        run_id = _finished_run(monkeypatch)
        _mode(monkeypatch, "bypassPermissions")
        text, side = _run({"resume_from_run_id": run_id}, "chat-b")
        assert side == []
        assert "belongs to another chat" in text

    def test_a_run_that_still_runs_is_not_resumed(self, monkeypatch):
        from server.workflows import manager

        run_id = _finished_run(monkeypatch)
        manager._live[run_id] = _StillRunning()
        text, side = _run({"resume_from_run_id": run_id}, "chat-a")
        assert side == []
        assert "still running" in text

    def test_a_resume_asks_as_a_new_script_does(self, monkeypatch):
        run_id = _finished_run(monkeypatch)
        _mode(monkeypatch, "default")
        _, side = _run({"resume_from_run_id": run_id}, "chat-a")
        (card,) = side
        preview = card["workflow_preview"]
        assert preview["resume_from_run_id"] == run_id
        assert preview["script"] == _SCRIPT.strip()

    def test_dont_ask_refuses_a_resume(self, monkeypatch):
        run_id = _finished_run(monkeypatch)
        _mode(monkeypatch, "dontAsk")
        text, side = _run({"resume_from_run_id": run_id}, "chat-a")
        assert side == [] and "Not started" in text

    def test_bytes_approved_in_this_session_resume_with_no_card(self, monkeypatch):
        from server.workflows.launch_policy import grant_session

        run_id = _finished_run(monkeypatch)
        _mode(monkeypatch, "default")
        grant_session("chat-a", _SCRIPT)
        _, side = _run({"resume_from_run_id": run_id}, "chat-a")
        assert side[0]["workflow_started"]["resumed_from"] == run_id


class TestResumeRoute(_ManagerDBTestBase):
    def _client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from server.workflows.routes import router

        app = FastAPI()
        app.include_router(router)
        return TestClient(app)

    def test_the_card_resumes_the_run_with_its_own_snapshot(self, monkeypatch):
        from server.workflows import manager

        run_id = _finished_run(monkeypatch)
        started: dict = {}
        real_start = manager.start_run

        def spy(script, **kw):
            started.update(kw, script=script)
            return real_start(script, **kw)

        monkeypatch.setattr(manager, "start_run", spy)
        r = self._client().post(
            "/api/workflows/runs",
            json={"script": _SCRIPT, "session_id": "chat-a", "resume_from_run_id": run_id},
        )
        assert r.status_code == 200
        assert started["resume_from"] == run_id
        assert started["script"] == _SCRIPT.strip()

    def test_the_card_of_another_chat_is_refused(self, monkeypatch):
        run_id = _finished_run(monkeypatch)
        r = self._client().post(
            "/api/workflows/runs",
            json={"script": _SCRIPT, "session_id": "chat-b", "resume_from_run_id": run_id},
        )
        assert r.status_code == 403

    def test_a_card_with_other_bytes_is_refused(self, monkeypatch):
        run_id = _finished_run(monkeypatch)
        r = self._client().post(
            "/api/workflows/runs",
            json={
                "script": _SCRIPT.replace("ok: 1", "ok: 2"),
                "session_id": "chat-a",
                "resume_from_run_id": run_id,
            },
        )
        assert r.status_code == 400
