"""Detached agent runs as registry tasks.

``start_detached_agent`` launches ``run_agent`` fire-and-forget on the server
loop: the caller gets a task_id immediately, progress events stream to a
private channel (mirrored into the owning session as ``team_progress`` and
appended to the task's output file so ``Job.output`` works uniformly across
kinds), and completion is announced as a ``task_event`` to the header's task
list and delivered to the session as an agent report row.
"""

import asyncio
import logging
import os

from server.agents.fork import FORK_TYPE
from server.agents.journal import REPORT_CHARS, delivered_text
from server.agents.outcome import TASK_EVENTS, is_active
from server.tasks import registry, shell
from server.tasks.events import emit_agent_report, emit_task_event
from server.tasks.owner import run_owned

log = logging.getLogger("whisper-studio")

# Cap detached-agent concurrency so fire-and-forget spawns cannot starve the
# global agent thread pool that interactive Agent shares.
DETACHED_CONCURRENCY = 2
_sem: asyncio.Semaphore | None = None

# task_id -> asyncio.Task, for cancellation. In-memory by nature (a restart
# kills the coroutine; boot reconcile marks the row killed).
_running: dict[str, asyncio.Task] = {}


def _semaphore() -> asyncio.Semaphore:
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(DETACHED_CONCURRENCY)
    return _sem


class AdmissionRefused(ValueError):
    """The session has as many agent jobs that have not ended as it may."""


def admission_refusal(session_id: str) -> str | None:
    """Why the session may not start one more background or resumed agent
    run, or None when it may. Counts the session's agent jobs that have not
    ended (pending or running, server.agents.outcome.is_active) against
    DETACHED_PER_SESSION_CAP (server/agent_tools/spawn.py). A message to an
    agent whose run is pending or running joins that run and needs no
    admission.

    Synchronous with no await: on the server loop nothing else runs between
    this count and the caller's row create, so it needs no lock.
    """
    from server.agent_tools.spawn import DETACHED_PER_SESSION_CAP

    outstanding = registry.list_tasks(session_id=session_id, active=True, kind="agent")
    if len(outstanding) < DETACHED_PER_SESSION_CAP:
        return None
    return (
        f"background-agent cap reached ({DETACHED_PER_SESSION_CAP} pending or "
        "running). Wait for one to end (Job (action wait)) or stop one "
        "(Job (action stop))."
    )


def start_detached_agent(
    task: str,
    *,
    agent_type: str = "general",
    session_id: str = "",
    model_id: str | None = None,
    effort_label: str | None = None,
    read_only: bool = False,
    isolation: str = "none",
    agent_name: str | None = None,
    fork=None,
    asks_in_chat: bool = False,
) -> str:
    """Launch an agent in the background; returns its registry task_id.
    ``fork`` (server/agents/fork.py) starts it with the caller's conversation.
    ``asks_in_chat``: a person in the session's chat decides its gated calls
    (server/approval/agent_asks.py).

    The row is 'pending' until a slot of DETACHED_CONCURRENCY frees; the run's
    journal then moves it to 'running' (server/agents/journal.py). A pending
    job is active (server.agents.outcome.is_active): a wait holds for it, a
    Stop cancels it before its model is called, and a message to it waits in
    its inbox for its first round.

    Must be called from the server event loop (route handlers, tool dispatch).
    """
    from server.agents.registry import agent_registry

    task_id = registry.create_task(
        "agent",
        session_id=session_id,
        title=task,
        meta={
            "agent_type": FORK_TYPE if fork is not None else agent_type,
            "model": model_id or "",
            "agent_name": agent_name or "",
        },
        pending=True,
    )
    out_path = shell.output_path_for(task_id)
    with registry._get_conn() as conn:
        conn.execute("UPDATE agent_tasks SET output_path=? WHERE task_id=?", (out_path, task_id))
    row = registry.get_task(task_id)
    if row:
        emit_task_event(session_id, "task_started", row)
    generation = agent_registry.schedule(task_id, agent_type, task, session_id=session_id)

    aio_task = asyncio.create_task(
        # Its own commands: a chat Stop in the session never reaches them.
        _run_owned_detached(
            task_id,
            task,
            agent_type,
            session_id,
            model_id,
            out_path,
            effort_label,
            read_only,
            isolation,
            # The registry row and the on-disk journal share the agent's id.
            agent_id=task_id,
            agent_name=agent_name,
            fork=fork,
            asks_in_chat=asks_in_chat,
            generation=generation,
        ),
        name=f"detached-agent-{task_id}",
    )
    _keep_handle(task_id, aio_task, generation, session_id)
    return task_id


def _keep_handle(
    task_id: str, aio_task: asyncio.Task, generation: int = 0, session_id: str = ""
) -> None:
    """Keep the coroutine of a scheduled run for Stop, until it ends. A later
    run of the same agent has a handle of its own, which this one leaves.

    A Stop that comes before the coroutine's first step cancels it before
    ``_run_detached`` starts, so its cleanup never runs: the claim and the row
    would stay pending and a wait on the job would never end. The run of
    ``generation`` then ends both here as killed, its model never called. A
    claim that a later run holds is left alone."""
    _running[task_id] = aio_task

    def forget(done: asyncio.Task) -> None:
        if _running.get(task_id) is done:
            del _running[task_id]
        if done.cancelled():
            _end_unstarted(task_id, generation, session_id)

    aio_task.add_done_callback(forget)


def _end_unstarted(task_id: str, generation: int, session_id: str) -> None:
    """End the claim and the row of a run that was cancelled before it began."""
    from server.agents.registry import agent_registry

    if not agent_registry.unschedule(task_id, "killed", generation):
        return
    finished = registry.finish_task(
        task_id, status="killed", exit_code=None, result_text="[Stopped before it started]"
    )
    if finished:
        emit_task_event(session_id, TASK_EVENTS["killed"], finished)


async def _run_owned_detached(task_id: str, *args, **kwargs) -> None:
    # A Stop may cancel this task before its first step. Construct the inner
    # coroutine here, when there is a running task to await it.
    await run_owned(f"agent:{task_id}", _run_detached(task_id, *args, **kwargs))


async def _run_detached(
    task_id: str,
    task: str,
    agent_type: str,
    session_id: str,
    model_id: str | None,
    out_path: str,
    effort_label: str | None = None,
    read_only: bool = False,
    isolation: str = "none",
    *,
    agent_id: str | None = None,
    resume_agent_id: str | None = None,
    agent_name: str | None = None,
    fork=None,
    follow_up_queued: bool = False,
    asks_in_chat: bool = False,
    generation: int = 0,
) -> None:
    """One scheduled run of an agent. ``generation`` is its claim
    (agent_registry.schedule): a resume of the same agent id that claims it
    while this run tidies up has its own generation, its own progress channel
    and its own handle, and this run's teardown leaves its claim and its row
    alone."""
    from server.agents.event_bus import event_bus
    from server.agents.registry import agent_registry
    from server.agents.runtime import run_agent

    # One channel per run: the stop sentinel of an ending run must not stop
    # the pump of the resume that follows it.
    channel = f"task-events:{task_id}:{generation}" if generation else f"task-events:{task_id}"
    queue = event_bus.subscribe(channel)
    pump = asyncio.create_task(_pump_events(queue, session_id, task_id, out_path))
    status = "failed"
    result_text = ""
    stop_reason = "failed"
    turns_used = 0
    try:
        config = None
        if read_only:
            # No human is present to approve writes and agents auto-approve the
            # [WS_APPROVAL] gate, so background runs get the read-only tool filter.
            # Resolve through get_agent_config (NOT the raw AGENT_TYPES table) so
            # a custom type resolves here exactly as run_agent would.
            import dataclasses

            from server.agents.config import get_agent_config

            as_general = fork is not None or agent_type == FORK_TYPE
            base = get_agent_config("general" if as_general else agent_type)
            config = dataclasses.replace(base, read_only=True)
        async with _semaphore():
            result = await run_agent(
                task,
                agent_type=agent_type,
                config=config,
                session_id=session_id,
                model_id_override=model_id,
                event_channel=channel,
                effort_label=effort_label,
                isolation=isolation,
                agent_id=agent_id,
                resume_agent_id=resume_agent_id,
                agent_name=agent_name,
                # Only the chat starts a background agent: the first level.
                depth=1,
                fork=fork,
                follow_up_queued=follow_up_queued,
                asks_in_chat=asks_in_chat,
                generation=generation,
            )
        # The run's notes, then its report (server/agents/run_result.py).
        result_text = delivered_text(result.notes, result.output).strip()
        status = result.status
        stop_reason = result.stop_reason
        turns_used = result.turns_used
    except asyncio.CancelledError:
        status = "killed"
        stop_reason = "cancelled"
        rec = _journal_record(task_id, session_id)
        result_text = rec or "[Stopped by user]"
    except Exception as e:
        status = "failed"
        stop_reason = "failed"
        result_text = f"[Agent Error] {e}"
        log.error("detached agent %s failed: %s", task_id, e)
    finally:
        # A run that ended before it registered (a Stop while it waited for a
        # slot, a failure before it started) gives up its claim.
        agent_registry.unschedule(task_id, status, generation)
        # Orderly pump shutdown: cancelling immediately dropped whatever was
        # still queued, including the agent's FINAL completed or killed event,
        # so the output file ended mid-run. Publish a stop sentinel so the pump
        # drains everything ahead of it in order, then falls out of its loop;
        # cancel only as a backstop if it doesn't finish promptly.
        event_bus.publish(channel, _PUMP_STOP)
        try:
            await asyncio.wait_for(pump, timeout=5)
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — backstop only
            pump.cancel()
        event_bus.unsubscribe(channel, queue)
        # The runtime's journal normally closes the registry row first (with
        # the report) and announces that; this closes and announces it only
        # when the run never got a journal (a failure before it opened). The
        # row is the agent's: when a later run claimed it during the awaits
        # above, the row is that run's to close.
        finished = None
        if agent_registry.owns(task_id, generation):
            finished = registry.finish_task(
                task_id, status=status, exit_code=None, result_text=result_text
            )
        if finished:
            emit_task_event(session_id, TASK_EVENTS[status], finished)
        # The launching turn did not wait for this result (detached) or has
        # long ended (resumed): deliver the report as a session row the next
        # turn reads, so the parent still gets to act on it.
        if session_id:
            emit_agent_report(
                session_id,
                {
                    "team_id": task_id,
                    "team_name": ("Resumed agent" if resume_agent_id else "Background agent")
                    + f": {task[:60]}",
                    "description": task[:500],
                    "reason": (
                        "resumed after it had stopped; this is its reply"
                        if resume_agent_id
                        else "ran in the background; the turn that launched it did not wait"
                    ),
                    "agents": [
                        {
                            "name": agent_name or agent_type,
                            "agent_id": task_id,
                            "agent_type": agent_type,
                            "task": task,
                            "result": (result_text or "")[:REPORT_CHARS],
                            "status": status,
                            "stop_reason": stop_reason,
                            "turns_used": turns_used,
                        }
                    ],
                },
            )


# Sentinel published to a detached agent's private channel after its run
# returns; the pump drains everything queued before it, then exits cleanly.
_PUMP_STOP: dict = {"__pump_stop__": True}


def _journal_record(agent_id: str, session_id: str) -> str:
    """The salvage report a cancelled run left in its journal, if any. Only
    the report of the row's own run counts (journal.run_report): a resume
    stopped while it waits for a slot has no run yet, and the record still
    holds the previous run's report."""
    try:
        from server.agents import journal as journal_mod

        row = registry.get_task(agent_id) or {}
        run_id = str((row.get("meta") or {}).get("run_id") or "")
        return delivered_text("", journal_mod.run_report(agent_id, session_id, run_id))
    except Exception:  # noqa: BLE001 - best effort
        return ""


def resume_agent(agent_id: str, follow_up: str, *, session_id: str = "") -> bool:
    """Continue a finished or stopped agent with its stored context.
    ``follow_up`` is the text of the message that is already in the agent's
    inbox (SendMessage queued it with its id); the first round of the new run
    reads it from there.

    Returns True when this call scheduled the run. False when a run of the
    agent is already scheduled or running (the live registry's claim,
    server/agents/registry.py): the message stays in the inbox for that run,
    and no second run starts. The row is 'pending' until a slot frees.

    The run keeps the agent's id, its on-disk record, its type, its
    isolation (an isolated agent gets its kept worktree back, or a new one)
    and its restrictions. The record must say all of them
    (server/agents/runtime_support.py saved_run): the session that owns the
    agent, which is the caller's session, its type, its read-only scope, its
    isolation and where it asks. What the record allows never widens what
    the caller may do now:

    - A read-only agent stays read-only, and so does the agent that a
      read-only run or a plan-mode turn resumes (run_agent).
    - An agent that asked in the chat asks there again, and so does an agent
      that the chat or a run that asks resumes.
    - A run with no person to ask and no worktree of its own reads only, as
      a new background agent does (server/agent_tools/spawn.py).

    It gets a new run id and a new budget. The run is detached (the caller's
    turn does not wait) and its reply lands in the session as an agent
    report. Raises ValueError when there is no stored record,
    RecoveryRefused (a ValueError) when the record does not hold its owner
    and restrictions in full, or when a fork's record does not hold the
    request it started with (server/agents/fork.py), and AdmissionRefused (a
    ValueError) when the session is at its cap of agent jobs
    (admission_refusal). Nothing is scheduled then. Must be called from the server event loop.
    """
    from server.agents import journal as journal_mod
    from server.agents.runtime_support import RecoveryRefused, saved_run

    rec = journal_mod.load(agent_id, session_id or None)
    if rec is None or not rec.get("messages"):
        raise ValueError(f"no stored record for agent {agent_id}")
    saved = saved_run(rec, agent_id, session_id)
    sid = saved.session_id
    agent_type = saved.agent_type
    model_id = saved.model or None
    isolation = saved.isolation
    # A resume runs in the background. A person decides its gated calls when
    # the record says so, when the chat starts it, or when a run that asks
    # starts it.
    from server.approval.agent_asks import asks_in_chat_scope, started_from_chat

    asks_in_chat = saved.asks_in_chat or started_from_chat.get() or asks_in_chat_scope.get()
    if asks_in_chat and not sid:
        raise RecoveryRefused("a person must decide its gated calls, and it has no chat to ask in")
    # With no person to ask and no worktree of its own, it reads only.
    read_only = saved.read_only or (isolation != "worktree" and not asks_in_chat)
    from server.agents.registry import agent_registry

    # A run of it that has not ended takes the message: no slot needed.
    claim = agent_registry.get(agent_id)
    if claim is not None and is_active(claim.status):
        return False
    refusal = admission_refusal(sid)
    if refusal:
        raise AdmissionRefused(refusal)
    generation = agent_registry.schedule(agent_id, agent_type, follow_up, session_id=sid)
    if not generation:
        return False
    registry.ensure_active_task(
        agent_id,
        kind="agent",
        session_id=sid,
        title=saved.task[:200],
        output_path=os.path.join(rec["dir"], "events.jsonl"),
        # The name stays on the row: a later message addressed by name finds
        # the scheduled run (server/agent_tools/spawn.py).
        meta={
            "agent_type": agent_type,
            "model": model_id or "",
            "journal_dir": rec["dir"],
            "agent_name": saved.agent_name,
        },
        pending=True,
    )
    row = registry.get_task(agent_id)
    if row:
        emit_task_event(sid, "task_started", row)
    aio_task = asyncio.create_task(
        _run_owned_detached(
            agent_id,
            follow_up,
            agent_type,
            sid,
            model_id,
            None,
            None,
            read_only,
            isolation,
            agent_id=agent_id,
            resume_agent_id=agent_id,
            # Its name, so a card it shows names it as the first run did.
            agent_name=saved.agent_name or None,
            follow_up_queued=True,
            asks_in_chat=asks_in_chat,
            generation=generation,
        ),
        name=f"resume-agent-{agent_id}",
    )
    _keep_handle(agent_id, aio_task, generation, sid)
    return True


async def _pump_events(queue: asyncio.Queue, session_id: str, task_id: str, out_path: str) -> None:
    """Mirror private-channel agent events into the session bus and the
    task output file (so ``Job.output`` shows live progress for agents too)."""
    from server.agents.event_bus import event_bus

    try:
        while True:
            ev = await queue.get()
            if ev is _PUMP_STOP or (isinstance(ev, dict) and ev.get("__pump_stop__")):
                return
            line = _event_line(ev)
            if line and out_path:
                try:
                    with open(out_path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass
            if session_id:
                event_bus.publish(session_id, {**ev, "detached_task_id": task_id})
    except asyncio.CancelledError:
        return


def _event_line(ev: dict) -> str:
    """Render one agent progress event as an output-file line, from the keys
    the agent runtime emits: ``phase`` plus ``tool_name``/
    ``tool_input_preview``/``output_preview``/``text``."""
    phase = ev.get("phase", "")
    if phase not in (
        "text",
        "tool_call",
        "tool_result",
        "turn_start",
        "completed",
        "failed",
        "killed",
    ):
        return ""
    if phase == "tool_call":
        detail = f"{ev.get('tool_name', '')} {ev.get('tool_input_preview', '')}".strip()
    elif phase == "tool_result":
        status = ev.get("status")
        prefix = "ERROR " if status == "error" else ""
        detail = f"{prefix}{ev.get('tool_name', '')} {ev.get('output_preview', '')}".strip()
    elif phase == "text":
        detail = ev.get("text", "")
    elif phase == "turn_start":
        detail = f"turn {ev.get('turn', '')}"
    elif phase == "completed":
        detail = f"turns_used={ev.get('turns_used', '')}"
    elif phase == "killed":
        # A cancel, or a limit (server.agents.outcome) named by its reason.
        reason = ev.get("stop_reason") or "cancelled"
        if reason == "cancelled":
            detail = "stopped by user"
        else:
            detail = f"{reason} turns_used={ev.get('turns_used', '')}"
    else:  # failed
        detail = ev.get("error") or ev.get("text") or ""
    if isinstance(detail, dict):
        detail = str(detail)
    return f"[{phase}] {str(detail)[:500]}".rstrip()


def cancel_task(task_id: str) -> bool:
    """Stop a running agent: a background or resumed run through its
    coroutine; a blocking agent of a chat turn through its card's live run
    (server/agent_tools/spawn.py), the same cancel the chat's Stop sends."""
    aio_task = _running.get(task_id)
    if aio_task is not None and not aio_task.done():
        aio_task.cancel()
        return True
    task = registry.get_task(task_id)
    card_id = str(((task or {}).get("meta") or {}).get("team_id") or "")
    if not card_id:
        return False
    from server.agent_tools.spawn import stop_live_run

    return stop_live_run(card_id)
