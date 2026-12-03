"""Where a project and a session keep their files
(server/infrastructure/session_paths.py)."""

import json
import os

import pytest

from server.infrastructure import session_paths as sp


@pytest.fixture
def data(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("WHISPER_DATA_DIR", str(root))
    monkeypatch.setattr(sp, "_connected_workspace", lambda: None)
    return root


def _workspace(tmp_path, name="app", parent="a"):
    ws = tmp_path / parent / name
    ws.mkdir(parents=True)
    return str(ws)


def test_a_project_folder_is_the_folder_name_and_8_characters_of_the_path(data, tmp_path):
    ws = _workspace(tmp_path)
    name = sp.project_name(ws)
    head, _, tail = name.rpartition("-")
    assert head == "app" and len(tail) == 8 and tail.isalnum()
    assert sp.project_dir(ws) == str(data / "projects" / name)
    with open(data / "projects" / name / "project.json") as f:
        assert json.load(f) == {"path": os.path.realpath(ws)}
    assert sp.project_workspace(sp.project_dir(ws)) == os.path.realpath(ws)


def test_two_workspaces_with_one_folder_name_get_two_projects(data, tmp_path):
    first, second = _workspace(tmp_path, parent="a"), _workspace(tmp_path, parent="b")
    assert sp.project_name(first) != sp.project_name(second)
    assert sp.project_name(first) == sp.project_name(first + os.sep)


def test_a_session_with_no_workspace_lives_under_sessions(data):
    assert sp.session_file("s1") == str(data / "sessions" / "s1.jsonl")
    assert sp.scratch_dir("s1") == str(data / "sessions" / "s1" / "scratch")
    assert sp.subagents_dir("s1") == str(data / "sessions" / "s1" / "subagents")
    assert sp.tool_results_dir("s1") == str(data / "sessions" / "s1" / "tool-results")
    assert sp.requests_dir("s1") == str(data / "sessions" / "s1" / "requests")


def test_a_session_lives_in_the_project_of_its_first_workspace(data, tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    monkeypatch.setattr(sp, "_connected_workspace", lambda: ws)
    project = sp.project_dir(ws)
    assert sp.session_file("s1") == os.path.join(project, "s1.jsonl")
    assert sp.scratch_dir("s1") == os.path.join(project, "s1", "scratch")


def test_a_later_workspace_does_not_move_the_session(data, tmp_path, monkeypatch):
    first = _workspace(tmp_path, parent="a")
    second = _workspace(tmp_path, parent="b")
    monkeypatch.setattr(sp, "_connected_workspace", lambda: first)
    home = sp.home_of("s1")
    monkeypatch.setattr(sp, "_connected_workspace", lambda: second)
    assert sp.home_of("s1") == home == sp.project_dir(first)
    assert sp.home_of("s1", second) == home
    monkeypatch.setattr(sp, "_connected_workspace", lambda: None)
    assert sp.home_of("s1") == home


def test_the_home_is_read_from_the_disk(data, tmp_path, monkeypatch):
    ws = _workspace(tmp_path)
    home = sp.home_of("s1", ws)
    sp._homes.clear()
    assert sp.find_home("s1") == home
    assert sp.find_home("never") is None
    assert not (data / "sessions" / "never").exists()


def test_a_reader_makes_no_folder(data):
    assert sp.existing("s1", sp.SCRATCH) is None
    assert not (data / "sessions").exists()
    made = sp.scratch_dir("s1")
    assert sp.existing("s1", sp.SCRATCH) == made


@pytest.mark.parametrize(
    ("given", "name"),
    [
        ("a/b", "a_b"),
        ("../x", "_.._x"),
        ("", "no-session"),
        (None, "no-session"),
        ("..", "no-session"),
    ],
)
def test_a_session_id_is_one_folder_name(data, given, name):
    assert sp.safe_id(given) == name
    assert os.path.dirname(sp.session_dir(given)) == str(data / "sessions")


def test_every_session_file_and_folder_is_found(data, tmp_path):
    ws = _workspace(tmp_path)
    for sid, where in (("s1", None), ("s2", ws)):
        sp.home_of(sid, where)
        with open(sp.session_file(sid), "w") as f:
            f.write("{}\n")
        sp.subagents_dir(sid)
    assert sorted(name for name, _path in sp.session_files()) == ["s1", "s2"]
    assert len(list(sp.session_folders(sp.SUBAGENTS))) == 2
    assert list(sp.session_folders(sp.SCRATCH)) == []


def test_a_path_inside_a_session_folder_is_named(data, tmp_path):
    ws = _workspace(tmp_path)
    assert sp.session_area(os.path.join(sp.scratch_dir("s1"), "a.py")) == ("s1", "scratch")
    sp.home_of("s2", ws)
    assert sp.session_area(os.path.join(sp.subagents_dir("s2"), "x")) == ("s2", "subagents")
    assert sp.session_area(sp.session_dir("s2")) == ("s2", "")
    # A session's file, a memory folder and a path outside are no session folder.
    assert sp.session_area(sp.session_file("s2")) is None
    assert sp.session_area(os.path.join(sp.project_memory_dir(ws), "fact.md")) is None
    assert sp.session_area(os.path.join(sp.global_memory_dir(), "fact.md")) is None
    assert sp.session_area(str(tmp_path / "elsewhere.txt")) is None


def test_the_session_storage_holds_everything_but_memory(data, tmp_path):
    ws = _workspace(tmp_path)
    sp.home_of("s1", ws)
    project = sp.project_dir(ws)
    for inside in (
        str(data / "sessions"),
        str(data / "projects"),
        project,
        sp.session_file("s1"),
        os.path.join(sp.tool_results_dir("s1"), "big.txt"),
    ):
        assert sp.in_session_storage(inside), inside
    for outside in (
        sp.global_memory_dir(),
        os.path.join(sp.project_memory_dir(ws), "fact.md"),
        str(data),
        str(tmp_path / "elsewhere.txt"),
    ):
        assert not sp.in_session_storage(outside), outside


def test_forget_removes_the_file_and_the_folder_of_one_session(data):
    for sid in ("s1", "s2"):
        with open(sp.session_file(sid), "w") as f:
            f.write("{}\n")
        sp.scratch_dir(sid)
    sp.forget("s1")
    assert sp.find_home("s1") is None
    assert not (data / "sessions" / "s1").exists()
    assert not (data / "sessions" / "s1.jsonl").exists()
    assert (data / "sessions" / "s2.jsonl").exists() and (data / "sessions" / "s2").is_dir()
    sp.forget("s1")  # nothing left: no error


def test_memory_folders_are_the_global_one_and_one_for_each_project(data, tmp_path):
    ws = _workspace(tmp_path)
    assert sp.global_memory_dir() == str(data / "memory")
    assert sp.project_memory_dir(ws) == os.path.join(sp.project_dir(ws), "memory")
    assert sp.memory_dirs() == []
    os.makedirs(sp.global_memory_dir())
    os.makedirs(sp.project_memory_dir(ws))
    assert sp.memory_dirs() == [sp.global_memory_dir(), sp.project_memory_dir(ws)]
