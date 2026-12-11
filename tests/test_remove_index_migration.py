"""Migration 036 removes what the folder index left on disk, once.

Every path is under tmp dirs pinned through the app's own path helpers
(WHISPER_HOME, WHISPER_USER_DIR, WHISPER_DATA_DIR); the LaunchAgents folder
and launchctl are replaced, so nothing here reaches the real ones.
"""

from __future__ import annotations

import importlib
import inspect
import os
import plistlib
import sqlite3

import pytest

m036 = importlib.import_module("server.migrations.036_remove_index")
# The suite runs the runner's copy with its roots pinned (conftest); these
# tests pin their own roots and run the migration itself.
migrate = inspect.unwrap(m036.migrate)

LABEL = "com.whisperstudio.indexrefresh"
MODEL_DIRS = (
    "qwen3-embedding-0.6b",
    "qwen3-reranker-0.6b",
    "gliner-large-v2.5",
    "gliner2-large-v1",
)


@pytest.fixture
def roots(tmp_path, monkeypatch):
    home, user, data = tmp_path / "home", tmp_path / "user", tmp_path / "data"
    monkeypatch.setenv("WHISPER_HOME", str(home))
    monkeypatch.setenv("WHISPER_USER_DIR", str(user))
    monkeypatch.setenv("WHISPER_DATA_DIR", str(data))
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(m036, "LAUNCH_AGENTS_DIR", str(agents))
    monkeypatch.setattr(m036, "_launchctl", lambda *args: calls.append(args))
    return {"home": home, "user": user, "data": data, "agents": agents, "calls": calls}


def _write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _plist(roots, workdir) -> str:
    path = roots["agents"] / f"{LABEL}.plist"
    with open(path, "wb") as f:
        plistlib.dump({"Label": LABEL, "WorkingDirectory": str(workdir)}, f)
    return str(path)


def _db(tmp_path) -> sqlite3.Connection:
    conn = sqlite3.connect(tmp_path / "sessions.db")
    conn.execute("CREATE TABLE grounding (id TEXT PRIMARY KEY, session_id TEXT, created_at TEXT)")
    conn.execute("INSERT INTO grounding (id, session_id, created_at) VALUES ('g', 's', 'now')")
    return conn


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master").fetchall()}


def test_removes_the_index_data_models_and_agent(tmp_path, roots):
    storage, logs = roots["home"] / "storage", roots["home"] / "logs"
    _write(storage / "index" / "notes-1a2b3c4d" / "index.db")
    _write(storage / "index_pending_settings.json", "{}")
    _write(storage / ".server.pid", "123")
    _write(storage / "index_agent.log")
    _write(logs / "index_agent.log")
    _write(roots["data"] / "docs-index" / "docs.npy")
    for name in MODEL_DIRS:
        _write(roots["user"] / "models" / name / "model.safetensors")
    plist = _plist(roots, tmp_path / "gone-install")
    # What the index never owned stays.
    kept = [
        storage / "sessions.db",
        logs / "backend.log",
        roots["data"] / "tool-results" / "r.txt",
        roots["user"] / "models" / "whisper-large-v3" / "weights.npz",
    ]
    for path in kept:
        _write(path)
    conn = _db(tmp_path)

    migrate(conn)

    assert "grounding" not in _tables(conn)
    assert "idx_grounding_session" not in _tables(conn)
    for path in (
        storage / "index",
        storage / "index_pending_settings.json",
        storage / ".server.pid",
        storage / "index_agent.log",
        logs / "index_agent.log",
        roots["data"] / "docs-index",
        *(roots["user"] / "models" / name for name in MODEL_DIRS),
    ):
        assert not path.exists(), path
    assert all(path.exists() for path in kept)
    assert roots["calls"] == [("unload", plist)]
    assert not os.path.exists(plist)


def test_a_second_run_changes_nothing(tmp_path, roots):
    conn = _db(tmp_path)
    migrate(conn)
    migrate(conn)
    assert "grounding" not in _tables(conn)
    assert roots["calls"] == []


def test_no_agent_means_no_launchctl_call(tmp_path, roots):
    migrate(sqlite3.connect(tmp_path / "sessions.db"))
    assert roots["calls"] == []


def test_an_agent_of_another_install_that_still_has_the_index_stays(tmp_path, roots):
    other = tmp_path / "older-install"
    (other / "server" / "index").mkdir(parents=True)
    plist = _plist(roots, other)

    migrate(sqlite3.connect(tmp_path / "sessions.db"))

    assert os.path.exists(plist)
    assert roots["calls"] == []


def test_the_agent_of_this_install_goes(tmp_path, roots):
    from server.infrastructure.paths import repo_root

    plist = _plist(roots, repo_root())

    migrate(sqlite3.connect(tmp_path / "sessions.db"))

    assert not os.path.exists(plist)
    assert roots["calls"] == [("unload", plist)]


def test_an_unreadable_plist_goes(tmp_path, roots):
    plist = roots["agents"] / f"{LABEL}.plist"
    plist.write_text("not a plist")

    migrate(sqlite3.connect(tmp_path / "sessions.db"))

    assert not plist.exists()


def test_a_path_that_cannot_be_removed_does_not_stop_the_migration(tmp_path, roots, monkeypatch):
    _write(roots["home"] / "storage" / ".server.pid", "123")
    _write(roots["user"] / "models" / "gliner-large-v2.5" / "gliner_config.json")
    real_remove = os.remove

    def refuse_pid(path):
        if path.endswith(".server.pid"):
            raise PermissionError("denied")
        real_remove(path)

    monkeypatch.setattr(m036.os, "remove", refuse_pid)

    migrate(sqlite3.connect(tmp_path / "sessions.db"))

    assert (roots["home"] / "storage" / ".server.pid").exists()
    assert not (roots["user"] / "models" / "gliner-large-v2.5").exists()


def test_the_runner_applies_it(roots):
    # The suite's database is built by the app's own runner.
    from server.migrations import runner

    with sqlite3.connect(runner.DB_PATH) as conn:
        assert "grounding" not in _tables(conn)
        versions = {r[0] for r in conn.execute("SELECT version FROM schema_version")}
    assert m036.VERSION in versions


def test_index_cost_rows_become_unattributed(tmp_path, roots):
    conn = _db(tmp_path)
    conn.execute("CREATE TABLE session_costs (id INTEGER PRIMARY KEY, source TEXT)")
    for source in ("index", "query_rewrite", "chat"):
        conn.execute("INSERT INTO session_costs (source) VALUES (?)", (source,))
    migrate(conn)
    sources = [r[0] for r in conn.execute("SELECT source FROM session_costs ORDER BY id")]
    assert sources == ["unattributed", "unattributed", "chat"]
