"""Migration 032 rewrites stored jobs and agent records in the job vocabulary.

A real sessions.db, a real agent journal and a real session file in tmp
storage, written the way the app wrote them before: task rows 'stopped' and
'interrupted', a journal with a 'turn_limit' reason, and a saved agent report
with an 'error' reason. The database is at version 31, as an app updated to
this release has it, and the migration runs through the app's own runner.
"""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from server.infrastructure import session_paths, session_store
from server.migrations import runner


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    db = tmp_path / "sessions.db"
    monkeypatch.setattr(runner, "DB_PATH", str(db))
    return db


def _snapshot(path) -> tuple:
    """The bytes, the write time and the inode of one file."""
    stat = os.stat(path)
    with open(path, "rb") as f:
        return f.read(), stat.st_mtime_ns, stat.st_ino


def _old_rows(db) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE agent_tasks (task_id TEXT PRIMARY KEY, kind TEXT NOT NULL, "
        "session_id TEXT, title TEXT NOT NULL, command TEXT, status TEXT NOT NULL, "
        "exit_code INTEGER, pid INTEGER, output_path TEXT, result_text TEXT, meta TEXT, "
        "owner_pid INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "finished_at TEXT)"
    )
    for task_id, status in (("t-stop", "stopped"), ("t-int", "interrupted"), ("t-ok", "completed")):
        conn.execute(
            "INSERT INTO agent_tasks VALUES (?, 'shell', 's1', 'npm test', NULL, ?, 0, NULL, "
            "NULL, '', NULL, 1, '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z', NULL)",
            (task_id, status),
        )
    conn.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT NOT NULL, "
        "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    conn.executemany(
        "INSERT INTO schema_version (version, description) VALUES (?, 'applied')",
        [(v,) for v in range(1, 32)],
    )
    conn.commit()
    conn.close()


def test_the_migration_rewrites_rows_journals_and_saved_reports(storage):
    _old_rows(storage)
    journal = os.path.join(session_paths.subagents_dir("sess-old"), "ag-1")
    os.makedirs(journal)
    with open(f"{journal}/meta.json", "w") as f:
        json.dump({"agent_id": "ag-1", "status": "stopped", "stop_reason": "turn_limit"}, f)
    with open(f"{journal}/events.jsonl", "w") as f:
        f.write(json.dumps({"seq": 1, "phase": "started", "task": "Read the Northwind README"}))
        f.write("\n" + json.dumps({"seq": 2, "phase": "turn_limit", "turns_used": 120}))
        f.write("\n" + json.dumps({"seq": 3, "phase": "stopped", "stop_reason": "cancelled"}))
        f.write("\n")
    session_file = session_paths.session_file("sess-old")
    report_row = {
        "role": "user",
        "agentReport": {
            "agents": [{"agent_id": "ag-1", "status": "failed", "stop_reason": "error"}]
        },
    }
    model_row = {"role": "assistant", "content": "ok", "stop_reason": "error"}
    with open(session_file, "w") as f:
        f.write(json.dumps(report_row) + "\n" + json.dumps(model_row) + "\n")

    # The database is at version 31: the run applies each migration above it,
    # this one among them (a later migration must not break this count).
    pending = [m["version"] for m in runner._discover_migrations() if m["version"] > 31]
    assert 32 in pending
    assert runner.run_migrations() == len(pending)

    conn = sqlite3.connect(storage)
    rows = dict(conn.execute("SELECT task_id, status FROM agent_tasks").fetchall())
    assert rows == {"t-stop": "killed", "t-int": "killed", "t-ok": "completed"}
    with open(f"{journal}/meta.json") as f:
        assert json.load(f) == {
            "agent_id": "ag-1",
            "status": "killed",
            "stop_reason": "round_limit",
        }
    with open(f"{journal}/events.jsonl") as f:
        events = [json.loads(line) for line in f]
    assert events[0] == {"seq": 1, "phase": "started", "task": "Read the Northwind README"}
    assert events[1] == {
        "seq": 2,
        "phase": "killed",
        "turns_used": 120,
        "stop_reason": "round_limit",
    }
    assert events[2] == {"seq": 3, "phase": "killed", "stop_reason": "cancelled"}
    with open(session_file) as f:
        saved = [json.loads(line) for line in f]
    assert saved[0]["agentReport"]["agents"][0]["stop_reason"] == "failed"
    # A row that is not an agent record keeps what it says.
    assert saved[1] == model_row


# The characters that end a line for str.splitlines and that the store writes
# as they are inside a JSON string. Only a line feed ends a record.
_SEPARATORS = "  \x85"


def _old_report(agent_id: str) -> dict:
    """A chat row with an agent report from before the one job vocabulary."""
    return {
        "id": f"row-{agent_id}",
        "role": "user",
        "content": "",
        "agentReport": {
            "agents": [{"agent_id": agent_id, "status": "failed", "stop_reason": "error"}]
        },
    }


def test_a_line_separator_in_a_stored_string_does_not_end_its_record(storage):
    """A pasted U+2028 is legal in a JSON string, and the store writes it as
    it is. The session file is a production one: the store wrote it, with
    its envelopes."""
    _old_rows(storage)
    first, second, third = _SEPARATORS
    pasted = f"Northwind notes{first}line two{second}line three{third}end"
    rows = [
        {"id": "row-u1", "role": "user", "content": pasted},
        _old_report("ag-7"),
        {"id": "row-a1", "role": "assistant", "content": f"ok{_SEPARATORS}"},
    ]
    session = session_store.Session(
        id="sess-pasted",
        title=f"Notes{first}pasted",
        history_rev=1,
        segments=[{"text": pasted, "start": 0.0, "end": 2.0}],
        chat_history=rows,
    )
    path = session_store.save(session)
    assert session_store.load("sess-pasted").chat_history == rows
    with open(path, "rb") as f:
        old_records = f.read().split(b"\n")

    journal = os.path.join(session_paths.subagents_dir("sess-pasted"), "ag-7")
    os.makedirs(journal)
    events = [
        {"seq": 1, "phase": "started", "task": pasted},
        {"seq": 2, "phase": "turn_limit", "turns_used": 120},
    ]
    with open(f"{journal}/events.jsonl", "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))

    runner.run_migrations()

    stored = session_store.load("sess-pasted")
    assert stored.title == session.title
    assert stored.segments == session.segments
    assert stored.chat_history[0] == rows[0]
    assert stored.chat_history[2] == rows[2]
    assert stored.chat_history[1]["agentReport"]["agents"][0]["stop_reason"] == "failed"
    # Only the record of the old report changed: each other record keeps its
    # bytes.
    with open(path, "rb") as f:
        new_records = f.read().split(b"\n")
    assert len(new_records) == len(old_records)
    differ = [i for i, old in enumerate(old_records) if old != new_records[i]]
    assert [json.loads(old_records[i])["message"]["id"] for i in differ] == ["row-ag-7"]

    with open(f"{journal}/events.jsonl", "rb") as f:
        records = f.read().decode("utf-8").split("\n")
    assert records[0] == json.dumps(events[0], ensure_ascii=False)
    assert json.loads(records[1]) == {
        "seq": 2,
        "phase": "killed",
        "turns_used": 120,
        "stop_reason": "round_limit",
    }
    assert records[2:] == [""]


def test_one_damaged_file_is_left_as_it_is_and_the_others_convert(storage):
    """A truncated UTF-8 character in one session file and in one agent
    journal: the upgrade completes, those files keep their bytes, and the
    healthy old files convert."""
    _old_rows(storage)
    healthy = session_store.Session(id="sess-healthy", chat_history=[_old_report("ag-2")])
    healthy_path = session_store.save(healthy)
    # A two-byte character whose second byte is missing ends each damaged file.
    damaged_path = session_paths.session_file("sess-damaged")
    with open(damaged_path, "wb") as f:
        f.write(json.dumps({"type": "message", "message": _old_report("ag-3")}).encode())
        f.write(b'\n{"note": "caf\xc3')

    journals = {}
    for agent_id, tail in (("ag-2", b"\n"), ("ag-3", b'\n{"seq": 2, "task": "caf\xc3')):
        directory = os.path.join(session_paths.subagents_dir("sess-healthy"), agent_id)
        os.makedirs(directory)
        journals[agent_id] = os.path.join(directory, "events.jsonl")
        with open(journals[agent_id], "wb") as f:
            f.write(json.dumps({"seq": 1, "phase": "turn_limit"}).encode() + tail)
    damaged_meta = os.path.join(os.path.dirname(journals["ag-3"]), "meta.json")
    with open(damaged_meta, "wb") as f:
        f.write(b'{"agent_id": "ag-3", "status": "stopped", "title": "caf\xc3')
    before = {p: _snapshot(p) for p in (damaged_path, journals["ag-3"], damaged_meta)}

    pending = [m["version"] for m in runner._discover_migrations() if m["version"] > 31]
    assert runner.run_migrations() == len(pending)

    conn = sqlite3.connect(storage)
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_version")}
    conn.close()
    assert set(pending) <= applied
    assert {p: _snapshot(p) for p in before} == before
    assert sorted(os.listdir(os.path.dirname(damaged_meta))) == ["events.jsonl", "meta.json"]
    report = session_store.read_file(healthy_path).chat_history[0]["agentReport"]
    assert report["agents"][0]["stop_reason"] == "failed"
    with open(journals["ag-2"], encoding="utf-8") as f:
        assert [json.loads(line) for line in f] == [
            {"seq": 1, "phase": "killed", "stop_reason": "round_limit"}
        ]


@pytest.mark.parametrize("odd", [["turn_limit"], {"reason": "error"}])
def test_a_stop_reason_that_is_not_text_stays_and_the_others_convert(storage, odd):
    """A tool input is model text, stored as an object. It can hold an agent
    key and a stop reason that is a list or an object. The same shape can be
    in a journal. The upgrade completes, those values stay, and the old
    records next to them convert."""
    _old_rows(storage)
    call = {
        "toolId": "t1",
        "toolName": "mcp__northwind__report",
        "input": {"agent_type": "worker", "stop_reason": odd},
    }
    rows = [
        {"id": "row-a1", "role": "assistant", "content": "", "toolUse": [call]},
        _old_report("ag-4"),
    ]
    path = session_store.save(session_store.Session(id="sess-odd", chat_history=rows))
    journal = os.path.join(session_paths.subagents_dir("sess-odd"), "ag-4")
    os.makedirs(journal)
    with open(f"{journal}/meta.json", "w") as f:
        json.dump({"agent_id": "ag-4", "status": [odd], "stop_reason": odd}, f)
    events = [
        {"seq": 1, "phase": "finished", "status": odd, "stop_reason": odd},
        {"seq": 2, "phase": "turn_limit"},
    ]
    with open(f"{journal}/events.jsonl", "w") as f:
        f.write("".join(json.dumps(e) + "\n" for e in events))

    pending = [m["version"] for m in runner._discover_migrations() if m["version"] > 31]
    assert runner.run_migrations() == len(pending)

    stored = session_store.read_file(path).chat_history
    assert stored[0]["toolUse"] == [call]
    assert stored[1]["agentReport"]["agents"][0]["stop_reason"] == "failed"
    with open(f"{journal}/meta.json") as f:
        assert json.load(f) == {"agent_id": "ag-4", "status": [odd], "stop_reason": odd}
    with open(f"{journal}/events.jsonl") as f:
        assert [json.loads(line) for line in f] == [
            events[0],
            {"seq": 2, "phase": "killed", "stop_reason": "round_limit"},
        ]
