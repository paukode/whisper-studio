"""Find a task worktree of the Worktree tool through git.

The tool puts a worktree at ``<workspace>/.worktrees/<name>``. Git keeps the
record of each worktree in the repository itself, so the diff and merge
actions ask git for the repository that is connected now. Nothing is kept in
memory: a workspace switch or a restart loses no worktree, and a worktree of
one repository is never found while another repository is connected.

A record alone is not a worktree. Git keeps the entry (and the branch) after
the folder is deleted and marks it "prunable", but it never marks a locked
entry. So a worktree counts only when its folder is the top of a live
checkout of the connected repository. The merge runs this lookup again when
it is approved (executors.do_merge_worktree), so a checkout that disappears
while the card waits is refused there and nothing is merged.
"""

from __future__ import annotations

import os
import subprocess

from server.git.worktree_session import validate_worktree_slug

_BRANCH_PREFIX = "refs/heads/"


def _git(cwd: str, *args: str) -> str | None:
    """The stdout of ``git args`` in ``cwd``, or None on any failure."""
    try:
        done = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _checkout(path: str) -> tuple[str, str] | None:
    """(real top folder, real repository folder) of the checkout that holds
    ``path``, or None when ``path`` is missing or in no checkout."""
    if not os.path.isdir(path):
        return None
    out = _git(path, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    lines = (out or "").splitlines()
    if len(lines) != 2:
        return None
    return os.path.realpath(lines[0]), os.path.realpath(lines[1])


def _records(ws: str) -> list[tuple[str, str | None]]:
    """The (path, branch) of each worktree that git lists for the repository
    at ``ws`` and does not mark prunable. Empty when ``ws`` is not in a git
    repository."""
    out = _git(ws, "worktree", "list", "--porcelain", "-z")
    if out is None:
        return []
    found = []
    # With -z each attribute ends with NUL and each worktree with one more.
    for record in out.split("\0\0"):
        path = branch = None
        prunable = False
        for attribute in record.split("\0"):
            key, _, value = attribute.partition(" ")
            if key == "worktree":
                path = value
            elif key == "branch":
                branch = value.removeprefix(_BRANCH_PREFIX)
            elif key == "prunable":
                prunable = True
        if path and not prunable:
            found.append((path, branch))
    return found


def _tool_worktrees(ws: str) -> dict[str, str]:
    """{name: branch} of each live worktree of the tool for the repository
    at ``ws``: git lists it at ``<ws>/.worktrees/<name>`` with a branch and
    does not mark it prunable, and its folder is the top of a checkout of
    that same repository."""
    if not ws:
        return {}
    home = os.path.realpath(os.path.join(ws, ".worktrees"))
    candidates = []
    for path, branch in _records(ws):
        real = os.path.realpath(path)
        if branch and os.path.dirname(real) == home:
            candidates.append((real, branch))
    if not candidates:
        return {}
    connected = _checkout(ws)
    if connected is None:
        return {}
    repo = connected[1]
    live = {}
    for real, branch in candidates:
        if _checkout(real) == (real, repo):
            live[os.path.basename(real)] = branch
    return live


def worktree_names(ws: str) -> list[str]:
    """The names that find_worktree answers for the repository at ``ws``,
    in order."""
    return sorted(_tool_worktrees(ws))


def find_worktree(ws: str, name: str) -> dict | None:
    """``{"branch": <branch checked out there>}`` for the worktree ``name``
    of the repository at ``ws``, or None.

    None when the name is not a valid worktree name, when ``ws`` is not in a
    git repository, when git lists no worktree at the tool's path for that
    name or marks it prunable, when its folder is missing or is not the top
    of a checkout of this repository, and when it has no branch checked out
    (a detached HEAD has no branch to compare or merge).
    """
    try:
        validate_worktree_slug(name)
    except ValueError:
        return None
    branch = _tool_worktrees(ws).get(name)
    return {"branch": branch} if branch else None
