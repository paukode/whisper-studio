"""A session on disk: one .jsonl file in its home folder.

The file is the source of truth for a session (its metadata, its transcript
segments and its chat history). Small state that changes on its own lives
next to it in the session's folder: the goal (server/goals/store.py) and the
task list (server/tasks_tracker.py). The ``sessions`` table of sessions.db is only
an index for the session list and the search, and it can be built again from
the files (server/infrastructure/sessions.py ``rebuild_index``).

File format, one JSON object for each line:

    {"type": "session", "id": ..., "title": ..., ...}     the metadata, first
    {"type": "segment", "segment": {...}}                  one for each segment
    {"type": "message", "message": {...}}                  one for each chat row

A save writes the whole file to a temporary file and moves it into place, so
a reader sees the old file or the new one, never a part of one. Where the
file lives is decided by server/infrastructure/session_paths.py.

This module does file work only. It imports nothing from the app but the
paths module.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from server.infrastructure import session_paths

META = "session"
SEGMENT = "segment"
MESSAGE = "message"


@dataclass
class Session:
    id: str
    title: str = "Untitled Session"
    custom_title: bool = False
    generated_title: bool = False
    created_at: str = ""
    updated_at: str = ""
    workspace_path: str = ""
    pinned: bool = False
    archived: bool = False
    speaker_names: dict = field(default_factory=dict)
    # Goes up by one with every change of the chat's versions
    # (server/infrastructure/session_versions.py). A client save that carries
    # a lower number was sent before that change: its chat history is stale.
    history_rev: int = 0
    # The session's own model settings (server/infrastructure/session_settings.py):
    # model, effortLevel, localThinkingLevel, ultracode. A missing key is unset.
    model_settings: dict = field(default_factory=dict)
    segments: list = field(default_factory=list)
    chat_history: list = field(default_factory=list)

    def meta(self) -> dict:
        """The metadata line of the file."""
        return {
            "type": META,
            "id": self.id,
            "title": self.title,
            "customTitle": self.custom_title,
            "generatedTitle": self.generated_title,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "workspacePath": self.workspace_path,
            "pinned": self.pinned,
            "archived": self.archived,
            "speakerNames": self.speaker_names,
            "historyRev": self.history_rev,
            "modelSettings": self.model_settings,
        }


class SessionFileError(ValueError):
    """A session file that cannot be read as a session. A write never
    replaces a file it could not read."""


_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


@contextmanager
def locked(session_id: str):
    """Hold the session for a read, a change and the write of the change."""
    with _locks_guard:
        lock = _locks.setdefault(session_paths.safe_id(session_id), threading.RLock())
    with lock:
        yield


# The keys of "modelSettings" and the type of each. A value of another type
# is dropped as unset: the labels themselves are checked where a client sends
# them (server/infrastructure/session_settings.py).
MODEL_SETTINGS_TYPES = {
    "model": str,
    "effortLevel": str,
    "localThinkingLevel": str,
    "ultracode": bool,
}


def model_settings_of(value) -> dict:
    """The keys of ``value`` that have the type of a model setting, a string
    one not empty. Anything else is unset."""
    if not isinstance(value, dict):
        return {}
    out = {}
    for key, kind in MODEL_SETTINGS_TYPES.items():
        item = value.get(key)
        if type(item) is kind and (kind is bool or item):
            out[key] = item
    return out


def _from_meta(meta: dict, fallback_id: str) -> Session:
    def text(key: str, default: str = "") -> str:
        value = meta.get(key)
        return value if isinstance(value, str) else default

    def table(key: str) -> dict:
        value = meta.get(key)
        return value if isinstance(value, dict) else {}

    rev = meta.get("historyRev")

    return Session(
        id=text("id", fallback_id) or fallback_id,
        title=text("title", "Untitled Session"),
        custom_title=bool(meta.get("customTitle")),
        generated_title=bool(meta.get("generatedTitle")),
        created_at=text("createdAt"),
        updated_at=text("updatedAt"),
        workspace_path=text("workspacePath"),
        pinned=bool(meta.get("pinned")),
        archived=bool(meta.get("archived")),
        speaker_names=table("speakerNames"),
        history_rev=rev if isinstance(rev, int) and not isinstance(rev, bool) else 0,
        model_settings=model_settings_of(meta.get("modelSettings")),
    )


def read_file(path: str, fallback_id: str = "") -> Session:
    """The session in the file at ``path``. Raises SessionFileError when the
    file does not hold one, and OSError when it cannot be opened."""
    session: Session | None = None
    segments: list = []
    messages: list = []
    # Only a line feed ends a line, as in the migrations that rewrite these
    # files (032_job_vocabulary._rewrite_lines): Python's default also ends
    # one at a lone carriage return, so a file one of them leaves as damaged
    # would read here as two good lines.
    with open(path, encoding="utf-8", newline="\n") as f:
        for number, line in enumerate(f, start=1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as e:
                raise SessionFileError(f"{path}: line {number} is not valid JSON ({e}).") from e
            kind = row.get("type") if isinstance(row, dict) else None
            if kind == META and session is None:
                session = _from_meta(row, fallback_id)
            elif kind == SEGMENT:
                segments.append(row.get("segment"))
            elif kind == MESSAGE:
                messages.append(row.get("message"))
            else:
                raise SessionFileError(f"{path}: line {number} is no session line.")
    if session is None:
        raise SessionFileError(f"{path}: the file has no session line.")
    session.segments = segments
    session.chat_history = messages
    return session


def read_session(path: str, fallback_id: str = "") -> Session:
    """The session in the file at ``path`` as the app uses it: its folder is
    the folder of the home the file is in (session_paths), never what an
    older file says. read_file gives the file as it is."""
    session = read_file(path, fallback_id)
    session.workspace_path = session_paths.folder_of_home(os.path.dirname(path))
    return session


def exists(session_id: str) -> bool:
    home = session_paths.find_home(session_id)
    return bool(home) and os.path.isfile(
        os.path.join(home, session_paths.safe_id(session_id) + session_paths.SESSION_SUFFIX)
    )


def load(session_id: str) -> Session | None:
    """The stored session, or None when there is none. A file that cannot be
    read as a session raises SessionFileError."""
    if not exists(session_id):
        return None
    try:
        return read_session(session_paths.session_file(session_id), session_id)
    except FileNotFoundError:
        return None


def stored_meta(session_id: str) -> Session | None:
    """The stored session read from its metadata line only (the first line
    of the file), with no segments and no chat history, or None when there
    is no session. Call under ``locked`` to read it in one step with what
    depends on it."""
    if not exists(session_id):
        return None
    try:
        with open(session_paths.session_file(session_id), encoding="utf-8", newline="\n") as f:
            for line in f:
                if line.strip():
                    row = json.loads(line)
                    break
            else:
                return None
    except FileNotFoundError:
        return None
    except ValueError as e:
        raise SessionFileError(f"{session_id}: the session line is not valid JSON ({e}).") from e
    if not isinstance(row, dict) or row.get("type") != META:
        raise SessionFileError(f"{session_id}: the file has no session line first.")
    return _from_meta(row, session_id)


def stored_history_rev(session_id: str) -> int | None:
    """The history_rev of the stored session (stored_meta), or None when
    there is no session."""
    meta = stored_meta(session_id)
    return None if meta is None else meta.history_rev


def _lines(session: Session) -> Iterator[str]:
    yield json.dumps(session.meta(), ensure_ascii=False)
    for segment in session.segments:
        yield json.dumps({"type": SEGMENT, "segment": segment}, ensure_ascii=False)
    for message in session.chat_history:
        yield json.dumps({"type": MESSAGE, "message": message}, ensure_ascii=False)


def new_row_id() -> str:
    """A new id for one chat row."""
    return uuid.uuid4().hex


def stamp_ids(rows: list) -> int:
    """Give every chat row that has no ``id`` a new one, in place. Returns
    how many rows got one. The id names the row for its whole life: the
    versions of a chat (server/infrastructure/session_versions.py) are keyed
    by it."""
    stamped = 0
    for row in rows:
        if isinstance(row, dict) and not (isinstance(row.get("id"), str) and row["id"]):
            row["id"] = new_row_id()
            stamped += 1
    return stamped


def save(session: Session) -> str:
    """Write the session to its file and return the path. A session that is
    not on disk yet gets its home now: the project of its ``workspace_path``,
    or ``sessions/`` when that is "" (session_paths.home_of). After the write
    ``workspace_path`` is the folder of the home the file is in."""
    if session_paths.find_home(session.id) is None:
        session_paths.home_of(session.id, session.workspace_path or "")
    path = session_paths.session_file(session.id)
    session.workspace_path = session_paths.folder_of_home(os.path.dirname(path))
    write_file(session, path)
    return path


def write_file(session: Session, path: str) -> None:
    """Write ``session`` to the file at ``path``, atomically."""
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            for line in _lines(session):
                f.write(line)
                f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def delete(session_id: str) -> None:
    """Remove the session's file and its folder."""
    session_paths.forget(session_id)
    with _locks_guard:
        _locks.pop(session_paths.safe_id(session_id), None)


def stored() -> Iterator[tuple[str, str]]:
    """(folder name of the session, path of its file) for every session on
    disk."""
    return session_paths.session_files()
