"""Which finished background tasks the chat already has the result of.

A finished background task reaches its chat as a report row
(server/tasks/wake.py, server/agents/wake.py) and, when no turn runs, as a
turn the app starts for it. The same result can reach the model on another
path first: the running turn reads it with a call of its own (Job.wait,
Workflow.wait), or takes it from its inbox, or a new turn carries the report
row in its history. A wake turn after that answers a result the chat already
has, with a second final reply.

So each task row records it (``meta.delivered``), and three places read it:

- a ``runtime_wake`` request starts a turn only while one of its results is
  not delivered (``wake_has_news``, server/chat/routes.py);
- the window that holds a wake for a delivered result drops it: the read is
  published as ``read_task_ids`` on a ``task_wake`` frame
  (src/hooks/chatStream/backgroundWake.ts);
- the next turn's background updates leave a delivered task out
  (server/agents/completion_inject.py).

Only the chat's own turn delivers a result. A call an agent, a cron job or a
headless run makes (stamped ``__agent__``) reads the task for that run, and
the chat still has to learn the result.
"""

from __future__ import annotations

import logging

from server.agents.outcome import END_STATES

log = logging.getLogger("whisper-studio")

# The error of a wake request refused because the chat has every result.
NOTHING_TO_REPORT = "nothing_to_report"


def by_chat_turn(tool_input: dict) -> bool:
    """Whether the chat's own turn makes this tool call."""
    return not (tool_input or {}).get("__agent__")


def _finished_rows(session_id: str, task_ids) -> list[dict]:
    """The finished tasks of ``session_id`` among ``task_ids``, in order."""
    from server.tasks import registry

    rows = []
    for task_id in dict.fromkeys(str(t) for t in task_ids or [] if t):
        task = registry.get_task(task_id)
        if not task or task.get("status") not in END_STATES:
            continue
        if (task.get("session_id") or "") != session_id:
            continue
        rows.append(task)
    return rows


def _delivered(task: dict) -> bool:
    return bool((task.get("meta") or {}).get("delivered"))


def undelivered(session_id: str, task_ids) -> list[str]:
    """The ids among ``task_ids`` whose result the chat ``session_id`` does not
    have: its own tasks that are not marked delivered. A task that still runs
    counts, since its result is still to come, and so does an id with no row
    (nothing says the chat has it). A task of another chat is not this chat's
    to report."""
    from server.tasks import registry

    out = []
    for task_id in dict.fromkeys(str(t) for t in task_ids or [] if t):
        task = registry.get_task(task_id)
        if task and (task.get("session_id") or "") != session_id:
            continue
        if not task or not _delivered(task):
            out.append(task_id)
    return out


def mark_read(session_id: str, task_ids) -> list[str]:
    """The chat ``session_id`` has read the results of ``task_ids``. Marks its
    finished tasks among them delivered and tells the app, so a wake it holds
    for one of them is dropped. Returns the ids newly marked. Never raises:
    a missed mark costs one wake turn, the call that read the result must not
    fail on it."""
    try:
        finished = _finished_rows(session_id, task_ids)
        # The chat turn that runs now read them: the summary of that turn
        # holds their report rows (server/chat/turn_end_compaction.py).
        from server.chat.engine import midturn_inbox

        midturn_inbox.note_tasks_read(session_id, [t["task_id"] for t in finished])
        fresh = [t for t in finished if not _delivered(t)]
        if not fresh:
            return []
        from server.agents.completion_inject import mark_delivered

        ids = [t["task_id"] for t in fresh]
        mark_delivered(ids)
        _publish_read(session_id, fresh)
        return ids
    except Exception as e:  # noqa: BLE001 - see the docstring
        log.warning("task delivery: results of %s not marked read: %s", session_id, e)
        return []


def _publish_read(session_id: str, tasks: list[dict]) -> None:
    """Tell the app which results need no wake turn any more. Only a task a
    chat turn started is ever woken for (server/tasks/wake.py)."""
    from server.tasks.wake import WAKE_META_KEY

    woken = [t["task_id"] for t in tasks if (t.get("meta") or {}).get(WAKE_META_KEY)]
    if not woken:
        return
    from server.agents.event_bus import event_bus

    event_bus.publish(
        session_id, {"type": "task_wake", "taskWake": {"task_ids": [], "read_task_ids": woken}}
    )


def workflow_task_ids(session_id: str, run_ids) -> list[str]:
    """The task rows of the workflow runs ``run_ids`` in ``session_id``."""
    from server.tasks import registry

    wanted = {str(r) for r in run_ids or [] if r}
    if not wanted or not session_id:
        return []
    rows = registry.list_tasks(session_id=session_id, kind="workflow", limit=200)
    return [t["task_id"] for t in rows if (t.get("meta") or {}).get("run_id") in wanted]


def reported_ids(history) -> list[str]:
    """The task ids of the report rows in a chat history a client sends: the
    command or workflow of each ``task_report`` row and the agents of each
    ``agent_report`` row."""
    ids: list[str] = []
    for row in history or []:
        if not isinstance(row, dict):
            continue
        if row.get("role") == "task_report":
            ids.append(str((row.get("taskReport") or {}).get("task_id") or ""))
        elif row.get("role") == "agent_report":
            for agent in (row.get("agentReport") or {}).get("agents") or []:
                if isinstance(agent, dict):
                    ids.append(str(agent.get("agent_id") or ""))
    return [i for i in ids if i]


def read_in_history(session_id: str, history) -> list[str]:
    """A new turn of the chat runs on ``history``: the model reads every
    report row in it, so those results are delivered."""
    return mark_read(session_id, reported_ids(history))


def read_from_inbox(session_id: str, payloads) -> list[str]:
    """The running turn took these report payloads from its mid-turn inbox
    (a ``task_report`` payload names its task, an ``agent_report`` payload
    its agents)."""
    ids: list[str] = []
    for payload in payloads or []:
        if not isinstance(payload, dict):
            continue
        ids.append(str(payload.get("task_id") or ""))
        for agent in payload.get("agents") or []:
            if isinstance(agent, dict):
                ids.append(str(agent.get("agent_id") or ""))
    return mark_read(session_id, [i for i in ids if i])


def wake_has_news(session_id: str, runtime_wake) -> bool:
    """Whether a ``runtime_wake`` request (its ``task_ids``) still has a
    result the chat does not have."""
    task_ids = runtime_wake.get("task_ids") if isinstance(runtime_wake, dict) else None
    return bool(undelivered(session_id, task_ids if isinstance(task_ids, list) else []))
