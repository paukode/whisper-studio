"""Migration 028: the sessions, their folders and memory move to files in
project folders (server/infrastructure/storage_migration.py). Every profile
here is made up in a temporary folder."""

import json
import os
import sqlite3

import pytest

from server.infrastructure import session_paths, session_store, sessions, storage_migration
from server.memory import memdir

FACT = "---\nname: {name}\ndescription: A fact\ntype: user\n---\nBody of {name}.\n"


@pytest.fixture
def old(tmp_path, monkeypatch):
    """A profile in the layout before the migration: the database with the
    old sessions table, and the old folders. Returns its paths."""
    data, home, user = tmp_path / "data", tmp_path / "home", tmp_path / "user"
    for folder in (data, home / "storage", user):
        folder.mkdir(parents=True)
    monkeypatch.setenv("WHISPER_DATA_DIR", str(data))
    monkeypatch.setenv("WHISPER_HOME", str(home))
    monkeypatch.setenv("WHISPER_USER_DIR", str(user))
    monkeypatch.setattr(
        "server.infrastructure.config.USER_CONFIG_PATH", str(user / "config.user.json")
    )
    monkeypatch.setattr(session_paths, "_connected_workspace", lambda: None)
    workspace = tmp_path / "work" / "app"
    workspace.mkdir(parents=True)
    db = str(home / "storage" / "sessions.db")
    monkeypatch.setattr(sessions, "DB_PATH", db)
    monkeypatch.setattr(sessions, "STORAGE_DIR", str(home / "storage"))

    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT 'Untitled Session',"
        " custom_title INTEGER NOT NULL DEFAULT 0, generated_title INTEGER NOT NULL DEFAULT 0,"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, segments TEXT NOT NULL DEFAULT '[]',"
        " chat_history TEXT NOT NULL DEFAULT '[]', speaker_names TEXT NOT NULL DEFAULT '{}',"
        " workspace_path TEXT DEFAULT '', pinned INTEGER DEFAULT 0, archived INTEGER DEFAULT 0,"
        " goal TEXT DEFAULT '', goal_state TEXT DEFAULT '{}')"
    )
    conn.execute(
        "CREATE TABLE tasks (id TEXT NOT NULL, session_id TEXT NOT NULL, subject TEXT NOT NULL,"
        " description TEXT DEFAULT '', status TEXT DEFAULT 'pending', created_at REAL,"
        " updated_at REAL, PRIMARY KEY (id, session_id))"
    )
    conn.execute(
        "CREATE TABLE agent_tasks (task_id TEXT PRIMARY KEY, kind TEXT NOT NULL, session_id TEXT,"
        " title TEXT NOT NULL, command TEXT, status TEXT NOT NULL, exit_code INTEGER, pid INTEGER,"
        " output_path TEXT, result_text TEXT, meta TEXT, owner_pid INTEGER NOT NULL,"
        " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, finished_at TEXT)"
    )
    scratch = data / "scratch" / "in-project"
    saved = data / "tool-results" / "in-project"
    history = [
        {"role": "user", "content": "check the page"},
        {
            "role": "assistant",
            "content": f"The script is at {scratch}/probe.py",
            "toolUse": [
                {
                    "toolId": "t1",
                    "toolName": "Browser.screenshot",
                    "input": {"session_name": "web"},
                    "result": "Screenshot of 'web'",
                    "previewImage": {"media_type": "image/jpeg", "data": "AAAA"},
                },
                {
                    "toolId": "t2",
                    "toolName": "Bash",
                    "result": f"[Output too large: saved to {saved}/t2.txt]",
                },
            ],
            "traces": [{"id": "t1", "name": "Browser.screenshot"}, {"id": "t2", "name": "Bash"}],
        },
    ]
    rows = [
        (
            "in-project",
            "Fix the parser",
            json.dumps(history),
            str(workspace),
            "ship it",
            '{"active": true}',
        ),
        ("no-workspace", "A quick question", '[{"role": "user", "content": "hi"}]', "", "", "{}"),
        ("corrupt", "Broken row", "{not json", "", "", "{}"),
    ]
    for session_id, title, chat, ws, goal, state in rows:
        conn.execute(
            "INSERT INTO sessions (id, title, created_at, updated_at, segments, chat_history,"
            " workspace_path, pinned, goal, goal_state) VALUES (?, ?, 'c', 'u', ?, ?, ?, ?, ?, ?)",
            (session_id, title, '[{"text": "spoken"}]', chat, ws, int(bool(ws)), goal, state),
        )
    conn.executemany(
        "INSERT INTO tasks (id, session_id, subject, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("a", "in-project", "Read the file", "completed", 1.0, 1.0),
            ("b", "in-project", "Edit it", "in_progress", 2.0, 2.0),
            ("c", "in-project", "Dropped", "deleted", 3.0, 3.0),
        ],
    )
    journal = home / "storage" / "agents" / "in-project" / "agent-1"
    journal.mkdir(parents=True)
    (journal / "events.jsonl").write_text("{}\n")
    conn.execute(
        "INSERT INTO agent_tasks (task_id, kind, title, status, output_path, owner_pid, created_at,"
        " updated_at) VALUES ('agent-1', 'agent', 't', 'completed', ?, 1, 'c', 'u')",
        (str(journal / "events.jsonl"),),
    )
    conn.commit()
    conn.close()

    scratch.mkdir(parents=True)
    (scratch / "probe.py").write_text("print(1)\n")
    (data / "scratch" / "_staging" / "x").mkdir(parents=True)
    (data / "scratch" / "gone-session").mkdir()
    (data / "scratch" / "gone-session" / "old.txt").write_text("kept\n")
    saved.mkdir(parents=True)
    (saved / "t2.txt").write_text("big output\n")
    (data / "tool_results").mkdir()
    (data / "tool_results" / "in-project.jsonl").write_text('{"id": "t2", "text": "whole"}\n')
    (data / "request_snapshots" / "no-workspace").mkdir(parents=True)
    (data / "request_snapshots" / "no-workspace" / "r0.json.gz").write_text("x")
    (data / "session_memory").mkdir()
    (data / "session_memory" / "in-project.md").write_text("notes\n")

    slug = session_paths.project_name(str(workspace))
    (data / "memory" / slug).mkdir(parents=True)
    (data / "memory" / slug / "deadline.md").write_text(FACT.format(name="Deadline"))
    (data / "memory" / slug / "MEMORY.md").write_text("# Memory index\n\n- [project] old line\n")
    (data / "memory" / slug / ".dream_meta.json").write_text("{}")
    (data / "global_memory").mkdir()
    (data / "global_memory" / "style.md").write_text(FACT.format(name="Style"))
    (data / "global_memory" / ".cursor.json").write_text("{}")
    (user / "config.user.json").write_text(json.dumps({"feature_flags": {"auto_memory": False}}))
    return {"data": data, "home": home, "user": user, "db": db, "workspace": str(workspace)}


def _migrate(db: str) -> None:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        storage_migration.run(conn, db)
        conn.commit()
    finally:
        conn.close()


def test_every_session_becomes_a_file_in_its_home(old):
    _migrate(old["db"])
    project = session_paths.project_dir(old["workspace"])
    assert session_paths.find_home("in-project") == project
    assert session_paths.find_home("no-workspace") == str(old["data"] / "sessions")
    stored = session_store.load("in-project")
    assert stored.title == "Fix the parser" and stored.pinned and stored.workspace_path
    assert stored.segments == [{"text": "spoken"}]
    assert [m["role"] for m in stored.chat_history] == ["user", "assistant"]
    with open(os.path.join(project, "project.json")) as f:
        assert json.load(f) == {"path": os.path.realpath(old["workspace"])}


def test_stored_tool_rows_get_the_shapes_the_app_reads_now(old):
    _migrate(old["db"])
    shot, command = session_store.load("in-project").chat_history[1]["toolUse"]
    assert shot["toolName"] == "Browser"
    assert shot["input"] == {"session_name": "web", "actions": [{"action": "screenshot"}]}
    assert shot["previewImages"] == [
        {"media_type": "image/jpeg", "data": "AAAA", "caption": "Screenshot of 'web'"}
    ]
    assert "previewImage" not in shot
    assert command["toolName"] == "Bash"
    traces = session_store.load("in-project").chat_history[1]["traces"]
    assert [t["name"] for t in traces] == ["Browser", "Bash"]


def test_the_folders_of_a_session_move_and_its_transcript_names_the_new_paths(old):
    _migrate(old["db"])
    folder = session_paths.session_dir("in-project")
    assert open(os.path.join(folder, "scratch", "probe.py")).read() == "print(1)\n"
    assert open(os.path.join(folder, "tool-results", "t2.txt")).read() == "big output\n"
    assert os.path.isfile(os.path.join(folder, "tool-results", "kept.jsonl"))
    assert os.path.isfile(os.path.join(folder, "subagents", "agent-1", "events.jsonl"))
    assert open(os.path.join(folder, "session-notes.md")).read() == "notes\n"
    snapshots = session_paths.existing("no-workspace", session_paths.REQUESTS)
    assert os.listdir(snapshots) == ["r0.json.gz"]
    reply = session_store.load("in-project").chat_history[1]
    assert f"{folder}/scratch/probe.py" in reply["content"]
    assert f"{folder}/tool-results/t2.txt" in reply["toolUse"][1]["result"]
    # The old folders are gone; a folder of an id that is no session is kept.
    for gone in ("scratch", "tool-results", "tool_results", "request_snapshots", "session_memory"):
        assert not (old["data"] / gone).exists(), gone
    assert not (old["home"] / "storage" / "agents").exists()
    assert (
        old["data"] / "sessions" / "gone-session" / "scratch" / "old.txt"
    ).read_text() == "kept\n"
    assert (old["data"] / "staging" / "x").is_dir()


def test_what_the_finder_and_an_empty_memory_folder_left_is_cleaned_up(old):
    (old["data"] / "scratch" / ".DS_Store").write_text("x")
    (old["data"] / "memory" / "never-used-00000000").mkdir()
    _migrate(old["db"])
    assert not (old["data"] / "scratch").exists()
    assert not (old["data"] / "projects" / "never-used-00000000").exists()


def test_the_goal_and_the_task_list_go_to_the_session_folder(old):
    from server import tasks_tracker
    from server.goals import store

    _migrate(old["db"])
    goal = store.get_goal("in-project")
    assert goal["goal"] == "ship it" and goal["state"]["active"] is True
    assert store.get_goal("no-workspace")["goal"] == ""
    tasks_tracker._task_store.pop("in-project", None)
    assert [
        (t["id"], t["subject"], t["status"]) for t in tasks_tracker.get_session_tasks("in-project")
    ] == [
        ("1", "Read the file", "completed"),
        ("2", "Edit it", "in_progress"),
    ]


def test_the_journal_path_of_an_agent_task_follows_the_move(old):
    _migrate(old["db"])
    conn = sqlite3.connect(old["db"])
    (path,) = conn.execute("SELECT output_path FROM agent_tasks").fetchone()
    conn.close()
    assert path == os.path.join(
        session_paths.session_dir("in-project"), "subagents", "agent-1", "events.jsonl"
    )
    assert os.path.isfile(path)


def test_memory_moves_and_each_folder_gets_its_index(old):
    _migrate(old["db"])
    global_dir = memdir.get_global_memory_dir()
    project_dir = memdir.get_memory_dir(old["workspace"])
    assert global_dir == str(old["data"] / "memory")
    assert sorted(os.listdir(global_dir)) == ["MEMORY.md", "style.md"]
    assert sorted(os.listdir(project_dir)) == ["MEMORY.md", "deadline.md"]
    assert "- [Style](style.md): A fact" in open(os.path.join(global_dir, "MEMORY.md")).read()
    index = open(os.path.join(project_dir, "MEMORY.md")).read()
    assert "- [Deadline](deadline.md): A fact" in index and "old line" not in index
    assert not (old["data"] / "global_memory").exists()


def test_a_user_who_had_memory_off_keeps_it_off(old):
    _migrate(old["db"])
    with open(old["user"] / "config.user.json") as f:
        assert json.load(f)["memory"] is False


def test_the_database_is_backed_up_and_becomes_an_index(old):
    _migrate(old["db"])
    backup = os.path.join(os.path.dirname(old["db"]), storage_migration.BACKUP)
    kept = sqlite3.connect(backup)
    assert kept.execute("SELECT COUNT(*) FROM sessions WHERE chat_history != ''").fetchone()[0] == 3
    kept.close()
    conn = sqlite3.connect(old["db"])
    columns = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert columns.isdisjoint(storage_migration.OLD_SESSION_COLUMNS)
    assert {"segment_count", "chat_count"} <= columns and "tasks" not in tables
    rows = {s["id"]: s for s in sessions.list_session_summaries()}
    assert set(rows) == {"in-project", "no-workspace", "corrupt"}
    assert rows["in-project"]["chatCount"] == 2 and rows["in-project"]["pinned"] is True
    with open(storage_migration.marker_path()) as f:
        assert json.load(f)["sessions_written"] == 3


def test_the_database_file_shrinks_once_the_transcripts_are_out(old):
    conn = sqlite3.connect(old["db"])
    conn.execute(
        "UPDATE sessions SET chat_history = ? WHERE id = 'no-workspace'", ("x" * 2_000_000,)
    )
    conn.commit()
    conn.close()
    before = os.path.getsize(old["db"])
    _migrate(old["db"])
    assert storage_migration.compact_database(old["db"]) is True
    assert os.path.getsize(old["db"]) < before / 2
    assert storage_migration.compact_database(old["db"]) is False


def test_a_row_that_is_not_json_keeps_its_text_next_to_the_session(old):
    _migrate(old["db"])
    assert session_store.load("corrupt").chat_history == []
    kept = os.path.join(session_paths.session_dir("corrupt"), storage_migration.UNREADABLE)
    with open(kept) as f:
        assert json.load(f) == {"chat_history": "{not json"}


def test_a_run_that_fails_writes_no_marker_and_the_next_run_finishes(old, monkeypatch):
    def broken(conn):
        raise OSError("disk full")

    monkeypatch.setattr(storage_migration, "move_memory", broken)
    with pytest.raises(OSError):
        _migrate(old["db"])
    assert not os.path.exists(storage_migration.marker_path())
    conn = sqlite3.connect(old["db"])
    assert "chat_history" in {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    conn.close()

    monkeypatch.undo()
    monkeypatch.setenv("WHISPER_DATA_DIR", str(old["data"]))
    monkeypatch.setenv("WHISPER_HOME", str(old["home"]))
    monkeypatch.setenv("WHISPER_USER_DIR", str(old["user"]))
    monkeypatch.setattr(sessions, "DB_PATH", old["db"])
    monkeypatch.setattr(
        "server.infrastructure.config.USER_CONFIG_PATH", str(old["user"] / "config.user.json")
    )
    _migrate(old["db"])
    assert os.path.exists(storage_migration.marker_path())
    assert session_store.load("in-project").title == "Fix the parser"
    assert sorted(os.listdir(memdir.get_global_memory_dir())) == ["MEMORY.md", "style.md"]


def test_a_second_run_changes_nothing(old):
    _migrate(old["db"])
    path = session_paths.session_file("in-project")
    stamp = os.stat(path).st_mtime_ns
    marker = open(storage_migration.marker_path()).read()
    _migrate(old["db"])
    assert os.stat(path).st_mtime_ns == stamp
    assert open(storage_migration.marker_path()).read() == marker
    assert len(sessions.list_session_summaries()) == 3


def test_a_new_install_has_nothing_to_move(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    db = str(tmp_path / "sessions.db")
    monkeypatch.setattr(sessions, "DB_PATH", db)
    monkeypatch.setattr(sessions, "STORAGE_DIR", str(tmp_path))
    sessions._ensure_db()
    _migrate(db)
    assert not os.path.exists(os.path.join(str(tmp_path), storage_migration.BACKUP))
    assert os.path.exists(storage_migration.marker_path())
    assert sessions.list_session_summaries() == []
