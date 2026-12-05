"""Memory is plain files: a global folder and one folder for each project.
The assistant writes them with the ordinary file tools, the memory switch
puts the instructions and the indexes in the prompt, and a write that holds a
secret is refused (server/memory/memdir.py)."""

import asyncio
import os

import pytest

from server.approval.executors import _do_delete, _do_write
from server.infrastructure import session_paths
from server.memory import memdir
from server.prompts import PromptLayer, build_system_prompt_split, build_turn_state, get_registry
from server.security.permissions import (
    MODE_DEFAULT,
    MODE_DONT_ASK,
    MODE_PLAN,
    resolve_static_decision,
)
from server.tool_executor import plan_mode_blocks
from server.workspace.paths import _ws_path_allowed

FACT = """---
name: Release notes style
description: Bold-lead bullets, two sections only
type: feedback
---
Write release notes as bold-lead bullets.
"""


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A connected workspace and an empty data root."""
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path / "data"))
    folder = tmp_path / "app"
    folder.mkdir()
    for target in (
        "server.workspace.state.get_workspace_path",
        "server.workspace.get_workspace_path",
    ):
        monkeypatch.setattr(target, lambda: str(folder))
    return str(folder)


def _memory(monkeypatch, on: bool) -> None:
    monkeypatch.setattr("server.infrastructure.config.load_config", lambda: {"memory": on})


def _put(folder: str, name: str, text: str = FACT) -> str:
    path = os.path.join(folder, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


# ── the folders ──────────────────────────────────────────────────────────────


def test_global_memory_and_project_memory_are_two_folders(ws, tmp_path):
    assert memdir.get_global_memory_dir() == str(tmp_path / "data" / "memory")
    project = memdir.get_memory_dir(ws)
    assert project == os.path.join(session_paths.project_dir(ws), "memory")
    assert memdir.tiers(ws) == [("global", memdir.get_global_memory_dir()), ("project", project)]
    assert memdir.tiers(None) == [("global", memdir.get_global_memory_dir())]


def test_the_memory_of_another_project_is_not_this_turns_memory(ws, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    theirs = os.path.join(memdir.get_memory_dir(str(other)), "fact.md")
    assert memdir.in_any_memory_dir(theirs)
    assert not memdir.in_turn_memory(theirs)
    assert memdir.in_turn_memory(os.path.join(memdir.get_memory_dir(ws), "fact.md"))
    assert memdir.in_turn_memory(os.path.join(memdir.get_global_memory_dir(), "fact.md"))


# ── the switch ───────────────────────────────────────────────────────────────


def test_the_switch_puts_the_instructions_and_the_indexes_in_the_prompt(ws, monkeypatch):
    _put(memdir.get_global_memory_dir(), "MEMORY.md", "- [Style](style.md): bold bullets\n")
    _memory(monkeypatch, True)
    static_on, dynamic_on = build_system_prompt_split(ws_path=ws, session_id="s")
    index = memdir.index_context(ws)
    state = build_turn_state(ws_path=ws, session_id="s", memory_context=index)
    assert "# Memory" in dynamic_on and memdir.get_global_memory_dir() in dynamic_on
    assert "- [Style](style.md): bold bullets" in state
    assert "(no facts saved yet)" in state, "the empty project folder is named too"

    _memory(monkeypatch, False)
    static_off, dynamic_off = build_system_prompt_split(ws_path=ws, session_id="s")
    assert memdir.index_context(ws) == ""
    assert "# Memory" not in static_off + dynamic_off
    # The switch never changes the cached part of the system prompt, and the
    # indexes are never system prompt text.
    assert static_on == static_off
    assert "bold bullets" not in static_on + dynamic_on


def test_the_instructions_are_switched_text_and_the_indexes_are_turn_state():
    sections = {s.name: s for s in get_registry().get_sections()}
    assert sections["memory_instructions"].layer == PromptLayer.DYNAMIC
    assert sections["memory_context"].layer == PromptLayer.TURN_STATE


def test_with_no_workspace_the_instructions_name_no_project_folder(ws, monkeypatch):
    _memory(monkeypatch, True)
    text = memdir.instructions(None)
    assert "Project memory: none" in text
    assert session_paths.projects_root() not in text


# ── the index ────────────────────────────────────────────────────────────────


def test_the_index_follows_the_fact_files_and_keeps_its_own_lines(ws):
    folder = memdir.get_global_memory_dir()
    _put(folder, "style.md")
    _put(folder, "MEMORY.md", "# Memory index\n\n- [Gone](gone.md): removed\n- [Mine](style.md)\n")
    _put(folder, "role.md", FACT.replace("Release notes style", "User role"))
    memdir.sync_index(folder)
    with open(os.path.join(folder, "MEMORY.md")) as f:
        lines = f.read().splitlines()
    assert "- [Mine](style.md)" in lines, "a line the assistant wrote stays as it is"
    assert not any("gone.md" in line for line in lines)
    assert "- [User role](role.md): Bold-lead bullets, two sections only" in lines

    os.remove(os.path.join(folder, "style.md"))
    os.remove(os.path.join(folder, "role.md"))
    memdir.sync_index(folder)
    assert not os.path.exists(os.path.join(folder, "MEMORY.md"))


# ── the file tools ───────────────────────────────────────────────────────────


def test_the_file_tools_reach_the_memory_folders(ws):
    for folder in (memdir.get_global_memory_dir(), memdir.get_memory_dir(ws)):
        assert _ws_path_allowed(os.path.join(folder, "fact.md"), ws, "s1")
    assert not _ws_path_allowed(os.path.join(session_paths.projects_root(), "x.md"), ws, "s1")


@pytest.mark.parametrize("mode", [MODE_DEFAULT, MODE_DONT_ASK, MODE_PLAN])
@pytest.mark.parametrize(
    ("tool", "category"), [("Write.create", "write"), ("DeleteFile", "delete")]
)
def test_a_write_or_a_delete_in_memory_needs_no_card(ws, mode, tool, category):
    path = os.path.join(memdir.get_global_memory_dir(), "fact.md")
    assert resolve_static_decision(tool, {"path": path}, category, {}, mode) == "allow"
    # A file in the workspace still follows the mode.
    assert resolve_static_decision(tool, {"path": "notes.md"}, category, {}, MODE_DEFAULT) == "ask"


def test_plan_mode_lets_the_file_tools_write_memory_and_nothing_else(ws):
    fact = os.path.join(memdir.get_memory_dir(ws), "fact.md")
    for tool in ("Write.create", "Write.replace", "Edit", "DeleteFile"):
        assert not plan_mode_blocks(tool, {"path": fact})
        assert plan_mode_blocks(tool, {"path": "notes.md"})
        assert plan_mode_blocks(tool, {"path": os.path.join(ws, "notes.md")})


def test_a_fact_file_is_written_and_deleted_by_the_ordinary_executors(ws):
    path = os.path.join(memdir.get_global_memory_dir(), "style.md")
    out = asyncio.run(_do_write({"path": path, "content": FACT, "session_id": "s1"}))
    assert out.ok, out.error
    with open(path) as f:
        assert f.read() == FACT
    assert asyncio.run(_do_delete({"path": path, "session_id": "s1"})).ok
    assert not os.path.exists(path)


def test_a_write_with_a_secret_is_refused_in_a_memory_folder_only(ws):
    # Built here, so no text of the shape of a token is stored in the repo.
    secret = FACT + "\ntoken: " + "ghp_" + "a1B2" * 9 + "\n"
    path = os.path.join(memdir.get_memory_dir(ws), "keys.md")
    out = asyncio.run(_do_write({"path": path, "content": secret, "session_id": "s1"}))
    assert not out.ok and "secret" in out.error
    assert not os.path.exists(path)
    in_workspace = asyncio.run(
        _do_write({"path": "notes.md", "content": secret, "session_id": "s1"})
    )
    assert in_workspace.ok, "the scan is for memory, not for the user's own files"
