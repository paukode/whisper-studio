"""What a cut of the chat's versions takes, and how it stays safe
(server/infrastructure/session_versions.py and its routes): the writes it
undoes are those of the removed turns only, an operation that stops part way
is finished or dropped on the next read, and the work it stops leaves no
rows in the new version."""

import asyncio
import json
import os
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import workspace
from server.approval.executors import _do_write
from server.infrastructure import session_paths, session_versions
from server.infrastructure.sessions import load_session
from server.infrastructure.sessions import router as sessions_router
from server.workspace import edits, rewind
from tests.test_session_versions import (
    SID,
    _call,
    _ids,
    _op,
    _reply,
    _save,
    _ts,
    _two_turn_chat,
    _user,
    _write,
)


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


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ── crash safety: the journal ────────────────────────────────────────────────


def test_a_failed_session_write_keeps_the_target_version(client, ws, monkeypatch):
    rows = _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    _save(client, [*rows[:2], _user("u2b", "edited")], rev=1)
    from server.infrastructure import session_versions_routes

    def full_disk(session):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(session_versions_routes, "store_session", full_disk)
    with pytest.raises(OSError):
        _op(client, "switch", row_id="u2b", to_head="u2")
    # Nothing changed: the target version is still kept, its writes are
    # still undone, and no operation is left half done.
    fork = session_versions.read_sidecar(SID)["forks"]["a1"]
    assert "u2" in fork["tails"] and fork["selected"] == "u2b"
    assert not (ws / "two.txt").exists()
    assert _ids(load_session(SID).chat_history) == ["u1", "a1", "u2b"]
    journal = session_paths.versions_file(SID, session_paths.VERSIONS_JOURNAL)
    assert not os.path.exists(journal)


def test_a_store_that_fails_after_the_file_write_still_finishes(client, ws, monkeypatch):
    from server.infrastructure import session_store, session_versions_routes

    _two_turn_chat(client, ws)

    def index_fails(session):
        session_store.save(session)
        raise RuntimeError("the index write failed")

    monkeypatch.setattr(session_versions_routes, "store_session", index_fails)
    with pytest.raises(RuntimeError):
        _op(client, "edit", row_id="u2", new_head_id="u2b")
    # The file holds the new path, so the rest of the operation ran: the
    # old version is kept and its writes are undone.
    assert _ids(load_session(SID).chat_history) == ["u1", "a1"]
    assert "u2" in session_versions.read_sidecar(SID)["forks"]["a1"]["tails"]
    assert not (ws / "two.txt").exists()


def test_an_operation_that_stopped_after_the_session_write_is_finished_on_load(
    client, ws, monkeypatch
):
    _two_turn_chat(client, ws)
    real_finish = session_versions._finish

    def crash(session_id, journal):
        raise RuntimeError("the app quit here")

    monkeypatch.setattr(session_versions, "_finish", crash)
    with pytest.raises(RuntimeError):
        _op(client, "edit", row_id="u2", new_head_id="u2b")
    # The session holds the new path, but the versions file and the files
    # on disk are not done yet.
    assert _ids(load_session(SID).chat_history) == ["u1", "a1"]
    assert session_versions.read_sidecar(SID) == {"forks": {}}
    assert (ws / "two.txt").exists()

    monkeypatch.setattr(session_versions, "_finish", real_finish)
    data = client.get(f"/api/sessions/{SID}").json()
    assert data["forks"]["u2"]["count"] == 2
    tail = session_versions.read_sidecar(SID)["forks"]["a1"]["tails"]["u2"]
    assert _ids(tail["rows"]) == ["u2", "a2"] and len(tail["writes"]) == 2
    assert not (ws / "two.txt").exists()
    assert (ws / "one.txt").read_text() == "turn one\n"
    # A switch back redoes them.
    _save(client, [*data["chatHistory"], _user("u2b", "x")], rev=1)
    assert _op(client, "switch", row_id="u2b", to_head="u2").status_code == 200
    assert (ws / "two.txt").read_text() == "made in turn two\n"


def test_a_journal_of_an_operation_that_never_stored_is_dropped(client, ws):
    _two_turn_chat(client, ws)
    session_versions._write_journal(
        SID, {"rev": 5, "sidecar": {"forks": {"x": {"order": ["y"]}}}, "undo": [1]}
    )
    data = client.get(f"/api/sessions/{SID}").json()
    assert data["forks"] == {}
    assert (ws / "one.txt").read_text() == "turn two\n"
    assert session_versions._read_journal(SID) is None


def test_a_write_that_cannot_be_undone_stays_with_its_version(client, ws, monkeypatch):
    _two_turn_chat(client, ws)
    real_restore = rewind._restore

    def locked_file(session_id, entry):
        if entry["path"] == "two.txt":
            raise PermissionError(13, "Permission denied")
        real_restore(session_id, entry)

    monkeypatch.setattr(rewind, "_restore", locked_file)
    body = _op(client, "edit", row_id="u2", new_head_id="u2b").json()
    assert body["report"]["undone"] == ["one.txt"]
    assert [s["path"] for s in body["report"]["skipped"]] == ["two.txt"]
    tail = session_versions.read_sidecar(SID)["forks"]["a1"]["tails"]["u2"]
    two = rewind.find(SID, "toolu_2")
    # Not a write to redo: it was never undone.
    assert two["seq"] not in tail["writes"] and two["seq"] in tail["kept"]
    assert two["applied"] is True


# ── what a cut undoes ────────────────────────────────────────────────────────


def test_a_mid_turn_message_keeps_the_writes_of_the_reply_before_it(client, ws):
    (ws / "a.py").write_text("old\n")
    u1 = _user("u1", "start")
    # The user types a note now; the reply writes a.py a moment later, and
    # the note joins the chat only when the model reads it.
    note_typed = _ts()
    w1 = _write("a.py", "written before the note was read\n", "toolu_a")
    a1 = _reply("a1", "part one", [w1])
    note = {"id": "n1", "role": "user", "content": "also do b", "timestamp": note_typed}
    w2 = _write("b.txt", "for the note\n", "toolu_b")
    a2 = _reply("a2", "part two", [w2])
    _save(client, [u1, a1, note, a2])

    preview = _op(client, "preview", op="edit", row_id="n1").json()
    assert [u["path"] for u in preview["undo"]] == ["b.txt"]
    body = _op(client, "edit", row_id="n1", new_head_id="n2").json()
    assert body["report"]["undone"] == ["b.txt"]
    assert (ws / "a.py").read_text() == "written before the note was read\n"
    assert not (ws / "b.txt").exists()


def test_a_cut_keeps_the_writes_of_a_background_run_started_before_it(client, ws):
    from server.tasks.owner import run_owned

    u1 = _user("u1", "start an agent")
    a1 = _reply("a1", "started")
    started = time.time()
    time.sleep(0.003)
    u2 = _user("u2", "next")
    _save(client, [u1, a1, u2])

    async def agent_of_turn_one():
        # The agent began before u2 but writes after it.
        from server.tasks import owner

        owner._OWNER_SINCE.set(started)
        outcome = await _do_write(
            {
                "path": "agent.txt",
                "content": "by the agent\n",
                "session_id": SID,
                "__tool_use_id__": "toolu_agent",
            }
        )
        assert outcome.ok

    asyncio.run(run_owned("agent:t1", agent_of_turn_one()))
    w = _write("turn2.txt", "by turn two\n", "toolu_t2")
    _save(client, [u1, a1, u2, _reply("a2", "ok", [w])])
    entry = rewind.find(SID, "toolu_agent")
    assert entry["owner"] == "agent:t1" and entry["owner_at"] < datetime.now(UTC).timestamp()

    body = _op(client, "edit", row_id="u2", new_head_id="u2b").json()
    assert body["report"]["undone"] == ["turn2.txt"]
    assert (ws / "agent.txt").read_text() == "by the agent\n"


def test_a_background_run_started_by_the_removed_turn_is_undone(client, ws):
    from server.tasks.owner import run_owned

    u1 = _user("u1", "start an agent")
    _save(client, [u1])

    async def agent_of_this_turn():
        outcome = await _do_write(
            {"path": "agent.txt", "content": "x\n", "session_id": SID, "__tool_use_id__": "tg"}
        )
        assert outcome.ok

    asyncio.run(run_owned("agent:t2", agent_of_this_turn()))
    _save(client, [u1, _reply("a1", "started")])
    body = _op(client, "edit", row_id="u1", new_head_id="u1b").json()
    assert body["report"]["undone"] == ["agent.txt"]


def test_writes_left_by_a_stored_version_do_not_reach_another_one(client, ws, monkeypatch):
    monkeypatch.setattr(rewind, "SIZE_CAP", 50)
    u1 = _user("u1", "version A")
    _save(client, [u1, _reply("a1", "A")])
    _op(client, "edit", row_id="u1", new_head_id="u1b")
    u1b = _user("u1b", "version B")
    big = _write("data.bin", "x" * 100, "toolu_big")
    _save(client, [u1b, _reply("a1b", "B", [big])], rev=1)
    body = _op(client, "switch", row_id="u1b", to_head="u1").json()
    assert [s["path"] for s in body["report"]["skipped"]] == ["data.bin"]
    # Version A never wrote data.bin: its own cut does not list it.
    preview = _op(client, "preview", op="edit", row_id="u1").json()
    assert preview["blocked"] == [] and preview["undo"] == []
    # Deleting version B for good drops its entry, kept or not.
    _op(client, "switch", row_id="u1", to_head="u1b")
    _op(client, "delete", row_id="u1b")
    assert rewind.find(SID, "toolu_big") is None


def test_delete_switches_when_the_head_is_missing_from_the_order(client, ws):
    u1 = _user("u1", "A")
    _save(client, [u1, _reply("a1", "A")])
    _op(client, "edit", row_id="u1", new_head_id="u1b")
    # The new head's row never reached the server; the client sent another.
    _save(client, [_user("c1", "C")], rev=1)
    body = _op(client, "delete", row_id="c1").json()
    assert _ids(body["chat_history"]) == ["u1", "a1"]
    assert session_versions.read_sidecar(SID) == {"forks": {}}


# ── what cannot be undone ────────────────────────────────────────────────────


def test_workflows_and_browser_steps_are_listed(client, ws):
    import server.main  # noqa: F401 - registers the executors the write list reads

    calls = [
        _call("t2", "Workflow.run", {"name": "deploy"}),
        _call("t3", "Workflow.save", {"name": "w"}),
        _call("t4", "Browser", {"actions": [{"action": "click", "selector": "#go"}]}),
        _call("t5", "Browser", {"actions": [{"action": "snapshot"}]}),
    ]
    blocked = session_versions.tool_blocks([_reply("a", "", calls)], "undo", set())
    assert [b["label"] for b in blocked] == ["Workflow.run: deploy", "Workflow.save: w", "Browser"]


def test_an_agent_call_says_its_file_changes_are_undone():
    rows = [_reply("a", "", [_call("t1", "Agent", {"description": "fix"})])]
    (item,) = session_versions.tool_blocks(rows, "undo", set())
    assert item["reason"].startswith("its file changes are undone")


def test_a_stopped_write_with_no_entry_is_listed():
    rows = [_reply("a", "", [_call("t1", "Edit", {"path": "x.py"}, status="stopped")])]
    (item,) = session_versions.tool_blocks(rows, "undo", set())
    assert item["path"] == "x.py" and "stopped" in item["reason"]
    assert session_versions.tool_blocks(rows, "undo", {"t1"}) == []


# ── the write's own entry ────────────────────────────────────────────────────


def test_a_write_stopped_during_the_formatter_keeps_its_entry(ws, monkeypatch):
    from server.code_tools import after_write

    started, release = threading.Event(), threading.Event()

    def slow_format(ws_root, full):
        started.set()
        release.wait(5)
        with open(full, "a", encoding="utf-8") as f:
            f.write("# formatted\n")
        return "formatted"

    monkeypatch.setattr(after_write, "handles", lambda path: True)
    monkeypatch.setattr(after_write, "after_write", slow_format)

    async def stop_mid_format():
        task = asyncio.create_task(
            _do_write(
                {"path": "m.py", "content": "x = 1\n", "session_id": SID, "__tool_use_id__": "tm"}
            )
        )
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        # The shielded step still finishes in its thread.
        for _ in range(200):
            entry = rewind.find(SID, "tm")
            if entry and entry["after_sha"] == rewind.sha((ws / "m.py").read_bytes()):
                return entry
            await asyncio.sleep(0.01)
        return rewind.find(SID, "tm")

    entry = asyncio.run(stop_mid_format())
    assert entry is not None and entry["created"] is True
    assert entry["after_sha"] == rewind.sha((ws / "m.py").read_bytes())


def test_the_entry_is_recorded_off_the_event_loop(ws, monkeypatch):
    seen = []
    real = rewind.record_write

    def record(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            seen.append("loop")
        except RuntimeError:
            seen.append("thread")
        return real(*args, **kwargs)

    monkeypatch.setattr(rewind, "record_write", record)
    _write("t.txt", "x\n", "toolu_t")
    assert seen == ["thread"]


# ── work the cut stops ───────────────────────────────────────────────────────


def test_reports_of_stopped_tasks_are_not_added_to_the_chat(monkeypatch):
    from server.tasks import events

    appended = []
    monkeypatch.setattr(
        events, "emit_session_event", lambda sid, **kw: appended.append(kw["payload"])
    )
    events.mark_cut("s-cut", ["task-1"])
    events.emit_agent_report("s-cut", {"team_id": "task-1", "agents": []})
    events.emit_agent_report("s-cut", {"team_id": "team-9", "agents": [{"agent_id": "task-1"}]})
    assert appended == []
    from server.tasks import wake as task_wake

    finished = {
        "task_id": "task-1",
        "kind": "shell",
        "session_id": "s-cut",
        "meta": {task_wake.WAKE_META_KEY: True},
    }
    assert task_wake.report_finished(finished, stopped_on_request=False) == "skipped:cut"


def test_stop_work_marks_the_stopped_tasks_and_ends_a_wake_turn(client, ws, monkeypatch):
    from server.agents import wake
    from server.tasks import events

    _two_turn_chat(client, ws)
    monkeypatch.setattr("server.tasks.handoff.stop_turn_work", lambda sid, since: None)
    new = {"task_id": "agent-new", "kind": "agent", "created_at": _ts(), "meta": {}}
    monkeypatch.setattr("server.tasks.registry.list_tasks", lambda **kw: [new])

    async def fake_stop(task):
        return True

    monkeypatch.setattr("server.tasks.stop.stop_row", fake_stop)
    yielded = []
    monkeypatch.setattr(wake, "yield_to_chat_turn", lambda sid, fresh: yielded.append(fresh))
    assert _op(client, "delete", row_id="u2").status_code == 200
    assert events.is_cut(SID, ["agent-new"])
    assert yielded == [True]


# ── other windows and saves ──────────────────────────────────────────────────


def test_a_stale_save_says_so(client, ws):
    rows = _two_turn_chat(client, ws)
    _op(client, "edit", row_id="u2", new_head_id="u2b")
    body = {"title": "t", "chatHistory": rows, "historyRev": 0, "updatedAt": _ts()}
    assert client.put(f"/api/sessions/{SID}", json=body).json() == {
        "ok": True,
        "stale": True,
        "revs": {},
    }
    body["historyRev"] = 1
    body["chatHistory"] = rows[:2]
    assert client.put(f"/api/sessions/{SID}", json=body).json()["stale"] is False


def test_an_operation_tells_the_other_windows(client, ws, monkeypatch):
    from server.agents.event_bus import event_bus
    from server.infrastructure.sessions_routes import _session_event_frame

    _two_turn_chat(client, ws)
    published = []
    monkeypatch.setattr(event_bus, "publish", lambda sid, ev: published.append((sid, ev)))
    _op(client, "delete_reply", row_id="u2")
    (sid, ev), *_ = [p for p in published if p[1].get("type") == "versions_changed"]
    assert sid == SID
    assert _session_event_frame(ev) == {"versions_changed": {"history_rev": 1}}


def test_clear_drops_every_version(client, ws):
    (ws / "one.txt").write_text("orig\n")
    u1 = _user("u1", "A")
    _save(client, [u1, _reply("a1", "A", [_write("one.txt", "by A\n", "toolu_a")])])
    _op(client, "edit", row_id="u1", new_head_id="u1b")
    u1b = _user("u1b", "B")
    _save(client, [u1b, _reply("a1b", "B", [_write("one.txt", "by B\n", "toolu_b")])], rev=1)
    assert "__root__" in session_versions.read_sidecar(SID)["forks"]
    body = _op(client, "clear").json()
    assert body["chat_history"] == [] and body["forks"] == {} and body["history_rev"] == 2
    assert session_versions.read_sidecar(SID) == {"forks": {}}
    # Version A went for good: its record and its rewind entry.
    assert edits.read_edit("toolu_a") is None and rewind.find(SID, "toolu_a") is None
    # The files stay as the chat left them.
    assert (ws / "one.txt").read_text() == "by B\n"
    # A new first message and its regenerate have only their own versions.
    _save(client, [_user("c1", "C")], rev=2)
    body = _op(client, "edit", row_id="c1", new_head_id="c2").json()
    assert body["forks"]["c1"]["siblings"] == ["c1", "c2"]


# ── records shared with a branch ─────────────────────────────────────────────


def test_a_branch_keeps_the_records_its_source_removes(client, ws):
    rows = _two_turn_chat(client, ws)
    resp = client.post(f"/api/sessions/{SID}/branch")
    assert resp.status_code == 200, resp.text
    branch_id = resp.json()["new_session_id"]
    assert _ids(load_session(branch_id).chat_history) == _ids(rows)
    _op(client, "delete", row_id="u2")
    assert edits.read_edit("toolu_2") is not None


def test_an_unreadable_versions_file_still_forgets_the_active_records(client, ws):
    _two_turn_chat(client, ws)
    path = os.path.join(session_paths.session_dir(SID), session_paths.VERSIONS_FILE)
    with open(path, "w", encoding="utf-8") as f:
        f.write("not json")
    assert client.delete(f"/api/sessions/{SID}").status_code == 200
    assert edits.read_edit("toolu_2") is None


def test_owner_since_names_when_the_run_began():
    from server.tasks import owner

    async def inside():
        return owner.current(), owner.since()

    before = time.time()
    name, since = asyncio.run(owner.run_owned("workflow:w1", inside()))
    assert name == "workflow:w1" and before <= since <= time.time()
    assert owner.since() is None


def test_cut_entries_by_owner(ws):
    cut = datetime.now(UTC)
    base = {"applied": True, "tool_use_id": "x", "at": _iso(cut + timedelta(seconds=1))}
    turn = {**base, "owner": ""}
    old_run = {**base, "owner": "agent:a", "owner_at": (cut - timedelta(seconds=5)).timestamp()}
    new_run = {**base, "owner": "agent:b", "owner_at": (cut + timedelta(seconds=1)).timestamp()}
    cron = {**base, "owner": "cron:j", "owner_at": (cut + timedelta(seconds=1)).timestamp()}
    owned = rewind._owned_by_cut
    assert owned(turn, cut, set()) and not owned(turn, cut, {"x"})
    assert not owned(old_run, cut, set()) and owned(new_run, cut, set())
    assert not owned(cron, cut, set())
    assert json.dumps(turn)
