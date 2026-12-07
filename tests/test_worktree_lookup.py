"""The Worktree tool finds a task worktree through git, for the repository
that is connected now (server/workspace/worktree_lookup.py).

The diff and merge actions used to look the name up in a list kept in
memory, which a workspace switch cleared. Back in the first repository its
worktree was still on disk, but both actions stopped at "not found". Git
holds the record of a worktree in the repository itself, so the actions ask
git each time: a switch away and back loses nothing, a worktree made before
a restart is found, and a worktree of one repository is never shown while
another is connected.
"""

from __future__ import annotations

import json
import subprocess

import pytest

import server.workspace.executors as executors
import server.workspace.state as state
from server.approval.markers import APPROVAL
from server.workspace.state import connect_workspace
from server.workspace.worktree_lookup import find_worktree


def _git(repo, *args) -> str:
    done = subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _repo(path, marker: str):
    path.mkdir()
    _git(path, "init")
    _git(path, "config", "user.email", "tester@example.com")
    _git(path, "config", "user.name", "Tester")
    (path / "base.txt").write_text(f"{marker} base\n")
    _git(path, "add", "base.txt")
    _git(path, "commit", "-m", "base commit")
    return path


def _commit_in_worktree(repo, name: str, filename: str, text: str) -> None:
    wt = repo / ".worktrees" / name
    (wt / filename).write_text(text)
    _git(wt, "add", filename)
    _git(wt, "commit", "-m", f"add {filename}")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """Two repositories, and a workspace config in tmp so connect_workspace
    touches no real state."""
    monkeypatch.setattr(state, "WORKSPACE_CONFIG_PATH", str(tmp_path / "workspace.json"))
    monkeypatch.setattr(state, "RECENT_WORKSPACES_PATH", str(tmp_path / "recent.json"))
    return _repo(tmp_path / "alpha", "alpha"), _repo(tmp_path / "beta", "beta")


def _create(name: str) -> dict:
    return json.loads(executors._exec_create_worktree({"name": name}, [], []))


def _diff(name: str) -> str:
    return executors._exec_diff_worktree({"name": name}, [], [])


def _merge_request(name: str) -> str:
    return executors._exec_merge_worktree({"name": name}, [], [])


def test_a_worktree_is_found_again_after_a_switch_away_and_back(repos):
    alpha, beta = repos
    connect_workspace(str(alpha))
    assert _create("feature")["branch"] == "whisper/feature"
    _commit_in_worktree(alpha, "feature", "feature.txt", "alpha work\n")

    connect_workspace(str(beta))
    # Beta has no such worktree: alpha's is not shown and cannot be merged.
    assert _diff("feature").startswith("Error: no worktree named")
    assert _merge_request("feature").startswith("Error: no worktree named")
    assert not (beta / "feature.txt").exists()

    connect_workspace(str(alpha))
    assert "alpha work" in _diff("feature")
    request = _merge_request("feature")
    assert request.startswith(APPROVAL), request
    payload = json.loads(request[len(APPROVAL) :])
    assert payload["branch"] == "whisper/feature"
    ok, text = executors.do_merge_worktree(payload)
    assert ok, text
    assert (alpha / "feature.txt").read_text() == "alpha work\n"


def test_each_repository_answers_with_its_own_worktree_of_one_name(repos):
    alpha, beta = repos
    connect_workspace(str(alpha))
    _create("shared-name")
    _commit_in_worktree(alpha, "shared-name", "a.txt", "from alpha\n")
    connect_workspace(str(beta))
    _create("shared-name")
    _commit_in_worktree(beta, "shared-name", "b.txt", "from beta\n")

    in_beta = _diff("shared-name")
    assert "from beta" in in_beta and "from alpha" not in in_beta

    connect_workspace(str(alpha))
    in_alpha = _diff("shared-name")
    assert "from alpha" in in_alpha and "from beta" not in in_alpha


def test_a_worktree_made_before_this_process_started_is_found(repos):
    """Nothing in memory names it: git made it, and git is asked."""
    alpha, _beta = repos
    _git(alpha, "worktree", "add", "-b", "whisper/earlier", str(alpha / ".worktrees" / "earlier"))
    _commit_in_worktree(alpha, "earlier", "kept.txt", "work from before\n")
    connect_workspace(str(alpha))

    assert "work from before" in _diff("earlier")


def test_the_branch_is_the_one_git_reports_for_the_worktree(repos):
    alpha, _beta = repos
    connect_workspace(str(alpha))
    _create("task")
    _git(alpha / ".worktrees" / "task", "checkout", "-b", "renamed-by-hand")

    assert find_worktree(str(alpha), "task") == {"branch": "renamed-by-hand"}


def test_only_a_worktree_of_the_tool_folder_is_found(repos, tmp_path):
    alpha, _beta = repos
    # A worktree of the same repository outside .worktrees is not the tool's.
    _git(alpha, "worktree", "add", "-b", "elsewhere", str(tmp_path / "elsewhere"))
    # A plain folder in .worktrees is not a worktree.
    (alpha / ".worktrees" / "plain").mkdir(parents=True)

    assert find_worktree(str(alpha), "elsewhere") is None
    assert find_worktree(str(alpha), "plain") is None
    assert find_worktree(str(alpha), f"../../{tmp_path.name}/elsewhere") is None
    assert find_worktree(str(alpha), "") is None


def test_a_folder_that_is_not_a_repository_has_no_worktrees(tmp_path):
    assert find_worktree(str(tmp_path), "feature") is None
