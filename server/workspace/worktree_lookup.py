"""Find a task worktree of the Worktree tool through git.

The tool puts a worktree at ``<workspace>/.worktrees/<name>``. Git keeps the
record of each worktree in the repository itself, so the diff and merge
actions ask git for the repository that is connected now. Nothing is kept in
memory: a workspace switch or a restart loses no worktree, and a worktree of
one repository is never found while another repository is connected.
"""

from __future__ import annotations

import os
import subprocess

from server.git.worktree_session import validate_worktree_slug

_BRANCH_PREFIX = "refs/heads/"


def _records(ws: str) -> list[tuple[str, str | None]]:
    """The (path, branch) of each worktree that git lists for the repository
    at ``ws``. Empty when ``ws`` is not in a git repository."""
    try:
        listing = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"],
            capture_output=True,
            text=True,
            cwd=ws,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if listing.returncode != 0:
        return []
    found = []
    # With -z each attribute ends with NUL and each worktree with one more.
    for record in listing.stdout.split("\0\0"):
        path = branch = None
        for attribute in record.split("\0"):
            key, _, value = attribute.partition(" ")
            if key == "worktree":
                path = value
            elif key == "branch":
                branch = value.removeprefix(_BRANCH_PREFIX)
        if path:
            found.append((path, branch))
    return found


def worktree_names(ws: str) -> list[str]:
    """The names that find_worktree answers for the repository at ``ws``:
    the tool's worktrees that have a branch checked out, in order."""
    if not ws:
        return []
    home = os.path.realpath(os.path.join(ws, ".worktrees"))
    names = []
    for path, branch in _records(ws):
        real = os.path.realpath(path)
        if branch and os.path.dirname(real) == home:
            names.append(os.path.basename(real))
    return sorted(names)


def find_worktree(ws: str, name: str) -> dict | None:
    """``{"branch": <branch checked out there>}`` for the worktree ``name``
    of the repository at ``ws``, or None.

    None when the name is not a valid worktree name, when ``ws`` is not in a
    git repository, when git lists no worktree at the tool's path for that
    name, and when that worktree has no branch checked out (a detached HEAD
    has no branch to compare or merge).
    """
    try:
        validate_worktree_slug(name)
    except ValueError:
        return None
    wanted = os.path.realpath(os.path.join(ws, ".worktrees", name))
    for path, branch in _records(ws):
        if os.path.realpath(path) == wanted:
            return {"branch": branch} if branch else None
    return None
