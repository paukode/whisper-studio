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
from server.workspace import rewind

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


def _upgrade_from(last: int) -> None:
    """The real runner applies every version newer than the fixture's ledger."""
    pending = [m["version"] for m in runner._discover_migrations() if m["version"] > last]
    assert 35 in pending
    assert runner.run_migrations() == len(pending)


def _run_again(version: int = m034.VERSION) -> int:
    """Run the migration a second time through the runner."""
    conn = sqlite3.connect(runner.DB_PATH)
    conn.execute("DELETE FROM schema_version WHERE version = ?", (version,))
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


def _old_chat(client, extra: tuple = ()) -> None:
    """u1 -> the report of the team -> a1 (its stop_reason is the model's,
    not an agent's), then the ``extra`` rows."""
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
        *extra,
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

    _upgrade_from(33)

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


def _active_ids() -> list:
    return [row["id"] for row in load_session(SID).chat_history]


def test_a_version_made_active_again_before_the_upgrade_gets_the_new_stop_reasons(storage, client):
    """An install at 33 ran 032 once. A switch back to an old version then
    brought the old stop reasons into the active path. The repair converts
    them there, the row ids stay, and a switch away and back keeps them."""
    _ledger(storage, 33, _ROW_IDS)
    _old_chat(client)
    assert _op(client, "edit", row_id="u1", new_head_id="u1b").status_code == 200
    _send_new_version(client)
    assert _op(client, "switch", row_id="u1b", to_head="u1").status_code == 200
    assert _reasons(load_session(SID).chat_history) == ["error", "turn_limit"]
    ids = _active_ids()

    _upgrade_from(33)

    rows = load_session(SID).chat_history
    assert _reasons(rows) == ["failed", "round_limit"]
    assert _active_ids() == ids
    old = _report_row()["agentReport"]["agents"]
    new = rows[1]["agentReport"]["agents"]
    assert [{**a, "stop_reason": ""} for a in new] == [{**a, "stop_reason": ""} for a in old]
    assert rows[2]["stop_reason"] == "error"

    assert _op(client, "switch", row_id="u1", to_head="u1b").status_code == 200
    resp = _op(client, "switch", row_id="u1b", to_head="u1")
    assert resp.status_code == 200, resp.text
    assert _reasons(resp.json()["chat_history"]) == ["failed", "round_limit"]
    # A second run writes nothing.
    before = _snapshot(*_homes())
    assert _run_again() == 1
    assert _snapshot(*_homes()) == before


def test_a_team_report_in_the_active_path_converts(storage, tmp_path):
    """The agents of ``teamReports`` (the live card of an Agent call) are
    agent records too."""
    _ledger(storage, 33, _ROW_IDS)
    team = {
        "team_id": "team-2",
        "team_name": "audit",
        "status": "completed",
        "agents": {
            "reader": {
                "agent_id": "ag-3",
                "name": "reader",
                "task": "Read the schema",
                "agent_type": "explore",
                "role": "team",
                "status": "failed",
                "stop_reason": "error",
            }
        },
        "agentOrder": ["reader"],
    }
    rows = [{"id": "a2", "role": "assistant", "content": "", "teamReports": {"team-2": team}}]
    paths = _two_sessions(tmp_path, rows, [{"id": "u2", "role": "user", "content": "Hi"}])

    _upgrade_from(33)

    stored = session_store.read_file(paths["s-loose"]).chat_history
    agent = stored[0]["teamReports"]["team-2"]["agents"]["reader"]
    assert agent == {**team["agents"]["reader"], "stop_reason": "failed"}
    assert stored[0]["id"] == "a2"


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

    _upgrade_from(33)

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
    _upgrade_from(33)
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


@pytest.mark.parametrize("odd", [["turn_limit"], {"reason": "error"}, "error"])
def test_a_stop_reason_in_a_tool_input_of_a_put_away_version_stays(storage, client, odd):
    """A tool input is model text, stored as an object. It can hold an agent
    key and a stop reason: text, a list or an object. The repair completes,
    the tool input stays, and the old reports in the same file convert."""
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

    _upgrade_from(33)

    with open(path, encoding="utf-8") as f:
        rows = json.load(f)["forks"][session_versions.ROOT]["tails"]["u1"]["rows"]
    assert rows[-1]["toolUse"] == [call]
    assert _reasons(rows) == ["failed", "round_limit"]


# ── tool inputs ──────────────────────────────────────────────────────────────


def _preview_call(tool_id: str, args) -> dict:
    """A workflow preview card as the chat stores it. Its launch key hashes
    the args, so a changed byte makes a launched card offer Approve again."""
    return {
        "toolId": tool_id,
        "toolName": "workflow_preview",
        "status": "complete",
        "result": "Preview ready.",
        "input": {
            "script": "export default async function run(ctx) {}",
            "name": "audit",
            "description": "",
            "phases": [],
            "budget_tokens": 200000,
            "args": args,
            "model_id": "claude-opus",
            "effort_label": "ultracode",
            "workspace_path": "/tmp/northwind",
        },
    }


# A card the user did not approve yet, and one that launched: both hold args
# shaped like an agent record with an old stop reason.
_PREVIEW_ROW = {
    "id": "p1",
    "role": "assistant",
    "content": "",
    "toolUse": [
        _preview_call("t-pending", {"agent_type": "reviewer", "stop_reason": "error"}),
        _preview_call(
            "t-launched",
            {"agents": [{"agent_id": "ag-9", "stop_reason": "turn_limit"}], "deep": [[{}]]},
        ),
    ],
}


def _workflow_row() -> dict:
    # A completed Workflow.run saves its input twice: on the tool card and on
    # the trace opened from the same assistant reply. Neither is a report.
    args = {
        "agent_type": "fixture",
        "stop_reason": "error",
        "agentReport": _report_row()["agentReport"],
    }
    tool_input = {"name": "missing-workflow", "args": args}
    result = "No such workflow."
    return {
        "id": "w1",
        "role": "assistant",
        "content": result,
        "toolUse": [
            {
                "toolId": "c",
                "toolName": "Workflow.run",
                "input": tool_input,
                "result": result,
                "status": "complete",
            }
        ],
        "traces": [
            {
                "id": "c",
                "name": "Workflow.run",
                "input": tool_input,
                "output": result,
                "status": "complete",
            }
        ],
    }


def _install_through_034(storage, monkeypatch):
    """Let startup stamp 034; next startup must not depend on running it again."""
    _ledger(storage, 33, _ROW_IDS)
    migrations = runner._discover_migrations()
    with monkeypatch.context() as patch:
        patch.setattr(
            runner, "_discover_migrations", lambda: [m for m in migrations if m["version"] <= 34]
        )
        assert runner.run_migrations() == 1


def test_loading_chat_with_workflow_but_no_reports_writes_nothing(storage, client, monkeypatch):
    _install_through_034(storage, monkeypatch)
    url = f"/api/sessions/{SID}"
    row = _workflow_row()
    assert client.put(url, json={"title": "Workflow", "chatHistory": [row]}).status_code == 200
    assert client.get(url).json()["chatHistory"] == [row]
    before = _snapshot(*_homes())

    _upgrade_from(34)

    assert client.get(url).json()["chatHistory"] == [row]
    assert _snapshot(*_homes()) == before


@pytest.mark.parametrize("last", [31, 34])
@pytest.mark.parametrize("where", ["active", "version", "journal"])
def test_the_args_of_a_workflow_preview_stay_byte_for_byte(
    storage, client, monkeypatch, where, last
):
    """The first 034 left old reports in the active path. By the next upgrade
    those rows might still be active, put away, or in a pending versions journal.
    Tool inputs travel with them but are not agent reports."""
    if last == 34:
        _install_through_034(storage, monkeypatch)
    else:
        _ledger(storage, last, _ROW_IDS)
    _old_chat(client, (_PREVIEW_ROW, _workflow_row()))
    journal = session_paths.versions_file(SID, session_paths.VERSIONS_JOURNAL)
    if where == "version":
        assert _op(client, "edit", row_id="u1", new_head_id="u1b").status_code == 200
    elif where == "journal":
        real_finish = session_versions._finish

        def crash(session_id, journal):
            raise RuntimeError("the app quit here")

        monkeypatch.setattr(session_versions, "_finish", crash)
        with pytest.raises(RuntimeError):
            _op(client, "edit", row_id="u1", new_head_id="u1b")
        monkeypatch.setattr(session_versions, "_finish", real_finish)
        assert os.path.isfile(journal)

    _upgrade_from(last)

    if where == "active":
        rows = load_session(SID).chat_history
    elif where == "version":
        table = session_versions.read_sidecar(SID)
        rows = table["forks"][session_versions.ROOT]["tails"]["u1"]["rows"]
    else:
        with open(journal, encoding="utf-8") as f:
            table = json.load(f)["sidecar"]
        rows = table["forks"][session_versions.ROOT]["tails"]["u1"]["rows"]
    assert [row["id"] for row in rows] == ["u1", "r1", "a1", "p1", "w1"]
    assert rows[2]["stop_reason"] == "error"  # The model's reason is not an agent outcome.
    assert json.dumps(rows[3]["toolUse"], ensure_ascii=False) == json.dumps(
        _PREVIEW_ROW["toolUse"], ensure_ascii=False
    )
    assert rows[4] == _workflow_row()
    assert _reasons(rows) == ["failed", "round_limit"]
    assert runner.run_migrations() == 0
    # Even if explicitly replayed, the repair writes no healthy history file.
    before = _snapshot(*_homes())
    assert _run_again(35 if last == 34 else 34) == 1
    assert _snapshot(*_homes()) == before


@pytest.mark.parametrize(
    ("filename", "damage"),
    [
        (session_paths.VERSIONS_FILE, "tail"),
        (session_paths.VERSIONS_FILE, "fork"),
        (session_paths.VERSIONS_FILE, "tails"),
        (session_paths.VERSIONS_FILE, "rows"),
        (session_paths.VERSIONS_FILE, "row"),
        (session_paths.VERSIONS_FILE, "order"),
        (session_paths.VERSIONS_FILE, "writes"),
        (session_paths.VERSIONS_JOURNAL, "tail"),
        (session_paths.VERSIONS_JOURNAL, "redo"),
    ],
)
def test_damaged_version_is_not_partly_converted(storage, client, filename, damage, caplog):
    # Both 034 and 035 will see the damage. Start with a real edit whose
    # put-away tail holds old reports, then spoil another part of its file.
    _ledger(storage, 33, _ROW_IDS)
    _old_chat(client)
    assert _op(client, "edit", row_id="u1", new_head_id="u1b").status_code == 200
    table = session_versions.read_sidecar(SID)
    forks = table["forks"]
    fork = forks[session_versions.ROOT]
    tails = fork["tails"]
    assert _reasons(tails["u1"]["rows"]) == ["error", "turn_limit"]
    journal = {
        "rev": 1,
        "sidecar": table,
        "undo": [],
        "redo": [],
        "drop": [],
        "forget": [],
        "tail": [session_versions.ROOT, "u1"],
    }
    if damage == "tail":
        tails["u2"] = None
    elif damage == "fork":
        forks["u2"] = []
    elif damage == "tails":
        forks["u2"] = {"tails": []}
    elif damage == "rows":
        tails["u2"] = {"rows": {}}
    elif damage == "row":
        tails["u1"]["rows"].append(None)
    elif damage == "order":
        fork["order"].append({})
    elif damage == "writes":
        tails["u1"]["writes"] = [None]
    elif damage == "redo":
        journal["redo"] = "damaged"
    path = session_paths.versions_file(SID, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(journal if filename == session_paths.VERSIONS_JOURNAL else table, f)
    neighbor = session_store.save(
        session_store.Session(id="neighbor", chat_history=[_report_row()])
    )
    before = _snapshot(*_homes())[path]

    _upgrade_from(33)

    assert _snapshot(*_homes())[path] == before
    assert all(f"migration {v}: {path}" in caplog.text for v in ("034", "035"))
    assert _reasons(session_store.read_file(neighbor).chat_history) == ["failed", "round_limit"]


@pytest.mark.parametrize(
    ("undo_write", "include_writes"),
    [(True, False), (True, True), (False, False)],
    ids=["damaged-target", "recoverable-target", "legacy-target-without-undo"],
)
def test_pending_undo_target_needs_writes(storage, client, tmp_path, undo_write, include_writes):
    _ledger(storage, 34, _ROW_IDS)
    session_store.save(session_store.Session(id=SID, history_rev=1))
    path = tmp_path / "proj" / "notes.txt"
    undo = []
    if undo_write:
        path.write_text("from the turn")
        entry = rewind.record_write(SID, "tool-1", str(path), path.name, None, created=True)
        undo.append(entry["seq"])
    target = {"rows": [{"id": "u1", "role": "user"}, _report_row()]}
    if include_writes:
        target["writes"] = undo
    fork = {
        "order": ["old", "u1", "u2"],
        "selected": "u2",
        # Recovery never needs the writes of this older, unreferenced tail.
        "tails": {"old": {"rows": [{"id": "old", "role": "user"}]}, "u1": target},
    }
    root = session_versions.ROOT
    session_versions._write_journal(
        SID, {"rev": 1, "sidecar": {"forks": {root: fork}}, "undo": undo, "tail": [root, "u1"]}
    )
    if undo_write:
        # Recovery must now skip the undo and move its seq from writes to kept.
        path.write_text("later user edit")
    journal = session_paths.versions_file(SID, session_paths.VERSIONS_JOURNAL)
    before = _snapshot(*_homes())[journal]

    _upgrade_from(34)

    if undo_write and not include_writes:
        assert _snapshot(*_homes())[journal] == before
        return
    assert client.get(f"/api/sessions/{SID}").status_code == 200
    assert not os.path.exists(journal)
    tails = session_versions.read_sidecar(SID)["forks"][root]["tails"]
    assert _reasons(tails["u1"]["rows"]) == ["failed", "round_limit"]
    assert tails["old"] == fork["tails"]["old"]
    if undo_write:
        assert tails["u1"]["writes"] == [] and tails["u1"]["kept"] == undo
        assert path.read_text() == "later user edit"
    else:
        assert "writes" not in tails["u1"]


def test_upgrade_from_034_leaves_a_damaged_neighbor_untouched(storage, tmp_path, caplog):
    _ledger(storage, 34, _ROW_IDS)
    paths = _two_sessions(tmp_path, [_report_row()], [_report_row()])
    damaged = paths["s-loose"]
    with open(damaged, "ab") as f:
        f.write(b'{"type":"not-a-session-record"}\n')
    before = _snapshot(*_homes())[damaged]

    _upgrade_from(34)

    assert _snapshot(*_homes())[damaged] == before
    assert f"migration 035: {damaged}" in caplog.text
    assert _reasons(session_store.read_file(paths["s-proj"]).chat_history) == [
        "failed",
        "round_limit",
    ]
