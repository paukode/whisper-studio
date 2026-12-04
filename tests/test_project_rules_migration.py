"""Migration 029: a project's WHISPER.md and rules move into the folder of
the project, and the file tools reach WHISPER.md there."""

import importlib
import os
import sqlite3

from server.infrastructure import session_paths
from server.prompts.rules import global_profile_path, project_profile_path, rules_root
from server.workspace.paths import _ws_path_allowed

m029 = importlib.import_module("server.migrations.029_project_rules_to_project_folders")


def _conn():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, workspace_path TEXT)")
    return conn


def test_project_files_move_and_global_files_stay(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    ws = tmp_path / "app"
    ws.mkdir()
    slug = session_paths.project_name(str(ws))
    old = os.path.join(rules_root(), slug)
    os.makedirs(old)
    os.makedirs(os.path.join(rules_root(), "global"))
    for folder, name, text in (
        (old, "WHISPER.md", "A planner app.\n"),
        (old, "rules.md", "- Use uv\n"),
        (old, "testing.md", "- Run pytest first\n"),
        (os.path.join(rules_root(), "global"), "rules.md", "- British English\n"),
    ):
        with open(os.path.join(folder, name), "w") as f:
            f.write(text)
    conn = _conn()
    conn.execute("INSERT INTO sessions VALUES ('s', ?)", (str(ws),))

    m029.migrate(conn)
    m029.migrate(conn)  # a second run changes nothing

    project = session_paths.project_dir(str(ws))
    assert open(os.path.join(project, "WHISPER.md")).read() == "A planner app.\n"
    assert sorted(os.listdir(os.path.join(project, "rules"))) == ["rules.md", "testing.md"]
    assert os.path.isfile(os.path.join(project, "project.json"))
    assert not os.path.exists(old)
    assert os.listdir(os.path.join(rules_root(), "global")) == ["rules.md"]


def test_the_file_tools_reach_the_whisper_md_files_and_no_rules_file(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    ws = tmp_path / "app"
    ws.mkdir()
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(ws))
    assert _ws_path_allowed(project_profile_path(str(ws)), str(ws), "s1")
    assert _ws_path_allowed(global_profile_path(), str(ws), "s1")
    rules = os.path.join(session_paths.project_rules_dir(str(ws)), "rules.md")
    assert not _ws_path_allowed(rules, str(ws), "s1"), "a rule is written with Remember only"
    # A project's own files are no part of the area of the sessions.
    assert not session_paths.in_session_storage(rules)
    assert not session_paths.in_session_storage(project_profile_path(str(ws)))
