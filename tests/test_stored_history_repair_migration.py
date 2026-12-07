"""Migration 034 repairs what migrations 031 and 032 left in stored history.

Real files in tmp storage, written by the app's own store and by its
versions routes, and the migration runs through the app's own runner:

- an install whose ledger holds 31 for the job vocabulary migration (a
  development build numbered it so) never ran the migration that gives each
  chat row an id. Its rows get one now, and a row that has an id keeps it;
- the put-away versions of a chat, and the journal of a versions operation
  that stopped part way, get the stop reasons of the one job vocabulary.
"""

from __future__ import annotations

import importlib
import json
import os
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import workspace
from server.infrastructure import session_paths, session_store, session_versions
from server.infrastructure.sessions import load_session
from server.infrastructure.sessions import router as sessions_router
from server.migrations import runner

m031 = importlib.import_module("server.migrations.031_stamp_chat_row_ids")
m034 = importlib.import_module("server.migrations.034_repair_stored_history")

SID = "sess-repair"
# What the ledger says for version 31 on each of the two histories.
_ROW_IDS = m031.DESCRIPTION
_JOB_VOCABULARY = "Rewrite stored jobs and agent records in the one job vocabulary"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    db = tmp_path / "sessions.db"
    monkeypatch.setattr(runner, "DB_PATH", str(db))
    return db


@pytest.fixture
def client(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(workspace, "get_workspace_path", lambda: str(root))
    app = FastAPI()
    app.include_router(sessions_router)
    return TestClient(app)


def _ledger(db, last: int, description_31: str) -> None:
    """A sessions.db whose ledger holds every version up to ``last``."""
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, "
        "description TEXT NOT NULL, applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    conn.execute("DELETE FROM schema_version")
    conn.executemany(
        "INSERT INTO schema_version (version, description) VALUES (?, ?)",
        [(v, description_31 if v == 31 else "applied") for v in range(1, last + 1)],
    )
    conn.commit()
    conn.close()


def _run_again() -> int:
    """Run the migration a second time through the runner."""
    conn = sqlite3.connect(runner.DB_PATH)
    conn.execute("DELETE FROM schema_version WHERE version = ?", (m034.VERSION,))
    conn.commit()
    conn.close()
    return runner.run_migrations()


def _snapshot(*roots) -> dict:
    """The bytes, the write time and the inode of every file under the roots."""
    out = {}
    for root in roots:
        for folder, _dirs, files in os.walk(root):
            for name in files:
                path = os.path.join(folder, name)
                stat = os.stat(path)
                with open(path, "rb") as f:
                    out[path] = (f.read(), stat.st_mtime_ns, stat.st_ino)
    return out


def _homes() -> list:
    return [session_paths.sessions_root(), session_paths.projects_root()]


# ── row ids ──────────────────────────────────────────────────────────────────


def _two_sessions(tmp_path, loose_rows: list, project_rows: list) -> dict:
    """One session in ``sessions/`` and one in a project folder, written by
    the store. Returns {session id: path}."""
    project = tmp_path / "northwind"
    project.mkdir()
    os.makedirs(session_paths.sessions_root(), exist_ok=True)
    paths = {
        "s-loose": os.path.join(session_paths.sessions_root(), "s-loose.jsonl"),
        "s-proj": os.path.join(session_paths.project_dir(str(project)), "s-proj.jsonl"),
    }
    for (session_id, path), rows in zip(paths.items(), (loose_rows, project_rows), strict=True):
        session = session_store.Session(id=session_id, title="Northwind", chat_history=rows)
        session_store.write_file(session, path)
    return paths


# The ledger of an install that ran the development build, before and after
# that build got the migrations 032 and 033 of this release.
@pytest.mark.parametrize("last", [31, 33])
def test_rows_of_the_other_031_history_get_an_id_and_a_row_keeps_the_one_it_has(
    storage, tmp_path, last
):
    _ledger(storage, last, _JOB_VOCABULARY)
    paths = _two_sessions(
        tmp_path,
        [{"role": "user", "content": "Count the orders"}, {"role": "assistant", "content": "42"}],
        [{"id": "keep", "role": "user", "content": "And the returns"}, {"role": "cron_event"}],
    )

    pending = [m["version"] for m in runner._discover_migrations() if m["version"] > last]
    assert m034.VERSION in pending
    assert runner.run_migrations() == len(pending)

    rows = {sid: session_store.read_file(path).chat_history for sid, path in paths.items()}
    ids = [row["id"] for chat in rows.values() for row in chat]
    assert all(isinstance(i, str) and i for i in ids)
    assert len(set(ids)) == len(ids)
    assert rows["s-proj"][0]["id"] == "keep"
    without_ids = [{k: v for k, v in row.items() if k != "id"} for row in rows["s-loose"]]
    assert without_ids == [
        {"role": "user", "content": "Count the orders"},
        {"role": "assistant", "content": "42"},
    ]
    # A second run changes nothing: each id is the row's for its whole life.
    before = _snapshot(*_homes())
    assert _run_again() == 1
    assert _snapshot(*_homes()) == before


def test_rows_of_the_main_history_keep_their_ids_and_no_file_is_written(storage, tmp_path):
    """Migration 031 gave each row an id on this history."""
    _ledger(storage, 31, _ROW_IDS)
    _two_sessions(
        tmp_path,
        [{"id": "u1", "role": "user", "content": "Count the orders"}],
        [{"id": "u2", "role": "user", "content": "And the returns"}],
    )
    before = _snapshot(*_homes())

    runner.run_migrations()

    assert _snapshot(*_homes()) == before


# ── stored versions ──────────────────────────────────────────────────────────


def _report_row() -> dict:
    """The report of a team of two, as the app stored it before the one job
    vocabulary: one agent failed, one stopped at its round limit."""
    return {
        "id": "r1",
        "role": "agent_report",
        "content": "",
        "timestamp": "2026-12-01T10:00:20.000Z",
        "agentReport": {
            "team_id": "team-1",
            "team_name": "audit",
            "agents": [
                {
                    "name": "reader",
                    "agent_id": "ag-1",
                    "agent_type": "explore",
                    "task": "Read the Northwind schema",
                    "result": "",
                    "status": "failed",
                    "stop_reason": "error",
                    "turns_used": 3,
                },
                {
                    "name": "writer",
                    "agent_id": "ag-2",
                    "agent_type": "general",
                    "task": "Write the import plan",
                    "result": "A part of the plan.",
                    "status": "completed",
                    "stop_reason": "turn_limit",
                    "turns_used": 120,
                },
            ],
        },
    }


def _old_chat(client) -> None:
    """u1 -> the report of the team -> a1 (its stop_reason is the model's,
    not an agent's)."""
    rows = [
        {
            "id": "u1",
            "role": "user",
            "content": "Audit the import",
            "timestamp": "2026-12-01T10:00:00.000Z",
        },
        _report_row(),
        {
            "id": "a1",
            "role": "assistant",
            "content": "One agent failed.",
            "timestamp": "2026-12-01T10:00:30.000Z",
            "stop_reason": "error",
        },
    ]
    resp = client.put(
        f"/api/sessions/{SID}",
        json={
            "title": "Audit",
            "createdAt": "2026-12-01T10:00:00Z",
            "updatedAt": "2026-12-01T10:00:30Z",
            "segments": [],
            "chatHistory": rows,
            "speakerNames": {},
            "historyRev": 0,
        },
    )
    assert resp.status_code == 200, resp.text


def _op(client, action: str, **body):
    return client.post(f"/api/sessions/{SID}/versions/{action}", json=body)


def _send_new_version(client) -> None:
    """The client stores the edited message as the new head."""
    new_head = {
        "id": "u1b",
        "role": "user",
        "content": "Audit the import again",
        "timestamp": "2026-12-01T10:01:00.000Z",
    }
    rows = [*load_session(SID).chat_history, new_head]
    resp = client.put(
        f"/api/sessions/{SID}",
        json={
            "title": "Audit",
            "createdAt": "2026-12-01T10:00:00Z",
            "updatedAt": "2026-12-01T10:01:00Z",
            "segments": [],
            "chatHistory": rows,
            "speakerNames": {},
            "historyRev": 1,
        },
    )
    assert resp.status_code == 200, resp.text


def _reasons(rows: list) -> list:
    report = next(row for row in rows if row.get("id") == "r1")
    return [agent["stop_reason"] for agent in report["agentReport"]["agents"]]


def test_a_switch_back_to_a_put_away_version_shows_the_new_stop_reasons(storage, client):
    _ledger(storage, 33, _ROW_IDS)
    _old_chat(client)
    assert _op(client, "edit", row_id="u1", new_head_id="u1b").status_code == 200
    _send_new_version(client)
    versions = session_paths.versions_file(SID)
    tail = session_versions.read_sidecar(SID)["forks"][session_versions.ROOT]["tails"]["u1"]
    assert _reasons(tail["rows"]) == ["error", "turn_limit"]

    assert runner.run_migrations() == 1

    resp = _op(client, "switch", row_id="u1b", to_head="u1")
    assert resp.status_code == 200, resp.text
    rows = resp.json()["chat_history"]
    assert [row["id"] for row in rows] == ["u1", "r1", "a1"]
    assert _reasons(rows) == ["failed", "round_limit"]
    # Every other value of the version is as it was: the agents' statuses,
    # and the stop reason of a row that is no agent record.
    old = _report_row()["agentReport"]["agents"]
    new = rows[1]["agentReport"]["agents"]
    assert [{**a, "stop_reason": ""} for a in new] == [{**a, "stop_reason": ""} for a in old]
    assert rows[2]["stop_reason"] == "error"
    assert _reasons(load_session(SID).chat_history) == ["failed", "round_limit"]
    # The write was atomic: no temporary file stays next to the versions file.
    assert not [n for n in os.listdir(os.path.dirname(versions)) if n.endswith(".tmp")]


def test_a_versions_operation_that_stopped_is_finished_with_the_new_stop_reasons(
    storage, client, monkeypatch
):
    _ledger(storage, 33, _ROW_IDS)
    _old_chat(client)
    real_finish = session_versions._finish

    def crash(session_id, journal):
        raise RuntimeError("the app quit here")

    monkeypatch.setattr(session_versions, "_finish", crash)
    with pytest.raises(RuntimeError):
        _op(client, "edit", row_id="u1", new_head_id="u1b")
    monkeypatch.setattr(session_versions, "_finish", real_finish)
    # The session holds the new path. The put-away version is in the
    # journal only: the versions file is not written yet.
    journal = session_paths.versions_file(SID, session_paths.VERSIONS_JOURNAL)
    assert os.path.isfile(journal)
    assert session_versions.read_sidecar(SID) == {"forks": {}}

    assert runner.run_migrations() == 1

    # The next read of the session finishes the operation.
    assert client.get(f"/api/sessions/{SID}").status_code == 200
    assert not os.path.exists(journal)
    tail = session_versions.read_sidecar(SID)["forks"][session_versions.ROOT]["tails"]["u1"]
    assert _reasons(tail["rows"]) == ["failed", "round_limit"]
    _send_new_version(client)
    rows = _op(client, "switch", row_id="u1b", to_head="u1").json()["chat_history"]
    assert _reasons(rows) == ["failed", "round_limit"]


def test_versions_in_the_new_vocabulary_are_not_written_and_a_damaged_file_stays(
    storage, client, caplog
):
    _ledger(storage, 33, _ROW_IDS)
    _old_chat(client)
    assert _op(client, "edit", row_id="u1", new_head_id="u1b").status_code == 200
    assert runner.run_migrations() == 1
    # A versions file that ends in the middle of a character, and a journal
    # that holds no versions table.
    session_store.save(session_store.Session(id="s-damaged", chat_history=[{"id": "u9"}]))
    damaged = {
        name: session_paths.versions_file("s-damaged", name)
        for name in (session_paths.VERSIONS_FILE, session_paths.VERSIONS_JOURNAL)
    }
    os.makedirs(session_paths.session_dir("s-damaged"), exist_ok=True)
    with open(damaged[session_paths.VERSIONS_FILE], "wb") as f:
        f.write(b'{"forks": {"__root__": {"tails": {"u9": {"rows": [{"note": "caf\xc3')
    with open(damaged[session_paths.VERSIONS_JOURNAL], "w") as f:
        json.dump(["not", "a", "journal"], f)
    before = _snapshot(*_homes())
    assert set(damaged.values()) < set(before)

    assert _run_again() == 1

    assert _snapshot(*_homes()) == before
    left = [r.getMessage() for r in caplog.records if "left as it is" in r.getMessage()]
    assert all(any(path in message for message in left) for path in damaged.values())


@pytest.mark.parametrize("odd", [["turn_limit"], {"reason": "error"}])
def test_a_stop_reason_that_is_not_text_in_a_put_away_version_stays(storage, client, odd):
    """A tool input is model text, stored as an object. It can hold an agent
    key and a stop reason that is a list or an object. The repair completes,
    that value stays, and the old reports in the same file convert."""
    _ledger(storage, 33, _ROW_IDS)
    _old_chat(client)
    assert _op(client, "edit", row_id="u1", new_head_id="u1b").status_code == 200
    path = session_paths.versions_file(SID)
    with open(path, encoding="utf-8") as f:
        table = json.load(f)
    call = {"toolId": "t1", "input": {"agent_type": "worker", "stop_reason": odd}}
    table["forks"][session_versions.ROOT]["tails"]["u1"]["rows"].append(
        {"id": "a9", "role": "assistant", "content": "", "toolUse": [call]}
    )
    with open(path, "w", encoding="utf-8") as f:
        json.dump(table, f)

    assert runner.run_migrations() == 1

    with open(path, encoding="utf-8") as f:
        rows = json.load(f)["forks"][session_versions.ROOT]["tails"]["u1"]["rows"]
    assert rows[-1]["toolUse"] == [call]
    assert _reasons(rows) == ["failed", "round_limit"]
