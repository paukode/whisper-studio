"""A session is one .jsonl file in its home folder; the sessions table is an
index of the files (server/infrastructure/session_store.py, sessions.py)."""

import json
import os

import pytest

from server.infrastructure import session_paths, session_store, sessions
from server.infrastructure.session_store import Session

HISTORY = [
    {"role": "user", "content": "Wie geht's? äöü", "timestamp": "t1"},
    {"role": "assistant", "content": "", "toolUse": [{"toolId": "x", "type": "odd"}]},
]
SEGMENTS = [{"speaker": "A", "text": "hello", "start": 1.0, "type": "segment"}]


def _session(session_id="s1", **over) -> Session:
    fields = {
        "title": "Plan the trip",
        "custom_title": True,
        "created_at": "2026-01-01",
        "updated_at": "2026-01-02",
        "workspace_path": "/Users/me/app",
        "pinned": True,
        "speaker_names": {"A": "Ana"},
        "segments": list(SEGMENTS),
        "chat_history": list(HISTORY),
    }
    return Session(id=session_id, **{**fields, **over})


def test_a_session_reads_back_as_it_was_saved():
    saved = _session()
    path = session_store.save(saved)
    assert path == session_paths.session_file("s1") and path.endswith("s1.jsonl")
    assert session_store.load("s1") == saved


def test_the_file_is_one_json_object_for_each_line():
    session_store.save(_session())
    with open(session_paths.session_file("s1"), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f]
    assert [r["type"] for r in rows] == ["session", "segment", "message", "message"]
    assert rows[0]["id"] == "s1" and rows[0]["title"] == "Plan the trip"
    # A row keeps its own keys, a "type" of its own included.
    assert rows[1]["segment"] == SEGMENTS[0]
    assert rows[3]["message"] == HISTORY[1]


def test_a_session_that_is_not_stored_loads_as_none_and_makes_no_folder():
    assert session_store.load("never") is None
    assert session_paths.find_home("never") is None


@pytest.mark.parametrize(
    "text",
    ['{"type": "message", "message": {}}\n', "{not json\n", '{"type": "session", "id": 1}\n[1]\n'],
)
def test_a_file_that_is_no_session_raises_and_is_left_alone(text):
    path = session_paths.session_file("bad")
    with open(path, "w") as f:
        f.write(text)
    with pytest.raises(session_store.SessionFileError):
        session_store.load("bad")
    with open(path) as f:
        assert f.read() == text


def test_a_save_leaves_no_temporary_file():
    session_store.save(_session())
    session_store.save(_session(title="Again"))
    home = session_paths.find_home("s1")
    assert sorted(n for n in os.listdir(home) if n.startswith("s1")) == ["s1", "s1.jsonl"]


def test_delete_removes_the_file_and_the_folder():
    session_store.save(_session())
    session_paths.scratch_dir("s1")
    session_store.delete("s1")
    assert session_store.load("s1") is None
    assert session_paths.find_home("s1") is None


# ── the index ────────────────────────────────────────────────────────────────


def test_the_list_comes_from_the_index_and_the_session_from_its_file():
    sessions.store_session(_session())
    (row,) = [s for s in sessions.list_session_summaries() if s["id"] == "s1"]
    assert row == {
        "id": "s1",
        "title": "Plan the trip",
        "customTitle": True,
        "generatedTitle": False,
        "createdAt": "2026-01-01",
        "date": "2026-01-02",
        "segmentCount": 1,
        "chatCount": 2,
        "workspacePath": "/Users/me/app",
        "pinned": True,
        "archived": False,
    }
    with sessions._get_conn() as conn:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert columns.isdisjoint({"chat_history", "segments", "speaker_names", "goal", "goal_state"})
    assert sessions.load_session("s1").chat_history == HISTORY


def test_a_client_save_that_changes_nothing_writes_nothing():
    args = {
        "title": "T",
        "custom_title": False,
        "generated_title": False,
        "created_at": "c",
        "segments": [],
        "chat_history_frontend": [{"role": "user", "content": "hi"}],
        "speaker_names": {},
    }
    sessions._upsert_session("s2", updated_at="first", **args)
    path = session_paths.session_file("s2")
    stamp = os.stat(path).st_mtime_ns
    sessions._upsert_session("s2", updated_at="second", **args)
    assert os.stat(path).st_mtime_ns == stamp
    assert sessions.load_session("s2").updated_at == "first"
    sessions._upsert_session("s2", updated_at="third", **{**args, "title": "New"})
    assert sessions.load_session("s2").updated_at == "third"


def test_a_client_save_keeps_what_the_server_owns():
    sessions.store_session(_session("s3", archived=True))
    sessions._upsert_session(
        "s3",
        title="Renamed",
        custom_title=True,
        generated_title=False,
        created_at="ignored",
        updated_at="2026-02-01",
        segments=[],
        chat_history_frontend=[],
        speaker_names={},
    )
    stored = sessions.load_session("s3")
    assert stored.title == "Renamed"
    # A save of the stored revision takes no user or assistant row out: the
    # window that sent it never held them (tests/test_session_save_windows.py).
    assert [m["content"] for m in stored.chat_history] == [m["content"] for m in HISTORY]
    assert stored.workspace_path == "/Users/me/app" and stored.pinned and stored.archived
    assert stored.created_at == "2026-01-01"


def test_the_workspace_of_a_turn_is_recorded_and_the_home_stays(tmp_path):
    sessions.store_session(_session("s4", workspace_path=""))
    home = session_paths.find_home("s4")
    sessions.record_session_workspace("s4", str(tmp_path))
    assert sessions.load_session("s4").workspace_path == str(tmp_path)
    assert session_paths.find_home("s4") == home
    # An id with no stored session records nothing and stores nothing.
    sessions.record_session_workspace("nobody", str(tmp_path))
    assert sessions.load_session("nobody") is None


def test_deleting_a_session_removes_its_file_its_folder_and_its_row():
    sessions.store_session(_session("s5"))
    session_paths.subagents_dir("s5")
    sessions._delete_session_sync("s5")
    assert sessions.load_session("s5") is None
    assert session_paths.find_home("s5") is None
    assert "s5" not in {s["id"] for s in sessions.list_session_summaries()}
