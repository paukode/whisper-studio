"""Where a project and a session keep their files: the one owner of the layout.

Everything is under the data root (server/infrastructure/paths.py):

    memory/                        global memory: MEMORY.md and one file per fact
    sessions/                      sessions with no workspace
      <session-id>.jsonl
      <session-id>/                scratch/ subagents/ tool-results/ requests/
                                   rewind/ versions.json versions.pending.json
    projects/
      <folder name>-<8 characters>/
        project.json               the full workspace path
        WHISPER.md                 the user's description of the project
        rules/                     rules for this project, one line for each rule
        memory/                    MEMORY.md and one file per fact
        <session-id>.jsonl
        <session-id>/              scratch/ subagents/ tool-results/ requests/
                                   rewind/ versions.json versions.pending.json

``rewind/`` holds the undo and redo copies of the assistant's file writes
(server/workspace/rewind.py) and ``versions.json`` the versions of the chat
that are not in the active path (server/infrastructure/session_versions.py).

A project folder is named after the workspace folder plus 8 characters from a
hash of its full path, so two workspaces with the same folder name do not
share one.

A session lives in one home: the project of the folder it was started in,
or ``sessions/`` for a session with no folder. That folder is the session's
folder: every turn of the session works in it, whatever folder the UI shows
(server/workspace/state.py ``bind_session_folder``). Connecting another
folder does not move a session; only ``move_session`` does, and the files of
the session go with it. The home is on disk (the session's folder or its
.jsonl file), so no database says where a session is.

Every writer of a per-session or per-project file gets its path here: the
session store, scratch folders (server/workspace/paths.py), agent journals
(server/agents/journal.py), saved tool results (server/chat/result_store.py,
server/infrastructure/tool_results.py), request snapshots
(server/chat/request_snapshots.py) and memory (server/memory/memdir.py).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
from collections.abc import Iterator

from server.infrastructure.paths import data_root

log = logging.getLogger("whisper-studio")

PROJECT_FILE = "project.json"
MEMORY_FOLDER = "memory"
RULES_FOLDER = "rules"
PROFILE_FILE = "WHISPER.md"
# What a project folder holds that is not a session: the assistant reads
# these, so they are no part of the area of the sessions.
_PROJECT_OWN = (MEMORY_FOLDER, RULES_FOLDER, PROFILE_FILE, PROJECT_FILE)
SESSION_SUFFIX = ".jsonl"
SCRATCH = "scratch"
SUBAGENTS = "subagents"
TOOL_RESULTS = "tool-results"
REQUESTS = "requests"
REWIND = "rewind"
VERSIONS_FILE = "versions.json"
# The operation of the chat's versions that has not finished yet
# (server/infrastructure/session_versions.py commit and recover).
VERSIONS_JOURNAL = "versions.pending.json"

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")

# (data root, session id) -> home folder. The disk is the truth; this saves
# the lookup of a session whose home is already known.
_homes: dict[tuple[str, str], str] = {}
_lock = threading.Lock()


# ── roots ────────────────────────────────────────────────────────────────────


def projects_root() -> str:
    return os.path.join(data_root(), "projects")


def sessions_root() -> str:
    """The home of every session that started with no workspace."""
    return os.path.join(data_root(), "sessions")


def global_memory_dir() -> str:
    return os.path.join(data_root(), MEMORY_FOLDER)


# ── projects ─────────────────────────────────────────────────────────────────


def project_name(ws_path: str) -> str:
    """The folder name of the project of ``ws_path``: the workspace folder
    name and the first 8 characters of a hash of its full path. The rules
    folder of a workspace has the same name (server/prompts/rules.py)."""
    name = os.path.basename(os.path.normpath(ws_path))
    base = re.sub(r"[^a-zA-Z0-9._-]", "_", name).strip("_") or "default"
    digest = hashlib.sha1(os.path.realpath(ws_path).encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def project_dir(ws_path: str) -> str:
    """The project folder of a workspace. Made on first use, with the
    project.json that holds the workspace path."""
    directory = os.path.join(projects_root(), project_name(ws_path))
    record = os.path.join(directory, PROJECT_FILE)
    if not os.path.isfile(record):
        os.makedirs(directory, exist_ok=True)
        tmp = f"{record}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"path": os.path.realpath(ws_path)}, f, indent=2)
        os.replace(tmp, record)
    return directory


def project_workspace(directory: str) -> str:
    """The workspace path a project folder belongs to, or "" when the folder
    holds no readable project.json (``sessions/`` has none)."""
    try:
        with open(os.path.join(directory, PROJECT_FILE), encoding="utf-8") as f:
            path = json.load(f).get("path")
    except (OSError, ValueError, AttributeError):
        return ""
    return path if isinstance(path, str) else ""


def project_rules_dir(ws_path: str) -> str:
    return os.path.join(project_dir(ws_path), RULES_FOLDER)


def project_profile_path(ws_path: str) -> str:
    return os.path.join(project_dir(ws_path), PROFILE_FILE)


def project_memory_dir(ws_path: str) -> str:
    return os.path.join(project_dir(ws_path), MEMORY_FOLDER)


def project_dirs() -> list[str]:
    """Every project folder on disk."""
    root = projects_root()
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    return [os.path.join(root, n) for n in names if os.path.isdir(os.path.join(root, n))]


def memory_dirs() -> list[str]:
    """Every memory folder that exists: the global one and each project's."""
    found = [global_memory_dir()]
    found += [os.path.join(d, MEMORY_FOLDER) for d in project_dirs()]
    return [d for d in found if os.path.isdir(d)]


# ── sessions ─────────────────────────────────────────────────────────────────


def safe_id(session_id: str | None) -> str:
    """``session_id`` as one folder name."""
    name = _SAFE.sub("_", (session_id or "").strip())
    if not name.strip("._"):
        return "no-session"
    return f"_{name}" if name.startswith(".") else name


def _holds(home: str, name: str) -> bool:
    return os.path.isfile(os.path.join(home, name + SESSION_SUFFIX)) or os.path.isdir(
        os.path.join(home, name)
    )


def find_home(session_id: str | None) -> str | None:
    """The home of a session that is on disk, or None. Assigns nothing."""
    name = safe_id(session_id)
    key = (data_root(), name)
    with _lock:
        known = _homes.get(key)
    if known and _holds(known, name):
        return known
    for home in (sessions_root(), *project_dirs()):
        if _holds(home, name):
            with _lock:
                _homes[key] = home
            return home
    with _lock:
        _homes.pop(key, None)
    return None


def _connected_workspace() -> str | None:
    from server.workspace.state import get_workspace_path

    return get_workspace_path() or None


def home_of(session_id: str | None, ws_path: str | None = None) -> str:
    """The home of a session. A session that is not on disk yet gets its
    home here: the project of ``ws_path``, or ``sessions/`` when ``ws_path``
    is "" (no folder). With ``ws_path`` None the folder is the workspace of
    the current call (get_workspace_path). The session's folder is made at
    once, so the home is on disk from then on."""
    found = find_home(session_id)
    if found:
        return found
    name = safe_id(session_id)
    workspace = _connected_workspace() if ws_path is None else ws_path
    home = project_dir(workspace) if workspace else sessions_root()
    os.makedirs(os.path.join(home, name), exist_ok=True)
    with _lock:
        _homes[(data_root(), name)] = home
    return home


def folder_of_home(home: str) -> str:
    """The folder whose sessions ``home`` holds: the workspace path of a
    project folder, or "" for ``sessions/``."""
    if os.path.realpath(home) == os.path.realpath(sessions_root()):
        return ""
    return project_workspace(home)


def folder_from_client(value) -> str:
    """The folder a client names for a new session: an existing directory,
    canonical, or "" (no folder) for anything else."""
    if not isinstance(value, str) or not value.strip():
        return ""
    path = os.path.realpath(os.path.expanduser(value.strip()))
    return path if os.path.isdir(path) else ""


def session_folder(session_id: str | None) -> str | None:
    """The folder of a stored session ("" when it has no folder), or None
    when the session is not on disk."""
    home = find_home(session_id)
    if home is None:
        return None
    return folder_of_home(home)


def move_session(session_id: str | None, ws_path: str) -> str:
    """Move a stored session, its file and its folder (scratch, subagents,
    tool results, requests, rewind copies, versions), to the home of
    ``ws_path`` ("" for no folder). Returns the new home. The memory, the
    rules and the WHISPER.md of a project belong to the project, not to one
    session, so they stay. Raises FileNotFoundError when the session is not
    on disk and FileExistsError when the target already holds a session with
    this id. The caller holds the session (session_store.locked) and makes
    sure no turn of it runs."""
    home = find_home(session_id)
    if home is None:
        raise FileNotFoundError(f"No stored session {session_id}")
    target = project_dir(ws_path) if ws_path else sessions_root()
    if os.path.realpath(target) == os.path.realpath(home):
        return home
    name = safe_id(session_id)
    os.makedirs(target, exist_ok=True)
    moves = [
        (os.path.join(home, n), os.path.join(target, n))
        for n in (name + SESSION_SUFFIX, name)
        if os.path.exists(os.path.join(home, n))
    ]
    for _src, dst in moves:
        if os.path.exists(dst):
            raise FileExistsError(f"{dst} already exists")
    for src, dst in moves:
        shutil.move(src, dst)
    with _lock:
        _homes[(data_root(), name)] = target
    return target


def session_dir(session_id: str | None) -> str:
    """The folder of a session's own files. Made on first use."""
    directory = os.path.join(home_of(session_id), safe_id(session_id))
    os.makedirs(directory, exist_ok=True)
    return directory


def session_file(session_id: str | None) -> str:
    """The file that holds a session (its transcript and its metadata)."""
    return os.path.join(home_of(session_id), safe_id(session_id) + SESSION_SUFFIX)


def _sub(session_id: str | None, folder: str) -> str:
    directory = os.path.join(session_dir(session_id), folder)
    os.makedirs(directory, exist_ok=True)
    return directory


def scratch_dir(session_id: str | None) -> str:
    return _sub(session_id, SCRATCH)


def subagents_dir(session_id: str | None) -> str:
    return _sub(session_id, SUBAGENTS)


def tool_results_dir(session_id: str | None) -> str:
    return _sub(session_id, TOOL_RESULTS)


def requests_dir(session_id: str | None) -> str:
    return _sub(session_id, REQUESTS)


def rewind_dir(session_id: str | None) -> str:
    return _sub(session_id, REWIND)


def versions_file(session_id: str | None, name: str = VERSIONS_FILE) -> str | None:
    """The path of the versions file (or, with ``name``, the versions
    journal) of a session that is on disk, or None. Makes nothing: a session
    with no file has no other versions."""
    home = find_home(session_id)
    if not home:
        return None
    return os.path.join(home, safe_id(session_id), name)


def existing(session_id: str | None, folder: str) -> str | None:
    """A session's ``folder`` when it is on disk, else None. Makes nothing:
    for readers and for cleanup."""
    home = find_home(session_id)
    if not home:
        return None
    directory = os.path.join(home, safe_id(session_id), folder)
    return directory if os.path.isdir(directory) else None


def homes() -> list[str]:
    """Every folder that can hold sessions: ``sessions/`` and each project."""
    return [h for h in (sessions_root(), *project_dirs()) if os.path.isdir(h)]


def session_files() -> Iterator[tuple[str, str]]:
    """(folder name of the session, path of its file) for every stored
    session."""
    for home in homes():
        try:
            names = sorted(os.listdir(home))
        except OSError:
            continue
        for name in names:
            if name.endswith(SESSION_SUFFIX):
                yield name[: -len(SESSION_SUFFIX)], os.path.join(home, name)


def session_folders(folder: str) -> Iterator[str]:
    """The ``folder`` (scratch, subagents, ...) of every session that has
    one."""
    for home in homes():
        try:
            names = sorted(os.listdir(home))
        except OSError:
            continue
        for name in names:
            if name in _PROJECT_OWN:
                continue
            directory = os.path.join(home, name, folder)
            if os.path.isdir(directory):
                yield directory


def in_session_storage(path: str) -> bool:
    """Whether ``path`` is in the area that holds the sessions: ``sessions/``
    or ``projects/`` themselves, a project folder, a session's file or
    anything in a session's folder. A project's memory folder, its rules
    folder and its WHISPER.md are not part of it."""
    real = os.path.realpath(path)
    for root, depth in ((sessions_root(), 0), (projects_root(), 1)):
        base = os.path.realpath(root)
        if real == base:
            return True
        if not real.startswith(base + os.sep):
            continue
        parts = real[len(base) + 1 :].split(os.sep)
        return not (depth == 1 and len(parts) > 1 and parts[1] in _PROJECT_OWN)
    return False


def session_area(path: str) -> tuple[str, str] | None:
    """(session folder name, sub-folder) when ``path`` lies inside the folder
    of a session, else None. The sub-folder is "" for the session folder
    itself."""
    real = os.path.realpath(path)
    for root, depth in ((sessions_root(), 0), (projects_root(), 1)):
        base = os.path.realpath(root)
        if not real.startswith(base + os.sep):
            continue
        parts = real[len(base) + 1 :].split(os.sep)
        if len(parts) <= depth:
            return None
        if depth == 1 and parts[1] in _PROJECT_OWN:
            return None
        name = parts[depth]
        if name.endswith(SESSION_SUFFIX) or name == PROJECT_FILE:
            return None
        return name, (parts[depth + 1] if len(parts) > depth + 1 else "")
    return None


def forget(session_id: str | None) -> None:
    """Remove a session's file and its folder."""
    home = find_home(session_id)
    if not home:
        return
    name = safe_id(session_id)
    try:
        os.remove(os.path.join(home, name + SESSION_SUFFIX))
    except FileNotFoundError:
        pass
    shutil.rmtree(os.path.join(home, name), ignore_errors=True)
    with _lock:
        _homes.pop((data_root(), name), None)
