"""Migration 031: every stored chat row gets an id, in every home."""

import importlib
import json
import os
import sqlite3

from server.infrastructure import session_paths, session_store

m031 = importlib.import_module("server.migrations.031_stamp_chat_row_ids")


def _write(path: str, rows: list) -> None:
    lines = [{"type": "session", "id": os.path.basename(path)[: -len(".jsonl")]}]
    lines += [{"type": "message", "message": r} for r in rows]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(json.dumps(line) for line in lines) + "\n")


def test_every_row_in_every_home_gets_an_id_once(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    ws = tmp_path / "app"
    ws.mkdir()
    loose = os.path.join(session_paths.sessions_root(), "s1.jsonl")
    in_project = os.path.join(session_paths.project_dir(str(ws)), "s2.jsonl")
    os.makedirs(os.path.dirname(loose), exist_ok=True)
    _write(loose, [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
    _write(in_project, [{"id": "keep", "role": "user", "content": "c"}, {"role": "cron_event"}])
    broken = os.path.join(session_paths.sessions_root(), "bad.jsonl")
    with open(broken, "w") as f:
        f.write("not json\n")

    m031.migrate(sqlite3.connect(":memory:"))
    first = {p: session_store.read_file(p).chat_history for p in (loose, in_project)}
    m031.migrate(sqlite3.connect(":memory:"))  # a second run changes nothing

    for path, rows in first.items():
        assert all(isinstance(r["id"], str) and r["id"] for r in rows)
        assert session_store.read_file(path).chat_history == rows
    ids = [r["id"] for rows in first.values() for r in rows]
    assert len(set(ids)) == len(ids)
    assert first[in_project][0]["id"] == "keep"
    assert open(broken).read() == "not json\n"
