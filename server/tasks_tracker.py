"""
The task list of a session: the steps of a multi-step request, shown to the
user. A model writes the whole list in one Tasks call, which replaces the
list of the session. The list is stored in SQLite and cached in memory.
"""

import logging
import os
import sqlite3
import time

from fastapi import APIRouter

from server.infrastructure.paths import storage_root

log = logging.getLogger("whisper-studio")

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

# In-memory cache, keyed by session_id
_task_store: dict[str, list[dict]] = {}

TASK_STATUSES = ("pending", "in_progress", "completed")
MAX_ITEMS = 100

# Use the same DB as sessions
_STORAGE_DIR = storage_root()
_DB_PATH = os.path.join(_STORAGE_DIR, "sessions.db")


def _get_conn():
    os.makedirs(_STORAGE_DIR, exist_ok=True)
    conn = sqlite3.connect(_DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            subject TEXT NOT NULL,
            description TEXT DEFAULT '',
            status TEXT DEFAULT 'pending',
            created_at REAL,
            updated_at REAL,
            PRIMARY KEY (id, session_id)
        )
    """)
    conn.commit()
    return conn


def _load_from_db(session_id: str) -> list[dict]:
    """A read error raises (and nothing is cached), never an empty list."""
    with _get_conn() as conn:
        rows = conn.execute(
            "SELECT id, subject, status, created_at, updated_at FROM tasks "
            "WHERE session_id = ? ORDER BY created_at ASC, rowid ASC",
            (session_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_session_tasks(session_id: str) -> list[dict]:
    if session_id not in _task_store:
        _task_store[session_id] = _load_from_db(session_id)
    return list(_task_store[session_id])


class TaskListError(ValueError):
    """A task list the tracker refuses. The message is for the model."""


def _checked(items) -> list[tuple[str, str]]:
    """The (content, status) pairs of ``items``. Raises TaskListError when
    the list is not one the tracker keeps."""
    if not isinstance(items, list):
        raise TaskListError("`items` must be a list of {content, status} objects.")
    if len(items) > MAX_ITEMS:
        raise TaskListError(f"A task list holds at most {MAX_ITEMS} items. Got {len(items)}.")
    pairs: list[tuple[str, str]] = []
    for number, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise TaskListError(f"Item {number} must be an object with `content` and `status`.")
        content = item.get("content")
        status = item.get("status")
        if not isinstance(content, str) or not content.strip():
            raise TaskListError(f"Item {number} needs `content`: a short text.")
        if status not in TASK_STATUSES:
            raise TaskListError(
                f"Item {number} has the status {status!r}. Use one of: {', '.join(TASK_STATUSES)}."
            )
        pairs.append((content.strip(), status))
    active = [n for n, (_, status) in enumerate(pairs, start=1) if status == "in_progress"]
    if len(active) > 1:
        raise TaskListError(
            "At most one item can be in_progress. Items "
            f"{', '.join(str(n) for n in active)} are. The list was not changed."
        )
    return pairs


def set_session_tasks(session_id: str, items) -> list[dict]:
    """Replace the task list of ``session_id`` with ``items`` and return the
    stored list. Raises TaskListError (and changes nothing) for a list that
    breaks a rule; a write error raises, so no caller reports a list it did
    not save.

    An item's id is its place in the list. An item whose content did not
    change keeps the time it was first written."""
    pairs = _checked(items)
    first_seen = {t["subject"]: t["created_at"] for t in get_session_tasks(session_id)}
    now = time.time()
    tasks = [
        {
            "id": str(number),
            "subject": content,
            "status": status,
            "created_at": first_seen.get(content, now),
            "updated_at": now,
        }
        for number, (content, status) in enumerate(pairs, start=1)
    ]
    with _get_conn() as conn:
        conn.execute("DELETE FROM tasks WHERE session_id = ?", (session_id,))
        conn.executemany(
            "INSERT INTO tasks (id, session_id, subject, status, created_at, updated_at) "
            "VALUES (:id, :session_id, :subject, :status, :created_at, :updated_at)",
            [{**t, "session_id": session_id} for t in tasks],
        )
        conn.commit()
    _task_store[session_id] = tasks
    return list(tasks)


def clear_session_tasks(session_id: str):
    _task_store.pop(session_id, None)
    with _get_conn() as conn:
        conn.execute("DELETE FROM tasks WHERE session_id = ?", (session_id,))
        conn.commit()


TASKS_TOOL_NAME = "Tasks"

# The tool a model sees.
TASK_TOOLS = [
    {
        "name": TASKS_TOOL_NAME,
        "description": (
            "Write the task list the user sees for a multi-step request. One call "
            "sends the WHOLE list and replaces the list of this session: to change "
            "one status, send every item again with the new status. At most one item "
            "is in_progress. Send the call in the same round as the tool call that "
            "does the next piece of work, never in a round of its own. The current "
            "list is shown to you in every round, so there is nothing to read back. "
            "An empty list clears it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "Every item of the list, in order.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {
                                "type": "string",
                                "description": (
                                    "Short step in imperative form (e.g. 'Read the config file')."
                                ),
                            },
                            "status": {
                                "type": "string",
                                "enum": list(TASK_STATUSES),
                            },
                        },
                        "required": ["content", "status"],
                    },
                },
            },
            "required": ["items"],
        },
    },
]


def execute_task_tool(tool_input: dict, session_id: str) -> str:
    """Run one Tasks call. The text is what the model reads."""
    try:
        tasks = set_session_tasks(session_id, (tool_input or {}).get("items"))
    except TaskListError as exc:
        return f"Error: {exc}"
    if not tasks:
        return "Task list cleared."
    counts = {status: sum(t["status"] == status for t in tasks) for status in TASK_STATUSES}
    return (
        f"Task list saved: {len(tasks)} items ({counts['completed']} completed, "
        f"{counts['in_progress']} in progress, {counts['pending']} pending)."
    )


# --- API Routes ---


@router.get("/{session_id}")
async def get_tasks(session_id: str):
    return {"tasks": get_session_tasks(session_id)}
