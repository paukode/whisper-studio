"""
Task tracking system for Whisper Studio.
Allows Claude to decompose complex requests into steps and track progress.
Tasks are session-scoped, persisted to SQLite, and cached in memory.
"""

import json
import logging
import os
import sqlite3
import time
import uuid

from fastapi import APIRouter

from server.infrastructure.paths import storage_root

log = logging.getLogger("whisper-studio")

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

# In-memory cache, keyed by session_id
_task_store: dict[str, list[dict]] = {}

TASK_STATUSES = {"pending", "in_progress", "completed", "deleted"}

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
            "SELECT * FROM tasks WHERE session_id = ? ORDER BY created_at ASC", (session_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _save_task_to_db(task: dict, session_id: str):
    """A write error raises, so no caller reports a task it did not save."""
    with _get_conn() as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, session_id, subject, description, status, created_at, updated_at)
            VALUES (:id, :session_id, :subject, :description, :status, :created_at, :updated_at)
            ON CONFLICT(id, session_id) DO UPDATE SET
                subject = excluded.subject,
                description = excluded.description,
                status = excluded.status,
                updated_at = excluded.updated_at
        """,
            {**task, "session_id": session_id},
        )
        conn.commit()


def _reconcile_in_progress(session_id: str, prefer_id: str | None = None) -> bool:
    """Enforce the single-active invariant: at most one task may be
    ``in_progress`` per session.

    A turn interrupted mid-task (e.g. a page refresh) leaves its task frozen
    as ``in_progress``; the next turn may start another, so the UI ends up with
    two spinners. This demotes the extra ``in_progress`` tasks back to
    ``pending`` and persists the change. Which task stays active:

    - ``prefer_id`` if given and currently in_progress (the task the model just
      started this turn), otherwise
    - the most-recently-updated in_progress task, so a live turn wins over a
      zombie left behind by an interrupted one.

    Returns ``True`` if anything was demoted.
    """
    tasks = _task_store.get(session_id, [])
    active = [t for t in tasks if t.get("status") == "in_progress"]
    if len(active) <= 1:
        return False
    if prefer_id and any(t["id"] == prefer_id for t in active):
        keep_id = prefer_id
    else:
        keep_id = max(active, key=lambda t: t.get("updated_at") or 0)["id"]
    changed = False
    for task in active:
        if task["id"] != keep_id:
            task["status"] = "pending"
            task["updated_at"] = time.time()
            _save_task_to_db(task, session_id)
            changed = True
    return changed


def get_session_tasks(session_id: str) -> list[dict]:
    if session_id not in _task_store:
        _task_store[session_id] = _load_from_db(session_id)
    # Self-heal: never expose more than one in_progress task. This runs on every
    # read (live todo_update broadcast and restore on resume), so a session
    # left with a zombie in_progress from an interrupted turn is repaired the
    # next time its tasks are loaded.
    _reconcile_in_progress(session_id)
    return [t for t in _task_store[session_id] if t.get("status") != "deleted"]


def create_task(session_id: str, subject: str, description: str = "") -> dict:
    if session_id not in _task_store:
        _task_store[session_id] = _load_from_db(session_id)
    task = {
        "id": str(uuid.uuid4())[:8],
        "subject": subject,
        "description": description,
        "status": "pending",
        "created_at": time.time(),
        "updated_at": time.time(),
    }
    _task_store[session_id].append(task)
    _save_task_to_db(task, session_id)
    return task


def update_task(
    session_id: str, task_id: str, status: str = None, subject: str = None
) -> dict | None:
    if session_id not in _task_store:
        _task_store[session_id] = _load_from_db(session_id)
    for task in _task_store[session_id]:
        if task["id"] == task_id:
            # A status that was explicitly provided but isn't recognised is a
            # real input error, not a silent no-op. Bail out (return None)
            # BEFORE bumping updated_at / persisting, so the caller reports the
            # bad input instead of a false success on an unchanged task.
            if status is not None and status not in TASK_STATUSES:
                return None
            if status:
                task["status"] = status
            if subject:
                task["subject"] = subject
            task["updated_at"] = time.time()
            _save_task_to_db(task, session_id)
            # Starting a task demotes any other in_progress task, so the plan
            # always has a single active step.
            if task["status"] == "in_progress":
                _reconcile_in_progress(session_id, prefer_id=task_id)
            return task
    return None


def clear_session_tasks(session_id: str):
    _task_store.pop(session_id, None)
    with _get_conn() as conn:
        conn.execute("DELETE FROM tasks WHERE session_id = ?", (session_id,))
        conn.commit()


# Tools exposed to Claude
TASK_TOOLS = [
    {
        "name": "Tasks.create",
        "description": (
            "Create a task that tracks one step of a multi-step request, visible to the "
            "user. Create all the steps of a plan in one round, together with the first "
            "real tool call of the work, never in a round of their own."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "subject": {
                    "type": "string",
                    "description": "Short task title in imperative form (e.g. 'Read config file')",
                },
                "description": {
                    "type": "string",
                    "description": "Detailed description of what needs to be done",
                },
            },
            "required": ["subject"],
        },
    },
    {
        "name": "Tasks.update",
        "description": (
            "Set a task's status: in_progress when you start it, completed when it is done. "
            "Never send this call alone: it goes in one round with the tool call that does "
            "the next piece of work, and several status changes go together."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "The task ID to update"},
                "status": {
                    "type": "string",
                    "description": "New status",
                    "enum": ["pending", "in_progress", "completed"],
                },
            },
            "required": ["task_id", "status"],
        },
    },
    {
        "name": "Tasks.list",
        "description": (
            "List the tasks of the current session. The current list is already shown to "
            "you in every round, so do not call this to read back what you wrote."
        ),
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "Tasks.get",
        "description": "Get full details of a specific task by its ID.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "The task ID to retrieve"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "Tasks.remove",
        "description": (
            "Cancel and remove a task that is no longer needed. Send it in the same round "
            "as other tool calls, never alone."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "The task ID to cancel"},
            },
            "required": ["task_id"],
        },
    },
]


def execute_task_tool(tool_name: str, tool_input: dict, session_id: str) -> str:
    if tool_name == "Tasks.create":
        task = create_task(
            session_id, tool_input.get("subject", ""), tool_input.get("description", "")
        )
        return json.dumps({"created": True, "task_id": task["id"], "task": task})
    elif tool_name == "Tasks.update":
        status = tool_input.get("status")
        # Reject an out-of-range status with an explicit message rather than
        # letting update_task return None (which reads as "Task not found").
        # Status is user-visible-facing only via Tasks.remove → "deleted"; the
        # model is expected to send pending/in_progress/completed.
        if status is not None and status not in TASK_STATUSES:
            return json.dumps(
                {"error": f"Invalid status {status!r}. Must be one of: {sorted(TASK_STATUSES)}"}
            )
        task = update_task(session_id, tool_input.get("task_id", ""), status)
        if task:
            return json.dumps({"updated": True, "task": task})
        return json.dumps({"error": "Task not found"})
    elif tool_name == "Tasks.list":
        tasks = get_session_tasks(session_id)
        return json.dumps({"tasks": tasks, "total": len(tasks)})
    elif tool_name == "Tasks.get":
        task_id = tool_input.get("task_id", "")
        if session_id not in _task_store:
            _task_store[session_id] = _load_from_db(session_id)
        task = next((t for t in _task_store[session_id] if t["id"] == task_id), None)
        if task:
            return json.dumps({"task": task})
        return json.dumps({"error": f"Task {task_id} not found"})
    elif tool_name == "Tasks.remove":
        task_id = tool_input.get("task_id", "")
        task = update_task(session_id, task_id, status="deleted")
        if task:
            return json.dumps({"stopped": True, "task_id": task_id})
        return json.dumps({"error": f"Task {task_id} not found"})
    return json.dumps({"error": f"Unknown task tool: {tool_name}"})


# --- API Routes ---


@router.get("/{session_id}")
async def get_tasks(session_id: str):
    return {"tasks": get_session_tasks(session_id)}
