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

from server.infrastructure import session_paths
from server.migrations import runner


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    db = tmp_path / "sessions.db"
    monkeypatch.setattr(runner, "DB_PATH", str(db))
    return db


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
