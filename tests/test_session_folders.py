"""A session belongs to one folder and works in it.

The folder is the one the session was started in: its first save (or its
first turn) makes the session's home in that folder's project, and every
turn of the session works there, whatever folder the UI connects meanwhile.
Only a move changes it, and the session's files go with it.
"""

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.infrastructure import session_paths
from server.infrastructure.sessions import router as sessions_router
from server.workspace import state
from server.workspace.state import connect_workspace
from tests.golden_harness import (
    FakeBedrockClient,
    msg_end,
    msg_start,
    run_chat_turn,
    text_block,
    tool_use_block,
)


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(sessions_router)
    return TestClient(app)


@pytest.fixture
def folders(tmp_path):
    a, b = tmp_path / "alpha", tmp_path / "beta"
    a.mkdir()
    b.mkdir()
    return os.path.realpath(a), os.path.realpath(b)


def _save(client, sid: str, folder: str = "", **over) -> None:
    body = {
        "id": sid,
        "title": "Split the parser",
        "createdAt": "2026-12-11T09:00:00.000Z",
        "updatedAt": "2026-12-11T09:00:00.000Z",
        "chatHistory": [],
        "segments": [],
        "speakerNames": {},
        "workspacePath": folder,
        **over,
    }
    r = client.put(f"/api/sessions/{sid}", json=body)
    assert r.status_code == 200, r.text


def _row(client, sid: str) -> dict:
    (row,) = [r for r in client.get("/api/sessions").json() if r["id"] == sid]
    return row


def test_the_first_save_puts_the_session_in_its_folder(client, folders):
    a, b = folders
    _save(client, "s1", a)
    assert session_paths.find_home("s1") == session_paths.project_dir(a)
    assert _row(client, "s1")["workspacePath"] == a
    # A later save cannot move it.
    _save(client, "s1", b, title="Renamed")
    assert _row(client, "s1")["workspacePath"] == a


def test_a_session_with_no_folder_lives_in_sessions(client):
    _save(client, "s2")
    assert session_paths.find_home("s2") == session_paths.sessions_root()
    assert _row(client, "s2")["workspacePath"] == ""


def test_a_folder_that_is_not_a_directory_means_no_folder(client, tmp_path):
    _save(client, "s3", str(tmp_path / "nowhere"))
    assert _row(client, "s3")["workspacePath"] == ""


class _ModelThatLooks(FakeBedrockClient):
    """Calls one tool, then answers. ``during`` runs while the turn is in
    flight, before the tool."""

    def __init__(self, during=None):
        super().__init__(
            [
                [
                    msg_start(),
                    *tool_use_block("tu_1", "Read", {"path": "notes.txt"}),
                    *msg_end(stop_reason="tool_use"),
                ],
                [msg_start(), *text_block("Done."), *msg_end(stop_reason="end_turn")],
            ]
        )
        self.during = during

    def invoke_model_with_response_stream(self, *args, **kwargs):
        if self.during:
            self.during()
            self.during = None
        return super().invoke_model_with_response_stream(*args, **kwargs)


@pytest.fixture
def seen(monkeypatch):
    """The workspace each tool of the turn runs in."""
    import server.tool_executor as te

    found: list = []

    async def route(name, tool_input, **kwargs):
        found.append(state.get_workspace_path())
        return "ok"

    monkeypatch.setattr(te, "route_tool", route)
    return found


def test_a_turn_works_in_its_session_folder_whatever_the_ui_shows(
    client, monkeypatch, folders, seen
):
    a, b = folders
    _save(client, "s4", a)
    connect_workspace(b)
    # The user switches folders in the UI while the turn runs.
    model = _ModelThatLooks(during=lambda: connect_workspace(b, by_user=True))

    lines = run_chat_turn(monkeypatch, model, {"session_id": "s4", "question": "go"})

    assert lines[-1] == "[DONE]"
    assert seen == [a]


def test_a_new_session_gets_its_home_from_the_turn(client, monkeypatch, folders, seen):
    a, _b = folders
    model = _ModelThatLooks()
    lines = run_chat_turn(
        monkeypatch, model, {"session_id": "s5", "question": "go", "session_folder": a}
    )
    assert lines[-1] == "[DONE]"
    assert seen == [a]
    assert session_paths.session_folder("s5") == a


def test_a_session_with_no_folder_never_works_in_the_shown_folder(
    client, monkeypatch, folders, seen
):
    a, _b = folders
    _save(client, "s6")
    connect_workspace(a)
    run_chat_turn(monkeypatch, _ModelThatLooks(), {"session_id": "s6", "question": "go"})
    assert a not in seen


def test_move_takes_the_files_along(client, folders):
    a, b = folders
    _save(client, "s7", a)
    with open(os.path.join(session_paths.scratch_dir("s7"), "keep.txt"), "w") as f:
        f.write("x")

    r = client.post("/api/sessions/s7/move", json={"path": b})

    assert r.status_code == 200, r.text
    assert r.json()["workspacePath"] == b
    assert _row(client, "s7")["workspacePath"] == b
    assert os.path.isfile(os.path.join(session_paths.scratch_dir("s7"), "keep.txt"))
    assert client.post("/api/sessions/s7/move", json={"path": ""}).json()["workspacePath"] == ""


def test_move_is_refused_while_a_turn_runs(client, folders):
    import time

    from server.chat import stream_slot

    a, b = folders
    _save(client, "s8", a)
    token = time.monotonic()
    stream_slot.claim("s8", token, fresh=True)
    try:
        r = client.post("/api/sessions/s8/move", json={"path": b})
    finally:
        stream_slot.release("s8", token, stopped=False)
    assert r.status_code == 409
    assert _row(client, "s8")["workspacePath"] == a


def test_move_to_a_folder_that_is_gone_is_refused(client, folders, tmp_path):
    a, _b = folders
    _save(client, "s9", a)
    r = client.post("/api/sessions/s9/move", json={"path": str(tmp_path / "gone")})
    assert r.status_code == 404
    assert client.post("/api/sessions/nobody/move", json={"path": ""}).status_code == 404


def test_the_migration_gives_each_row_the_folder_of_its_home(client, folders):
    import importlib

    from server.infrastructure import sessions

    a, b = folders
    _save(client, "s10", a)
    with sessions._get_conn() as conn:
        conn.execute("UPDATE sessions SET workspace_path = ? WHERE id = 's10'", (b,))
    migration = importlib.import_module("server.migrations.035_session_folder_from_home")
    with sessions._get_conn() as conn:
        migration.migrate(conn)
        migration.migrate(conn)
    assert _row(client, "s10")["workspacePath"] == a
