"""
The task list of a session: the steps of a multi-step request, shown to the
user. A model writes the whole list in one Tasks call, which replaces the
list of the session. The list is the file tasks.json in the session's folder
(server/infrastructure/session_paths.py) and is cached in memory; it goes
with the folder when the session is deleted.

An agent has a list of its own (server/agent_scope.py): a Tasks call in an
agent's run writes tasks.json in the agent's record folder
(``subagents/<agent_id>/``), so it never replaces the chat's list, and a
resumed agent finds its own list again.
"""

import json
import logging
import os
import time

from fastapi import APIRouter

from server import agent_scope
from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

# In-memory cache, keyed by agent_scope.key: the session id for the chat's
# list, the session id and the agent id for an agent's list.
_task_store: dict[str, list[dict]] = {}

TASK_STATUSES = ("pending", "in_progress", "completed")
MAX_ITEMS = 100
# The words of one item: a step is a short line of the Tasks card.
MAX_ITEM_WORDS = 7
TASKS_FILE = "tasks.json"


def _folder(session_id: str, scope: str | None, make: bool) -> str | None:
    """The folder that holds the list of ``scope``: the session's folder for
    the chat, the agent's record folder for an agent. ``make`` creates it."""
    if scope is None:
        return (
            session_paths.session_dir(session_id)
            if make
            else session_paths.existing(session_id, "")
        )
    if make:
        folder = os.path.join(session_paths.subagents_dir(session_id), scope)
        os.makedirs(folder, exist_ok=True)
        return folder
    agents = session_paths.existing(session_id, session_paths.SUBAGENTS)
    return os.path.join(agents, scope) if agents else None


def _load(session_id: str, scope: str | None) -> list[dict]:
    """The stored list. A session with no file has none; a file that cannot
    be read raises (and nothing is cached), never an empty list."""
    folder = _folder(session_id, scope, make=False)
    path = os.path.join(folder, TASKS_FILE) if folder else ""
    if not path or not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as f:
        tasks = json.load(f)
    if not isinstance(tasks, list):
        raise ValueError(f"{path} does not hold a task list.")
    return tasks


def _save(session_id: str, scope: str | None, tasks: list[dict]) -> None:
    """A write error raises, so no caller reports a list it did not save."""
    path = os.path.join(_folder(session_id, scope, make=True), TASKS_FILE)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(tasks, f, indent=2)
    os.replace(tmp, path)


def get_session_tasks(session_id: str) -> list[dict]:
    """The list of the running code: the chat's, or the agent's in an agent."""
    scope = agent_scope.current()
    key = agent_scope.key_for(session_id, scope)
    if key not in _task_store:
        _task_store[key] = _load(session_id, scope)
    return list(_task_store[key])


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
        words = len(content.split())
        if words > MAX_ITEM_WORDS:
            raise TaskListError(
                f"Item {number} has {words} words. Write each item in {MAX_ITEM_WORDS} words "
                "or fewer (e.g. 'Read the config file'). The list was not changed."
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
    scope = agent_scope.current()
    _save(session_id, scope, tasks)
    _task_store[agent_scope.key_for(session_id, scope)] = tasks
    return list(tasks)


def clear_session_tasks(session_id: str):
    """Drop the cached lists of a session and its agents (its folder holds
    the files)."""
    for key in [k for k in _task_store if agent_scope.of_session(k, session_id)]:
        _task_store.pop(key, None)


def forget_agent_tasks(session_id: str, scope: str) -> None:
    """Drop the cached list of one agent when its run ends (its record folder
    keeps the file for a resume)."""
    _task_store.pop(agent_scope.key_for(session_id, scope), None)


TASKS_TOOL_NAME = "Tasks"

# The tool a model sees.
TASK_TOOLS = [
    {
        "name": TASKS_TOOL_NAME,
        "description": (
            "Write the task list the user sees for a multi-step request. One call "
            "sends the WHOLE list and replaces your list: to change "
            "one status, send every item again with the new status. At most one item "
            f"is in_progress. Each item has at most {MAX_ITEM_WORDS} words. Send the call "
            "in the same round as the tool call that "
            "does the next piece of work, never in a round of its own. The current "
            "list is shown to you in every round, so there is nothing to read back. "
            "An empty list clears it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "intro": {
                    "type": "string",
                    "description": (
                        "One plain sentence that tells the user what you are about to "
                        "do; the app shows it above the list. Send it with a new list. "
                        "Leave it out when you only change statuses: the last one stays."
                    ),
                },
                "items": {
                    "type": "array",
                    "description": "Every item of the list, in order.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {
                                "type": "string",
                                "description": (
                                    f"A step in the imperative form, {MAX_ITEM_WORDS} words "
                                    "maximum (e.g. 'Read the config file')."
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
