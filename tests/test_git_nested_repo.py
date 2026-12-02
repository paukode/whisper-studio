"""Git in a workspace that is the parent of several projects.

In a field session the workspace was ~/experiment, with each project its
own repository inside it, and every git tool said only "Workspace is not a
git repository". The error now names the repositories inside the workspace
and how to work in one: git through the shell, with ``git -C <folder>``.
"""

from __future__ import annotations

import subprocess

import pytest

from server.git import executor as gx
from server.tool_surface import mention


def _repo(path) -> None:
    path.mkdir()
    run = lambda *a: subprocess.run(["git", *a], cwd=path, check=True, capture_output=True)  # noqa: E731
    run("init", "-q", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "t")
    (path / "a.txt").write_text("one\n")
    run("add", "a.txt")
    run("commit", "-q", "-m", "first")


@pytest.fixture
def parent(tmp_path, monkeypatch):
    _repo(tmp_path / "app")
    _repo(tmp_path / "site")
    (tmp_path / "notes").mkdir()
    monkeypatch.setattr(gx, "get_workspace_path", lambda: str(tmp_path))
    return tmp_path


def test_the_error_names_the_repositories_inside_the_workspace(parent):
    cwd, err = gx._get_git_cwd()
    assert cwd is None
    assert err.startswith("Workspace is not a git repository. Repositories inside it: app, site.")
    assert f"git -C <folder> through {mention('ws_run_command')}" in err


def test_a_folder_with_no_repository_inside_says_only_that(tmp_path, monkeypatch):
    monkeypatch.setattr(gx, "get_workspace_path", lambda: str(tmp_path))
    assert gx._get_git_cwd() == (None, "Workspace is not a git repository.")


def test_a_repository_workspace_is_the_place_git_runs(parent, monkeypatch):
    monkeypatch.setattr(gx, "get_workspace_path", lambda: str(parent / "app"))
    assert gx._get_git_cwd() == (str(parent / "app"), None)
