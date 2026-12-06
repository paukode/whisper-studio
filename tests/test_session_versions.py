"""The versions of a chat (server/infrastructure/session_versions.py and its
routes): edit, switch, delete and delete_reply keep the removed turns as a
version or drop them for good, and undo or redo their file writes through
the rewind store (server/workspace/rewind.py)."""

import asyncio
import json
import os
import time
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import workspace
from server.approval.executors import _do_write
from server.infrastructure import session_paths, session_versions
from server.infrastructure.sessions import load_session
from server.infrastructure.sessions import router as sessions_router
from server.workspace import edits, rewind

SID = "sess-versions"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: str(root))
    return root


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(sessions_router)
    return TestClient(app)


def _ts() -> str:
    # Each row and each write gets its own millisecond.
    time.sleep(0.003)
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _user(row_id: str, text: str) -> dict:
    return {"id": row_id, "role": "user", "content": text, "timestamp": _ts()}


def _reply(row_id: str, text: str, tools: list | None = None) -> dict:
    row = {"id": row_id, "role": "assistant", "content": text, "timestamp": _ts()}
    if tools:
        row["toolUse"] = tools
    return row


def _call(tool_id: str, name: str, tool_input: dict, status: str = "complete") -> dict:
    return {"toolId": tool_id, "toolName": name, "input": tool_input, "status": status}


def _write(path: str, content: str, tool_use_id: str) -> dict:
    payload = {
        "path": path,
        "content": content,
        "session_id": SID,
        "__tool_use_id__": tool_use_id,
    }
    outcome = asyncio.run(_do_write(payload))
    assert outcome.ok, outcome.error
    time.sleep(0.003)
    return _call(tool_use_id, "Write.create", {"path": path, "content": content})


def _save(client, rows: list, rev: int = 0):
    resp = client.put(
        f"/api/sessions/{SID}",
        json={
            "title": "t",
            "createdAt": "2026-12-01T00:00:00Z",
            "updatedAt": _ts(),
            "segments": [],
            "chatHistory": rows,
            "speakerNames": {},
            "historyRev": rev,
        },
    )
    assert resp.status_code == 200, resp.text


def _op(client, action: str, **body):
    return client.post(f"/api/sessions/{SID}/versions/{action}", json=body)


def _ids(rows: list) -> list:
    return [r["id"] for r in rows]


def _two_turn_chat(client, ws) -> list:
    """u1 -> a1 (writes one.txt), u2 -> a2 (writes two.txt, edits one.txt)."""
    (ws / "one.txt").write_text("orig\n")
    u1 = _user("u1", "first")
    w1 = _write("one.txt", "turn one\n", "toolu_1")
    a1 = _reply("a1", "done", [w1])
    u2 = _user("u2", "second")
    w2 = _write("two.txt", "made in turn two\n", "toolu_2")
    w3 = _write("one.txt", "turn two\n", "toolu_3")
    a2 = _reply("a2", "done again", [w2, w3])
    rows = [u1, a1, u2, a2]
    _save(client, rows)
    return rows


def test_edit_keeps_the_turns_as_a_version_and_undoes_their_writes(client, ws):
    _two_turn_chat(client, ws)
    resp = _op(client, "edit", row_id="u2", new_head_id="u2b")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _ids(body["chat_history"]) == ["u1", "a1"]
    assert body["history_rev"] == 1
    assert sorted(body["report"]["undone"]) == ["one.txt", "two.txt"]
    # The turn's writes are undone; the earlier turn's write stays.
    assert (ws / "one.txt").read_text() == "turn one\n"
    assert not (ws / "two.txt").exists()
    # The old version is kept with the writes a switch back redoes.
    fork = session_versions.read_sidecar(SID)["forks"]["a1"]
    assert fork["order"] == ["u2", "u2b"] and fork["selected"] == "u2b"
    assert _ids(fork["tails"]["u2"]["rows"]) == ["u2", "a2"]
    assert len(fork["tails"]["u2"]["writes"]) == 2
    assert body["forks"]["u2b"] == {"pos": 2, "count": 2, "siblings": ["u2", "u2b"]}
    stored = load_session(SID)
    assert _ids(stored.chat_history) == ["u1", "a1"] and stored.history_rev == 1


def test_switch_back_redoes_the_writes_and_puts_the_other_version_away(client, ws):
    rows = _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    new_rows = [*rows[:2], _user("u2b", "second, edited")]
    w4 = _write("three.txt", "made in the new version\n", "toolu_4")
    new_rows.append(_reply("a2b", "other answer", [w4]))
    _save(client, new_rows, rev=1)

    resp = _op(client, "switch", row_id="u2b", to_head="u2")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _ids(body["chat_history"]) == ["u1", "a1", "u2", "a2"]
    assert body["report"]["undone"] == ["three.txt"]
    assert sorted(body["report"]["redone"]) == ["one.txt", "two.txt"]
    assert (ws / "one.txt").read_text() == "turn two\n"
    assert (ws / "two.txt").read_text() == "made in turn two\n"
    assert not (ws / "three.txt").exists()
    assert body["forks"]["u2"]["pos"] == 1
    fork = session_versions.read_sidecar(SID)["forks"]["a1"]
    assert fork["selected"] == "u2" and list(fork["tails"]) == ["u2b"]

    # And forward again.
    resp = _op(client, "switch", row_id="u2", to_head="u2b")
    assert resp.status_code == 200, resp.text
    assert (ws / "three.txt").read_text() == "made in the new version\n"
    assert (ws / "one.txt").read_text() == "turn one\n"


def test_a_redo_skips_a_file_changed_since_and_runs_the_rest(client, ws):
    _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    _save(client, [*load_session(SID).chat_history, _user("u2b", "x")], rev=1)
    (ws / "one.txt").write_text("the user changed it\n")
    body = _op(client, "switch", row_id="u2b", to_head="u2").json()
    assert body["report"]["redone"] == ["two.txt"]
    assert [s["path"] for s in body["report"]["skipped"]] == ["one.txt"]
    assert (ws / "one.txt").read_text() == "the user changed it\n"


def test_delete_with_other_versions_makes_the_nearest_one_active(client, ws):
    rows = _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    u2b = _user("u2b", "edited")
    w4 = _write("three.txt", "v2\n", "toolu_4")
    assert edits.read_edit("toolu_4") is not None
    _save(client, [*rows[:2], u2b, _reply("a2b", "x", [w4])], rev=1)
    seq = rewind.find(SID, "toolu_4")["seq"]

    resp = _op(client, "delete", row_id="u2b")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert _ids(body["chat_history"]) == ["u1", "a1", "u2", "a2"]
    assert not (ws / "three.txt").exists()
    assert (ws / "two.txt").read_text() == "made in turn two\n"
    # The deleted version is gone for good: its edit record and its rewind
    # entry, and no switcher is left with one version.
    assert edits.read_edit("toolu_4") is None
    assert rewind.by_seq(SID, [seq]) == []
    assert body["forks"] == {}
    assert session_versions.read_sidecar(SID) == {"forks": {}}


def test_delete_with_no_other_version_ends_the_chat_before_it(client, ws):
    _two_turn_chat(client, ws)
    body = _op(client, "delete", row_id="u2").json()
    assert _ids(body["chat_history"]) == ["u1", "a1"]
    assert body["forks"] == {}
    assert not (ws / "two.txt").exists()
    assert (ws / "one.txt").read_text() == "turn one\n"
    assert [e["tool_use_id"] for e in rewind.entries(SID)] == ["toolu_1"]


def test_delete_reply_removes_the_rows_after_the_last_user_message(client, ws):
    _two_turn_chat(client, ws)
    body = _op(client, "delete_reply", row_id="u2").json()
    assert _ids(body["chat_history"]) == ["u1", "a1", "u2"]
    assert not (ws / "two.txt").exists()
    assert (ws / "one.txt").read_text() == "turn one\n"
    assert _op(client, "delete_reply", row_id="u2").status_code == 409


def test_only_the_last_user_message_can_be_changed(client, ws):
    _two_turn_chat(client, ws)
    for op, extra in (("edit", {"new_head_id": "n"}), ("delete", {}), ("delete_reply", {})):
        resp = _op(client, op, row_id="u1", **extra)
        assert resp.status_code == 409, (op, resp.text)
    assert _ids(load_session(SID).chat_history) == ["u1", "a1", "u2", "a2"]
    assert (ws / "two.txt").exists()


def test_a_nested_fork_stays_with_its_version(client, ws):
    # Versions of u1 (A and B); inside A, versions of u2 (u2, u2b).
    _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    _save(client, [*load_session(SID).chat_history, _user("u2b", "x")], rev=1)
    _op(client, "edit", row_id="u2b", new_head_id="u2c")
    # Now u1 is the last user row: edit it.
    body = _op(client, "edit", row_id="u1", new_head_id="u1b").json()
    assert body["chat_history"] == []
    # The inner fork's parent (a1) is not in the active path: not listed.
    assert set(body["forks"]) == {"u1", "u1b"}
    assert "a1" in session_versions.read_sidecar(SID)["forks"]
    _save(client, [_user("u1b", "other start")], rev=3)
    body = _op(client, "switch", row_id="u1b", to_head="u1").json()
    assert _ids(body["chat_history"]) == ["u1", "a1"]
    assert body["forks"]["u2"]["count"] == 3


def test_the_preview_lists_what_cannot_be_undone_and_changes_nothing(client, ws):
    (ws / "one.txt").write_text("orig\n")
    u1 = _user("u1", "do things")
    w1 = _write("one.txt", "new\n", "toolu_1")
    calls = [
        w1,
        _call("toolu_ls", "Bash", {"command": "ls -la && git status"}),
        _call("toolu_rm", "Bash", {"command": "rm -rf build"}),
        _call("toolu_del", "DeleteFile", {"path": "old.txt"}),
        _call("toolu_read", "Read", {"path": "one.txt"}),
        _call("toolu_never", "Bash", {"command": "rm x"}, status="pending"),
    ]
    _save(client, [u1, _reply("a1", "ok", calls)])
    resp = _op(client, "preview", op="edit", row_id="u1")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [u["path"] for u in body["undo"]] == ["one.txt"]
    labels = [b["label"] for b in body["blocked"]]
    assert labels == ["Bash: rm -rf build", "DeleteFile: old.txt"]
    assert (ws / "one.txt").read_text() == "new\n"
    assert load_session(SID).history_rev == 0


def test_the_preview_follows_two_writes_to_one_file(client, ws):
    # The second undo checks the file as the first undo leaves it.
    rows = _two_turn_chat(client, ws)
    assert rows
    body = _op(client, "preview", op="delete", row_id="u2").json()
    assert body["blocked"] == []
    assert sorted(u["path"] for u in body["undo"]) == ["one.txt", "two.txt"]


def test_the_preview_blocks_a_file_changed_since(client, ws):
    _two_turn_chat(client, ws)
    (ws / "two.txt").write_text("the user changed it\n")
    body = _op(client, "preview", op="delete", row_id="u2").json()
    assert body["blocked"] == [
        {"label": "Change to two.txt", "path": "two.txt", "reason": "the file changed since"}
    ]
    assert [u["path"] for u in body["undo"]] == ["one.txt"]


def test_the_preview_blocks_a_file_over_the_cap(client, ws, monkeypatch):
    monkeypatch.setattr(rewind, "SIZE_CAP", 5)
    (ws / "big.txt").write_text("x" * 10)
    u1 = _user("u1", "big")
    w = _write("big.txt", "y" * 10, "toolu_big")
    _save(client, [u1, _reply("a1", "", [w])])
    blocked = _op(client, "preview", op="edit", row_id="u1").json()["blocked"]
    assert blocked == [{"label": "Change to big.txt", "path": "big.txt", "reason": rewind.OVER_CAP}]


def test_a_switch_preview_lists_the_target_version_tools(client, ws):
    u1 = _user("u1", "a")
    _save(client, [u1, _reply("a1", "", [_call("t1", "Bash", {"command": "touch x"})])])
    _op(client, "edit", row_id="u1", new_head_id="u1b")
    _save(client, [_user("u1b", "b")], rev=1)
    blocked = _op(client, "preview", op="switch", row_id="u1b", to_head="u1").json()["blocked"]
    assert blocked == [{"label": "Bash: touch x", "reason": "a command is not run again"}]


def test_a_stale_save_cannot_bring_back_a_cut_tail(client, ws):
    rows = _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    # A save the client sent before the edit arrives late, with rev 0.
    _save(client, rows, rev=0)
    stored = load_session(SID)
    assert _ids(stored.chat_history) == ["u1", "a1"]
    # Its other fields still count.
    resp = client.put(
        f"/api/sessions/{SID}",
        json={"title": "renamed", "chatHistory": rows, "historyRev": 0, "updatedAt": _ts()},
    )
    assert resp.status_code == 200
    stored = load_session(SID)
    assert stored.title == "renamed" and _ids(stored.chat_history) == ["u1", "a1"]
    # The current rev saves the chat.
    _save(client, [*rows[:2], _user("u2b", "edited")], rev=1)
    assert _ids(load_session(SID).chat_history) == ["u1", "a1", "u2b"]


def test_the_session_load_carries_forks_and_rev(client, ws):
    _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    data = client.get(f"/api/sessions/{SID}").json()
    assert data["historyRev"] == 1
    assert data["forks"]["u2"]["siblings"] == ["u2", "u2b"]


def test_every_stored_row_gets_an_id(client):
    _save(client, [{"role": "user", "content": "hi", "timestamp": _ts()}])
    row = load_session(SID).chat_history[0]
    assert isinstance(row["id"], str) and row["id"]
    # The client's next save carries it back: it is not changed.
    _save(client, [row])
    assert load_session(SID).chat_history[0]["id"] == row["id"]


def test_deleting_the_session_removes_its_versions_and_their_records(client, ws):
    _two_turn_chat(client, ws)
    assert edits.read_edit("toolu_2") is not None
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    folder = os.path.dirname(session_paths.versions_file(SID))
    assert os.path.isfile(os.path.join(folder, "versions.json"))
    assert os.path.isdir(os.path.join(folder, "rewind"))
    assert client.delete(f"/api/sessions/{SID}").status_code == 200
    assert not os.path.exists(folder)
    # toolu_2 is only in the stored version, not in the active path.
    assert edits.read_edit("toolu_2") is None


def test_an_operation_stops_the_work_started_since_the_cut(client, ws, monkeypatch):
    _two_turn_chat(client, ws)
    cut = datetime.fromisoformat(
        load_session(SID).chat_history[2]["timestamp"].replace("Z", "+00:00")
    )
    calls = {}
    monkeypatch.setattr(
        "server.tasks.handoff.stop_turn_work",
        lambda sid, since: calls.setdefault("turn", (sid, since)),
    )
    old = {"task_id": "old", "kind": "agent", "created_at": "2026-01-01T00:00:00Z", "meta": {}}
    new = {"task_id": "new", "kind": "workflow", "created_at": _ts(), "meta": {}}
    monkeypatch.setattr("server.tasks.registry.list_tasks", lambda **kw: [old, new])
    stopped = []

    async def fake_stop(task):
        stopped.append(task["task_id"])
        return True

    monkeypatch.setattr("server.tasks.stop.stop_row", fake_stop)
    reset = []
    monkeypatch.setattr(
        "server.chat.session_reset.reset_turn_state", lambda sid: reset.append(sid) or {}
    )
    assert _op(client, "edit", row_id="u2", new_head_id="u2b").status_code == 200
    assert calls["turn"] == (SID, cut.timestamp())
    assert stopped == ["new"]
    assert reset == [SID]


def test_a_live_stream_refuses_the_operation(client, ws, monkeypatch):
    from server.chat import stream_slot
    from server.infrastructure import session_versions_routes

    _two_turn_chat(client, ws)
    monkeypatch.setattr(session_versions_routes, "SLOT_WAIT_S", 0.2)
    # A turn of another window holds the slot and does not end.
    token = time.monotonic()
    stream_slot.claim(SID, token, fresh=True)
    try:
        resp = _op(client, "edit", row_id="u2", new_head_id="u2b")
        assert resp.status_code == 409
        # The running turn keeps its slot: no second turn can start beside it.
        assert stream_slot.active_streams.get(SID) == token
    finally:
        stream_slot.release(SID, token, stopped=True)
    assert _ids(load_session(SID).chat_history) == ["u1", "a1", "u2", "a2"]
    assert (ws / "two.txt").exists()


def test_the_operation_waits_for_a_turn_that_ends(client, ws, monkeypatch):
    from server.chat import stream_slot

    _two_turn_chat(client, ws)
    token = time.monotonic()
    stream_slot.claim(SID, token, fresh=True)
    real_is_live = stream_slot.is_live
    checks = []

    def is_live(session_id, now=None):
        live = real_is_live(session_id, now)
        checks.append(live)
        # The stopped turn's stream unwinds and releases its slot.
        stream_slot.release(SID, token, stopped=True)
        return live

    monkeypatch.setattr(stream_slot, "is_live", is_live)
    resp = _op(client, "edit", row_id="u2", new_head_id="u2b")
    assert resp.status_code == 200, resp.text
    assert checks[0] is True
    assert not (ws / "two.txt").exists()


def test_edit_needs_a_new_head_id(client, ws):
    _two_turn_chat(client, ws)
    assert _op(client, "edit", row_id="u2").status_code == 400
    assert _op(client, "edit", row_id="u2", new_head_id="u2").status_code == 400
    assert (ws / "two.txt").exists()


def test_a_live_event_row_carries_its_id_to_the_client(monkeypatch):
    from server.agents.event_bus import event_bus
    from server.infrastructure.sessions_routes import _session_event_frame
    from server.tasks import events

    appended, published = [], []
    monkeypatch.setattr(events, "_server_loop", None)

    async def fake_append(session_id, row):
        appended.append(row)
        return True

    monkeypatch.setattr("server.infrastructure.sessions.append_message", fake_append)
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: published.append(ev))

    async def emit():
        events.emit_session_event(
            SID, role="task_report", payload_key="taskReport", payload={"x": 1}
        )
        await asyncio.sleep(0.01)

    asyncio.run(emit())
    assert appended[0]["id"] == published[0]["row_id"]
    assert _session_event_frame(published[0]) == {"task_report": published[0]["taskReport"]}


def _undo_since(since) -> tuple[list, list]:
    """Undo every write of the session made since ``since``, newest first."""
    seqs = [e["seq"] for e in rewind.cut_entries(SID, since, set(), set())]
    return rewind.undo(SID, seqs)


def test_the_rewind_store_undoes_newest_first_and_redoes_oldest_first(ws):
    (ws / "f.txt").write_text("v0\n")
    since = datetime.now(UTC)
    time.sleep(0.003)
    _write("f.txt", "v1\n", "t1")
    _write("f.txt", "v2\n", "t2")
    _write("g.txt", "created\n", "t3")
    undone, skipped = _undo_since(since)
    assert skipped == []
    assert [e["tool_use_id"] for e in undone] == ["t3", "t2", "t1"]
    assert (ws / "f.txt").read_text() == "v0\n" and not (ws / "g.txt").exists()
    redone, skipped = rewind.redo(SID, sorted(e["seq"] for e in undone))
    assert [e["tool_use_id"] for e in redone] == ["t1", "t2", "t3"]
    assert (ws / "f.txt").read_text() == "v2\n"
    assert (ws / "g.txt").read_text() == "created\n"
    # A created file whose path is taken again is not overwritten.
    undone, _ = _undo_since(since)
    (ws / "g.txt").write_text("the user's own\n")
    redone, skipped = rewind.redo(SID, sorted(e["seq"] for e in undone))
    assert [s["path"] for s in skipped] == ["g.txt"]
    assert (ws / "g.txt").read_text() == "the user's own\n"


def test_an_undo_skips_a_mismatch_and_continues(ws):
    (ws / "a.txt").write_text("a0\n")
    (ws / "b.txt").write_text("b0\n")
    since = datetime.now(UTC)
    time.sleep(0.003)
    _write("a.txt", "a1\n", "ta")
    _write("b.txt", "b1\n", "tb")
    (ws / "b.txt").write_text("b edited by the user\n")
    undone, skipped = _undo_since(since)
    assert [e["path"] for e in undone] == ["a.txt"]
    assert [{k: v for k, v in s.items() if k != "seq"} for s in skipped] == [
        {"label": "Change to b.txt", "path": "b.txt", "reason": "the file changed since"}
    ]
    assert (ws / "a.txt").read_text() == "a0\n"
    assert (ws / "b.txt").read_text() == "b edited by the user\n"
    entry = json.loads(open(os.path.join(session_paths.existing(SID, "rewind"), "1.json")).read())
    assert entry["applied"] is False and entry["created"] is False
