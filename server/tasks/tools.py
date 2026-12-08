"""Model-facing tools for the unified background-task registry.

``Job.status`` and ``Job.output`` give the model a structured way to check
on background work instead of reading an output file directly. ``Job.stop`` stops a running task.

The task list of a session is a different thing (``Tasks``,
server/tasks_tracker.py); descriptions say "background task" explicitly to
keep the two apart for the model.

``Job.status``/``Job.output`` are read-only so subagents keep them under the
read_only filter; ``Job.stop`` is write-classified and therefore stripped
for agents — deliberate containment.
"""

import json
import logging

from server.agents.outcome import END_STATES, is_active
from server.executors import register_executor
from server.tasks import registry

log = logging.getLogger("whisper-studio")

DEFAULT_TAIL_LINES = 200
# The progress log lines a finished agent's output gives after its report.
AGENT_TRAIL_LINES = 40

BACKGROUND_TASK_TOOLS: list[dict] = [
    {
        "name": "Job.status",
        "description": (
            "Check on background tasks (shell commands, background agents, or "
            "workflow runs — NOT the todo list). Without task_id: lists this "
            "session's background tasks plus anything running elsewhere. With "
            "task_id: full status for that task. Do not poll: a task event "
            "reaches the conversation when a background task finishes, so end "
            "the turn or do other work. To block until tasks finish, use "
            "Job (action wait)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Optional specific background task id",
                }
            },
        },
    },
    {
        "name": "Job.output",
        "description": (
            "Read a background task's output. A shell command or a running "
            "agent gives the last tail_lines lines of its output or progress "
            "log (default 200). A finished agent gives its complete report, "
            "then the last tail_lines lines of its progress log (default 40). "
            "An output over the size limit is saved to a file, and the result "
            "gives its path and a preview."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "tail_lines": {
                    "type": "integer",
                    "description": "How many trailing lines to return (default 200)",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "Job.wait",
        "description": (
            "Wait until background tasks (shell commands, background agents, or "
            "workflow runs) finish, then return their status and result. mode "
            "'all' (default) waits for every task_id, 'any' returns when the "
            "first one finishes. Returns early with timed_out true after "
            "timeout_seconds (default 600, at most 1800); call it again to keep "
            "waiting. Use this instead of Sleep or repeated Job (action status) calls. "
            "Time spent here does not count against an agent's time limit."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 32,
                    "description": "The background task ids to wait for.",
                },
                "mode": {"type": "string", "enum": ["all", "any"]},
                "timeout_seconds": {
                    "type": "integer",
                    "description": "How long to wait at most (default 600, max 1800).",
                },
            },
            "required": ["task_ids"],
        },
    },
    {
        "name": "Job.list",
        "description": (
            "List the jobs of this session, newest first: agents (running, finished or "
            "stopped, each with its id and name, which SendMessage (action agent) takes), "
            "background commands and workflow runs. kind limits the list to one kind."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["agent", "shell", "workflow"]},
            },
        },
    },
    {
        "name": "Job.stop",
        "description": (
            "Stop a RUNNING background task (shell command, background agent, or "
            "workflow run, NOT an item of the task list, which Tasks writes). The "
            "task records status 'killed' and a task event fires in the "
            "session."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
]

BACKGROUND_TASK_TOOL_NAMES = {t["name"] for t in BACKGROUND_TASK_TOOLS}


def _public_view(task: dict) -> dict:
    view = {
        "task_id": task["task_id"],
        "kind": task["kind"],
        "title": task["title"],
        "status": task["status"],
        "session_id": task.get("session_id", ""),
        "created_at": task.get("created_at"),
        "finished_at": task.get("finished_at"),
    }
    if task.get("exit_code") is not None:
        view["exit_code"] = task["exit_code"]
    if task.get("command"):
        view["command"] = task["command"]
    if task.get("meta"):
        view["meta"] = task["meta"]
    return view


@register_executor("Job.status", read_only=True, concurrent_safe=True)
def _exec_task_status(tool_input, transcript, current_attachments):
    session_id = tool_input.pop("__session_id__", "")
    task_id = (tool_input.get("task_id") or "").strip()
    if task_id:
        task = registry.get_task(task_id)
        if not task:
            return f"No background task found with id '{task_id}'."
        full = _public_view(task)
        if task.get("result_text"):
            full["result_tail"] = task["result_text"][-1000:]
        _chat_read(tool_input, session_id, task)
        return json.dumps(full, indent=2)

    mine = registry.list_tasks(session_id=session_id, limit=20) if session_id else []
    running_elsewhere = [
        t
        for t in registry.list_tasks(status="running", limit=20)
        if t.get("session_id") != session_id
    ]
    if not mine and not running_elsewhere:
        return "No background tasks for this session and nothing running elsewhere."
    out = {
        "session_tasks": [_public_view(t) for t in mine],
        "running_elsewhere": [_public_view(t) for t in running_elsewhere],
    }
    return json.dumps(out, indent=2)


def _chat_read(tool_input: dict, session_id: str, task: dict) -> None:
    """The chat's own turn read ``task``, the row its answer shows: when
    that row has finished, the chat has its result, so no wake turn reports
    it again (server/tasks/delivery.py). A row the answer shows as running
    is not read, also when the task ended after that look."""
    from server.tasks import delivery

    if task.get("status") in END_STATES and delivery.by_chat_turn(tool_input):
        delivery.mark_read(session_id, [task["task_id"]])


def _ownership_error(task: dict, session_id: str) -> str | None:
    """Model-facing containment: a session's model may only read/cancel its
    OWN background work. Cross-session visibility stays metadata-only via
    Job.status; the human panel (REST) is not restricted."""
    owner = task.get("session_id") or ""
    if owner and session_id and owner != session_id:
        return (
            f"Task {task['task_id']} belongs to another session; this session "
            "can only inspect it via Job (action status)."
        )
    return None


@register_executor("Job.list", read_only=True, concurrent_safe=True)
def _exec_job_list(tool_input, transcript, current_attachments):
    session_id = tool_input.pop("__session_id__", "")
    kind = str(tool_input.get("kind") or "").strip() or None
    rows = registry.list_tasks(session_id=session_id, kind=kind, limit=50) if session_id else []
    if not rows:
        return "No jobs in this session."
    jobs = []
    for row in rows:
        meta = row.get("meta") or {}
        job = {"id": row["task_id"], "kind": row["kind"], "status": row["status"]}
        if meta.get("agent_name"):
            job["name"] = meta["agent_name"]
        if meta.get("agent_type"):
            job["agent_type"] = meta["agent_type"]
        if meta.get("run_id"):
            job["run_id"] = meta["run_id"]
        job["title"] = (row.get("title") or "")[:200]
        jobs.append(job)
    return json.dumps({"jobs": jobs, "count": len(jobs)}, indent=2)


@register_executor("Job.output", read_only=True, concurrent_safe=True)
def _exec_task_output(tool_input, transcript, current_attachments):
    session_id = tool_input.pop("__session_id__", "")
    task_id = (tool_input.get("task_id") or "").strip()
    if not task_id:
        return "Error: task_id is required."
    task = registry.get_task(task_id)
    if not task:
        return f"No background task found with id '{task_id}'."
    denied = _ownership_error(task, session_id)
    if denied:
        return denied
    try:
        tail_lines = int(tool_input.get("tail_lines") or DEFAULT_TAIL_LINES)
    except (TypeError, ValueError):
        tail_lines = DEFAULT_TAIL_LINES
    tail_lines = max(1, min(tail_lines, 5000))

    if task.get("kind") == "agent" and task.get("status") in END_STATES:
        explicit = tool_input.get("tail_lines") not in (None, "")
        text = _agent_output(task, tail_lines if explicit else AGENT_TRAIL_LINES)
    else:
        text = registry.tail_lines_of_file(task.get("output_path"), tail_lines)
    if not text:
        text = _workflow_output(task, session_id) or task.get("result_text") or "(no output yet)"
    header = f"[{task['kind']} task {task_id} — {task['status']}"
    if task.get("exit_code") is not None:
        header += f", exit {task['exit_code']}"
    header += "]\n"
    _chat_read(tool_input, session_id, task)
    return header + text


def _agent_output(task: dict, trail_lines: int) -> str:
    """A finished agent's output: its complete report, then the end of its
    progress log. The report is the one in its record when that record is
    of this row's run (journal.run_report); otherwise the row's own result
    text, which journal.finish wrote for this run. The log stays after it: a
    report the runtime assembled points here for the agent's trail."""
    from server.agents import journal

    run_id = str((task.get("meta") or {}).get("run_id") or "")
    report = journal.run_report(task["task_id"], task.get("session_id"), run_id)
    if not (report or "").strip():
        report = (task.get("result_text") or "").strip()
    trail = registry.tail_lines_of_file(task.get("output_path"), trail_lines)
    if not trail:
        return report
    trail = f"[Progress log, last {trail_lines} lines]\n{trail}"
    return f"{report}\n\n{trail}" if report else trail


def _workflow_output(task: dict, session_id: str) -> str:
    """The output of a workflow run's task: the run's whole return value,
    through the result store when it is large (server/workflows/readback.py).
    The row's own result text is an excerpt for the task list."""
    run_id = (task.get("meta") or {}).get("run_id") if task.get("kind") == "workflow" else ""
    if not run_id:
        return ""
    from server.workflows import manager, readback

    run = manager.get_run(run_id)
    return readback.output_text(session_id, run) if run else ""


@register_executor("Job.stop", read_only=False, concurrent_safe=False)
def _exec_task_cancel(tool_input, transcript, current_attachments):
    session_id = tool_input.pop("__session_id__", "")
    task_id = (tool_input.get("task_id") or "").strip()
    if not task_id:
        return "Error: task_id is required."
    task = registry.get_task(task_id)
    if not task:
        return f"No background task found with id '{task_id}'."
    denied = _ownership_error(task, session_id)
    if denied:
        return denied
    if not is_active(task["status"]):
        return f"Task {task_id} is not running (status: {task['status']})."
    from server.tasks.stop import stop_row_from_thread

    ok = stop_row_from_thread(task)
    if ok:
        return f"Stop signal sent to {task['kind']} task {task_id}."
    return f"Task {task_id} could not be stopped (it may have just finished)."


def execute_background_task_tool(tool_name: str, tool_input: dict, session_id: str) -> str:
    """Dispatch entry used by server/tool_router.py."""
    from server.executors import EXECUTORS

    payload = dict(tool_input)
    payload["__session_id__"] = session_id
    fn = EXECUTORS[tool_name]
    return fn(payload, "", [])
