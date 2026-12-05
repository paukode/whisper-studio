"""Undo of one approved write (server/workspace/rewind.py and
POST /api/workspace/undo).

The copies are taken when the approved write runs, in the rewind store of
the session that wrote, keyed by the tool_use id, so Undo puts back the file
from immediately before THAT write. It refuses, and changes nothing, when
the file is not as the write left it.
"""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import workspace
from server.approval.executors import _do_write
from server.workspace import rewind
from server.workspace import router as ws_router

SID = "sess-undo"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: str(root))
    return root


def _client():
    app = FastAPI()
    app.include_router(ws_router)
    return TestClient(app)


def _write(path: str, content: str, tool_use_id: str | None, session_id: str | None = SID):
    payload = {"path": path, "content": content}
    if session_id:
        payload["session_id"] = session_id
    if tool_use_id:
        payload["__tool_use_id__"] = tool_use_id
    outcome = asyncio.run(_do_write(payload))
    assert outcome.ok, outcome.error


def _undo(tool_use_id: str, session_id: str = SID):
    return _client().post(
        "/api/workspace/undo", json={"tool_use_id": tool_use_id, "session_id": session_id}
    )


def test_undo_after_one_write_restores_the_exact_bytes(ws):
    (ws / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    _write("a.txt", "ONE\nTWO\n", "toolu_1")
    assert (ws / "a.txt").read_bytes() == b"ONE\nTWO\n"
    resp = _undo("toolu_1")
    assert resp.status_code == 200, resp.text
    assert resp.json()["restored"] is True
    assert (ws / "a.txt").read_bytes() == b"one\r\ntwo\r\n"
    # The change is undone: a second undo has nothing to put back.
    assert _undo("toolu_1").status_code == 404


def test_two_writes_to_one_file_undo_in_order(ws):
    (ws / "a.txt").write_text("v0\n")
    _write("a.txt", "v1\n", "toolu_a")
    _write("a.txt", "v2\n", "toolu_b")
    # The earlier write first: the file is not as that write left it.
    early = _undo("toolu_a")
    assert early.status_code == 409
    assert (ws / "a.txt").read_text() == "v2\n"
    assert _undo("toolu_b").status_code == 200
    assert (ws / "a.txt").read_text() == "v1\n"
    assert _undo("toolu_a").status_code == 200
    assert (ws / "a.txt").read_text() == "v0\n"


def test_undo_is_refused_after_an_outside_edit(ws):
    (ws / "a.txt").write_text("before\n")
    _write("a.txt", "after\n", "toolu_1")
    (ws / "a.txt").write_text("after\nthe user typed this\n")
    resp = _undo("toolu_1")
    assert resp.status_code == 409
    assert "changed after" in resp.json()["error"]
    assert (ws / "a.txt").read_text() == "after\nthe user typed this\n"
    # The copy is still there for when the user puts the file back.
    assert rewind.undoable(SID, "toolu_1")


def test_undo_of_a_created_file_removes_it(ws):
    _write("new.txt", "fresh\n", "toolu_new")
    resp = _undo("toolu_new")
    assert resp.status_code == 200
    assert resp.json()["removed"] is True
    assert not (ws / "new.txt").exists()


def test_undo_is_refused_when_the_file_is_gone(ws):
    (ws / "a.txt").write_text("before\n")
    _write("a.txt", "after\n", "toolu_1")
    (ws / "a.txt").unlink()
    assert _undo("toolu_1").status_code == 409
    assert not (ws / "a.txt").exists()


def test_a_pending_or_unknown_write_has_no_undo(ws):
    (ws / "a.txt").write_text("keep\n")
    assert not rewind.undoable(SID, "toolu_pending")
    assert _undo("toolu_pending").status_code == 404
    assert (ws / "a.txt").read_text() == "keep\n"


def test_a_write_without_an_id_or_a_session_records_nothing(ws):
    (ws / "a.txt").write_text("before\n")
    _write("a.txt", "after\n", None)
    _write("a.txt", "again\n", "toolu_nosession", session_id=None)
    assert rewind.entries(SID) == []
    assert not rewind.undoable(None, "toolu_nosession")


def test_the_edit_record_says_whether_undo_is_offered(ws):
    (ws / "a.txt").write_text("before\n")
    _write("a.txt", "after\n", "toolu_rec")
    client = _client()
    url = f"/api/workspace/edits/toolu_rec?session_id={SID}"
    assert client.get(url).json()["undoable"] is True
    # Without the session the store is not known: no Undo is offered.
    assert client.get("/api/workspace/edits/toolu_rec").json()["undoable"] is False
    assert _undo("toolu_rec").status_code == 200
    assert client.get(url).json()["undoable"] is False


def test_undo_needs_a_tool_use_id_and_a_session(ws):
    client = _client()
    assert client.post("/api/workspace/undo", json={"session_id": SID}).status_code == 400
    assert client.post("/api/workspace/undo", json={"tool_use_id": "t"}).status_code == 400


def test_a_workspace_change_keeps_the_copies(ws, tmp_path, monkeypatch):
    from server.workspace import state

    (ws / "a.txt").write_text("before\n")
    _write("a.txt", "after\n", "toolu_1")
    monkeypatch.setattr(state, "_point_git_watcher_at", lambda _p: None)
    monkeypatch.setattr(state, "_point_workspace_watcher_at", lambda _p: None)
    other = tmp_path / "other"
    other.mkdir()
    state.connect_workspace(str(other), by_user=True)
    assert rewind.undoable(SID, "toolu_1")


def test_the_copies_outlive_the_process(ws, monkeypatch):
    import importlib

    (ws / "a.txt").write_text("before\n")
    _write("a.txt", "after\n", "toolu_1")
    # A fresh import holds nothing in memory: the store is on disk.
    fresh = importlib.reload(rewind)
    assert fresh.undoable(SID, "toolu_1")
    assert _undo("toolu_1").status_code == 200
    assert (ws / "a.txt").read_text() == "before\n"


def test_a_file_over_the_cap_gets_an_entry_without_copies(ws, monkeypatch):
    monkeypatch.setattr(rewind, "SIZE_CAP", 10)
    (ws / "big.txt").write_text("x" * 20)
    _write("big.txt", "small\n", "toolu_big")
    entry = rewind.find(SID, "toolu_big")
    assert entry["stored"] is False and entry["reason"] == rewind.OVER_CAP
    assert not rewind.undoable(SID, "toolu_big")
    resp = _undo("toolu_big")
    assert resp.status_code == 409
    assert "over 10 MB" in resp.json()["error"]
    assert (ws / "big.txt").read_text() == "small\n"


def test_undo_of_a_bypass_write_outside_the_workspace(ws, tmp_path, monkeypatch):
    # The user's decision of 2026-11-02: in Bypass the write executor changes
    # files outside the workspace, so Undo must put them back too. Outside
    # Bypass the same record is out of reach, as the write itself would be.
    note = tmp_path / "elsewhere" / "note.txt"
    note.parent.mkdir()
    note.write_text("before\n")
    monkeypatch.setattr("server.security.permissions.get_mode", lambda: "bypassPermissions")
    _write(str(note), "after\n", "toolu_out")
    _write(str(note), "again\n", "toolu_out2")

    monkeypatch.setattr("server.security.permissions.get_mode", lambda: "default")
    assert _undo("toolu_out2").status_code == 403
    assert note.read_text() == "again\n"

    monkeypatch.setattr("server.security.permissions.get_mode", lambda: "bypassPermissions")
    assert _undo("toolu_out2").status_code == 200
    assert note.read_text() == "after\n"


def test_undo_reaches_the_scratch_folder_with_no_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: None)
    scratch = workspace.own_scratch_dir(SID)
    _write("probe.txt", "x\n", "toolu_scratch")
    created = f"{scratch}/probe.txt"
    assert open(created).read() == "x\n"
    assert _undo("toolu_scratch").status_code == 200
    import os

    assert not os.path.exists(created)
