"""Migration 033 splits the Ultracode switch from the thinking level.

Real files in tmp storage, written the way the app wrote them before the
split: a config.user.json whose level is "ultracode", a sessions.db with
workflow runs at that level, session files in both homes with paused turns,
and the versions files of those sessions. The database has every migration
but this one, as an app updated to this release has it, and the migration
runs through the app's own runner.
"""

from __future__ import annotations

import copy
import importlib
import json
import os
import sqlite3
from types import SimpleNamespace

import pytest

from server.infrastructure import config, session_paths, session_store, session_versions
from server.migrations import runner

m033 = importlib.import_module("server.migrations.033_split_ultracode_switch")
m009 = importlib.import_module("server.migrations.009_add_workflow_runs")

# The turnSettings of the two paused rows, as the store writes them, before
# and after. A converted file differs from the old one in these bytes only.
_OLD_ULTRA = '"turnSettings": {"model": "opus5.5", "effort_level": "ultracode"}'
_NEW_ULTRA = '"turnSettings": {"model": "opus5.5", "effort_level": "max", "ultracode": true}'
_OLD_HIGH = '"turnSettings": {"model": "sonnet5.5", "effort_level": "high"}'
_NEW_HIGH = '"turnSettings": {"model": "sonnet5.5", "effort_level": "high", "ultracode": false}'

# A workflow preview card as the client stored it: the level it was made at
# is part of the hash that marks the card as launched.
_CARD = {
    "toolId": "wf-card-1",
    "toolName": "workflow_preview",
    "input": {
        "script": "export const meta = { name: 'audit', phases: ['scan'] }",
        "name": "audit",
        "description": "",
        "phases": ["scan"],
        "budget_tokens": None,
        "args": None,
        "model_id": "opus5.5",
        "effort_label": "ultracode",
        "workspace_path": "",
    },
    "status": "complete",
}


def _rows(tag: str) -> list:
    """The chat rows of one old session: a user row, a row that paused on a
    question at "ultracode" (it also holds a preview card), a row that paused
    on a folder card at "high", and a row with no turnSettings."""
    return [
        {
            "id": f"{tag}-u1",
            "role": "user",
            "content": "Plan the Northwind import with ultracode",
            "timestamp": "2026-12-01T10:00:00.000Z",
        },
        {
            "id": f"{tag}-a1",
            "role": "assistant",
            "content": "Which tables? Café, 東京",
            "timestamp": "2026-12-01T10:00:05.000Z",
            "userQuestions": [{"toolUseId": "q-1", "question": "Which tables?"}],
            "toolUse": [copy.deepcopy(_CARD)],
            "_thinkingMs": 1200,
            "turnSettings": {"model": "opus5.5", "effort_level": "ultracode"},
        },
        {
            "id": f"{tag}-a2",
            "role": "assistant",
            "content": "",
            "timestamp": "2026-12-01T10:01:00.000Z",
            "toolUse": [
                {
                    "toolId": "ws-1",
                    "toolName": "ws_workspace_prompt",
                    "input": {"reason": "The import needs a folder"},
                    "status": "pending",
                }
            ],
            "turnSettings": {"model": "sonnet5.5", "effort_level": "high"},
        },
        {
            "id": f"{tag}-a3",
            "role": "assistant",
            "content": "The level was ultracode.",
            "timestamp": "2026-12-01T10:02:00.000Z",
            "toolUse": [
                {
                    "toolId": "t-9",
                    "toolName": "Config.set",
                    "input": {"key": "effort_level", "value": "ultracode"},
                    "status": "complete",
                }
            ],
        },
    ]


def _versions(tag: str) -> dict:
    """A versions table with one put-away version of the old rows."""
    rows = _rows(f"{tag}-old")
    return {
        "forks": {
            session_versions.ROOT: {
                "order": [rows[0]["id"], f"{tag}-u1"],
                "selected": f"{tag}-u1",
                "tails": {rows[0]["id"]: {"rows": rows, "writes": [3, 4], "kept": [2]}},
            }
        }
    }


def _read(path) -> str:
    with open(path, encoding="utf-8") as f:
        return f.read()


def _converted(text: str) -> str:
    """The text of an old file after the migration: the turnSettings of the
    paused rows change, every other byte stays."""
    assert _OLD_ULTRA in text and _OLD_HIGH in text
    return text.replace(_OLD_ULTRA, _NEW_ULTRA).replace(_OLD_HIGH, _NEW_HIGH)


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


def _runs(db) -> dict:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return {r["run_id"]: dict(r) for r in conn.execute("SELECT * FROM workflow_runs")}
    finally:
        conn.close()


def _seed_db(db, *, workflow_runs: bool = True) -> None:
    """A sessions.db that has every migration but 033."""
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, description TEXT NOT NULL, "
        "applied_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    conn.executemany(
        "INSERT INTO schema_version (version, description) VALUES (?, 'applied')",
        [(m["version"],) for m in runner._discover_migrations() if m["version"] != m033.VERSION],
    )
    if workflow_runs:
        # The table as the workflow manager makes it, a run as start_run
        # stores it and a nested run as its parent stores it.
        m009.migrate(conn)
        conn.execute(
            "INSERT INTO workflow_runs (run_id, name, session_id, status, phases_json, "
            "args_json, model_key, effort_label, workspace_path, budget_tokens, resumed_from, "
            "started_at) VALUES ('wf-parent', 'audit', 's-loose', 'done', '[\"scan\"]', 'null', "
            "'opus5.5', 'ultracode', '/tmp/northwind', 400000, '', '2026-12-01T10:00:00Z')"
        )
        conn.execute(
            "INSERT INTO workflow_runs (run_id, name, session_id, status, model_key, "
            "effort_label, workspace_path, budget_tokens, resumed_from, started_at) "
            "VALUES ('wf-child', 'wf-parent/scan', 's-loose', 'done', 'opus5.5', 'ultracode', "
            "'/tmp/northwind', 100000, 'wf-parent', '2026-12-01T10:00:09Z')"
        )
        for run_id, level in (("wf-high", "high"), ("wf-none", None)):
            conn.execute(
                "INSERT INTO workflow_runs (run_id, name, session_id, status, model_key, "
                "effort_label, started_at) VALUES (?, 'ultracode', 's-loose', 'done', "
                "'sonnet5.5', ?, '2026-12-01T11:00:00Z')",
                (run_id, level),
            )
    conn.commit()
    conn.close()


def _run_again() -> int:
    """Run the migration a second time through the runner."""
    conn = sqlite3.connect(runner.DB_PATH)
    conn.execute("DELETE FROM schema_version WHERE version = ?", (m033.VERSION,))
    conn.commit()
    conn.close()
    return runner.run_migrations()


@pytest.fixture
def storage(tmp_path, monkeypatch):
    """The user root, the data root and the database of one install, in tmp."""
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("WHISPER_USER_DIR", str(user))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    # The app reads the user layer from this module attribute.
    monkeypatch.setattr(config, "USER_CONFIG_PATH", str(user / "config.user.json"))
    config._invalidate_cache()
    db = tmp_path / "sessions.db"
    monkeypatch.setattr(runner, "DB_PATH", str(db))
    return SimpleNamespace(
        db=db, user=user, config=user / "config.user.json", data=tmp_path / "data", tmp=tmp_path
    )


@pytest.fixture
def old_install(storage):
    """Everything an install from before the split can hold."""
    _seed_db(storage.db)
    old_config = {
        "model_mode": "cloud",
        "default_chat_model": "opus5.5",
        "effort_level": "ultracode",
        "memory": True,
        "chat_models": {
            "lab": {"id": "us.lab.model-v1:0", "label": "Lab", "supports_ultracode": True}
        },
        "feature_flags": {"sonic": False},
    }
    storage.config.write_text(json.dumps(old_config, indent=2))

    workspace = storage.tmp / "northwind"
    workspace.mkdir()
    os.makedirs(session_paths.sessions_root(), exist_ok=True)
    files = {
        "s-loose": os.path.join(session_paths.sessions_root(), "s-loose.jsonl"),
        "s-proj": os.path.join(session_paths.project_dir(str(workspace)), "s-proj.jsonl"),
    }
    versions, journals = {}, {}
    for session_id, path in files.items():
        session = session_store.Session(
            id=session_id,
            title="Northwind import",
            created_at="2026-12-01T10:00:00Z",
            updated_at="2026-12-01T10:02:00Z",
            history_rev=2,
            segments=[{"text": "ultracode", "start": 0.0, "end": 1.5}],
            chat_history=_rows(session_id),
        )
        session_store.write_file(session, path)
        session_versions.write_sidecar(session_id, _versions(session_id))
        versions[session_id] = session_paths.versions_file(session_id)
        # A versions operation that stopped part way: its table becomes the
        # versions file when the session is next read.
        journals[session_id] = session_paths.versions_file(
            session_id, session_paths.VERSIONS_JOURNAL
        )
        journal = {"rev": 3, "sidecar": _versions(f"{session_id}-j"), "undo": [4], "redo": []}
        with open(journals[session_id], "w", encoding="utf-8") as f:
            json.dump(journal, f, ensure_ascii=False)

    assert os.path.dirname(files["s-loose"]) != os.path.dirname(files["s-proj"])
    assert os.path.dirname(versions["s-proj"]).startswith(session_paths.projects_root())
    return SimpleNamespace(
        **vars(storage),
        old_config=old_config,
        files=files,
        versions=versions,
        journals=journals,
    )


def test_the_config_level_becomes_max_with_the_switch_on(old_install):
    assert runner.run_migrations() == 1

    text = _read(old_install.config)
    new = json.loads(text)
    assert new["effort_level"] == "max"
    assert new["ultracode"] is True
    others = {k: v for k, v in new.items() if k not in ("effort_level", "ultracode")}
    assert others == {k: v for k, v in old_install.old_config.items() if k != "effort_level"}
    # Every key keeps its place, and the switch is next to the level.
    keys = list(new)
    assert [k for k in keys if k != "ultracode"] == list(old_install.old_config)
    assert keys.index("ultracode") == keys.index("effort_level") + 1
    # The file is one the app could have written, and the app reads it.
    assert text == json.dumps(new, indent=2)
    assert config._load_user_config() == new
    # The write was atomic: no temporary file stays next to it.
    assert os.listdir(old_install.user) == ["config.user.json"]


@pytest.mark.parametrize("end", ["", "\n"])
def test_the_config_file_keeps_its_end_and_a_switch_key_keeps_its_place(storage, end):
    _seed_db(storage.db)
    old = {"ultracode": False, "memory": False, "effort_level": "ultracode", "data_dir": ""}
    storage.config.write_text(json.dumps(old, indent=2) + end)

    assert runner.run_migrations() == 1

    text = _read(storage.config)
    new = json.loads(text)
    assert new == {**old, "effort_level": "max", "ultracode": True}
    assert list(new) == list(old)
    assert text.endswith("}" + end)


def test_a_config_with_another_level_is_not_written(storage):
    _seed_db(storage.db)
    # Formatted by hand: a write would change the indent.
    text = '{\n    "effort_level": "extra",\n    "default_chat_model": "sonnet5.5"\n}\n'
    storage.config.write_text(text)
    before = _snapshot(storage.user)

    assert runner.run_migrations() == 1

    assert _snapshot(storage.user) == before
    assert "ultracode" not in _read(storage.config)


def test_no_config_file_and_no_workflow_table_are_fine(storage):
    _seed_db(storage.db, workflow_runs=False)

    assert runner.run_migrations() == 1

    assert not storage.config.exists()
    conn = sqlite3.connect(storage.db)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_version")}
    conn.close()
    assert "workflow_runs" not in tables
    assert m033.VERSION in applied


def test_workflow_runs_and_their_nested_runs_get_the_real_level(old_install):
    before = _runs(old_install.db)

    assert runner.run_migrations() == 1

    after = _runs(old_install.db)
    assert {run_id: row["effort_label"] for run_id, row in after.items()} == {
        "wf-parent": "max",
        "wf-child": "max",
        "wf-high": "high",
        "wf-none": None,
    }
    # Nothing but the level changed, in any row.
    for run_id, row in after.items():
        assert {**row, "effort_label": None} == {**before[run_id], "effort_label": None}


def test_paused_turns_in_every_home_get_the_switch(old_install):
    before = {name: _read(path) for name, path in old_install.files.items()}

    assert runner.run_migrations() == 1

    for name, path in old_install.files.items():
        # Only the turnSettings of the two paused rows changed: the metadata,
        # the segment, the other rows and the other fields are the same bytes.
        assert _read(path) == _converted(before[name])
        user, paused, folder, plain = session_store.read_file(path).chat_history
        assert paused["turnSettings"] == {
            "model": "opus5.5",
            "effort_level": "max",
            "ultracode": True,
        }
        assert folder["turnSettings"] == {
            "model": "sonnet5.5",
            "effort_level": "high",
            "ultracode": False,
        }
        assert "turnSettings" not in user and "turnSettings" not in plain
        assert [user, plain] == [_rows(name)[0], _rows(name)[3]]


def test_a_stored_workflow_preview_card_keeps_its_level(old_install):
    assert runner.run_migrations() == 1

    for path in old_install.files.values():
        paused = session_store.read_file(path).chat_history[1]
        # The row was converted, its card was not.
        assert paused["turnSettings"]["ultracode"] is True
        assert paused["toolUse"] == [_CARD]
    for name in old_install.files:
        stored = session_versions.stored_rows(session_versions.read_sidecar(name))
        assert stored[1]["toolUse"] == [_CARD]


def test_put_away_versions_and_an_unfinished_operation_are_converted(old_install):
    paths = [*old_install.versions.values(), *old_install.journals.values()]
    before = {path: _read(path) for path in paths}

    assert runner.run_migrations() == 1

    for path in paths:
        assert _read(path) == _converted(before[path])
    for name in old_install.files:
        table = session_versions.read_sidecar(name)
        _user, paused, folder, plain = session_versions.stored_rows(table)
        assert (paused["turnSettings"]["effort_level"], paused["turnSettings"]["ultracode"]) == (
            "max",
            True,
        )
        assert folder["turnSettings"]["ultracode"] is False
        assert "turnSettings" not in plain
        # The table around the rows is as it was.
        old_fork = _versions(name)["forks"][session_versions.ROOT]
        fork = table["forks"][session_versions.ROOT]
        assert (fork["order"], fork["selected"]) == (old_fork["order"], old_fork["selected"])
        (tail,) = fork["tails"].values()
        assert (tail["writes"], tail["kept"]) == ([3, 4], [2])
    for path in old_install.journals.values():
        journal = json.loads(_read(path))
        assert (journal["rev"], journal["undo"], journal["redo"]) == (3, [4], [])
        assert all(
            "ultracode" in row["turnSettings"]
            for row in session_versions.stored_rows(journal["sidecar"])
            if "turnSettings" in row
        )


def test_a_second_run_writes_nothing(old_install):
    assert runner.run_migrations() == 1
    files = _snapshot(old_install.user, old_install.data)
    runs = _runs(old_install.db)
    assert files

    assert _run_again() == 1

    assert _snapshot(old_install.user, old_install.data) == files
    assert _runs(old_install.db) == runs


def test_a_file_that_cannot_be_read_is_left_and_the_rest_is_converted(old_install):
    old_install.config.write_text('{"effort_level": "ultracode",')
    bad_session = os.path.join(session_paths.sessions_root(), "s-bad.jsonl")
    with open(bad_session, "w", encoding="utf-8") as f:
        f.write('not a session line, "turnSettings": {"effort_level": "ultracode"}\n')
    bad_versions = old_install.versions["s-loose"]
    with open(bad_versions, "w", encoding="utf-8") as f:
        f.write('{"forks": {"turnSettings": ')
    broken = _snapshot(old_install.user) | {
        path: _snapshot(os.path.dirname(path))[path] for path in (bad_session, bad_versions)
    }
    good_before = _read(old_install.files["s-proj"])

    assert runner.run_migrations() == 1

    after = _snapshot(old_install.user, old_install.data)
    assert {path: after[path] for path in broken} == broken
    assert _read(old_install.files["s-proj"]) == _converted(good_before)
    assert _runs(old_install.db)["wf-parent"]["effort_label"] == "max"


def test_a_file_that_cannot_be_written_back_does_not_stop_the_app(old_install):
    """A row with half of a surrogate pair is valid JSON to read and cannot
    be written as UTF-8. The file is left as it is, the migration ends, and
    the other files are converted: a start of the app never fails on it."""
    odd = os.path.join(session_paths.sessions_root(), "s-odd.jsonl")
    lines = _read(old_install.files["s-loose"]).splitlines()
    at = next(i for i, line in enumerate(lines) if '"turnSettings"' in line)
    row = json.loads(lines[at])
    row["message"]["content"] = "half \ud83d"
    lines[at] = json.dumps(row)  # ensure_ascii writes the escape, not the code point
    with open(odd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    odd_before = _read(odd)
    good_before = _read(old_install.files["s-proj"])

    assert runner.run_migrations() == 1

    assert _read(odd) == odd_before
    assert _read(old_install.files["s-proj"]) == _converted(good_before)
