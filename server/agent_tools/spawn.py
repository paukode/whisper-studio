"""The one way to start an agent: the Agent tool (blocking or in the
background), plus messages to agents (Job (action list) lists them).

Parallel work is several Agent calls in one reply, each with background true.
A running blocking agent is kept in ``_live_runs`` so Stop in the task list or
the agent pane can cancel it (``stop_live_run``).

No cost is written here: the turn engine logs every agent round once, as it
runs, under source 'agent'. A run total recorded on top would count the work
twice (tests/test_agent_cost_recorded_once.py).
"""

import json
import logging
import uuid

from server.agents.journal import RELAY_NOTE, delivered_text, record_outcome, with_notes
from server.agents.outcome import is_active

log = logging.getLogger("whisper-studio")

# Max agent jobs of a session that have not ended (pending or running,
# server.agents.outcome.is_active) when a background agent starts:
# fire-and-forget spawns must not starve the shared model-call throttle
# interactive agents use, nor pile up unbounded background work behind the
# slots of server/tasks/agents.py.
DETACHED_PER_SESSION_CAP = 8

# Max concurrently-RUNNING blocking agents per session, nested or not.
# Without this, agents that start agents add to an unbounded total: the
# shape of a real incident where one request queued 56 agent slots and blew
# a $600 cost cap.
#
# 16, matching server.agents.providers.base.AGENT_CALL_CONCURRENCY — the ONE
# knob every agent model call is throttled through (also equal to
# server.workflows.runtime.WORKFLOW_MAX_CONCURRENCY; see that module and
# tests/test_audit_remainder.py for why: a past mismatch there let 16 agents
# get dispatched against a 4-wide pool, so 12 sat blocked). A second,
# independently-chosen number here would reintroduce exactly that class of
# bug for this path, so this stays locked to the same value — verified by
# test_agent_recursion_guards.py, not just this comment.
MAX_CONCURRENT_AGENTS_PER_SESSION = 16
_active_agent_counts: dict[str, int] = {}


def _try_reserve_agent_slot(session_id: str) -> bool:
    """Reserve one of MAX_CONCURRENT_AGENTS_PER_SESSION concurrent slots.

    Synchronous and await-free by design: asyncio only switches between
    coroutines at an ``await``, so a check-then-increment with no ``await``
    in between can't race even when many siblings are scheduled together
    (several Agent calls of one reply). Call ``_release_agent_slot``
    exactly once for every reservation that returns True, in a ``finally``.
    """
    running = _active_agent_counts.get(session_id, 0)
    if running >= MAX_CONCURRENT_AGENTS_PER_SESSION:
        return False
    _active_agent_counts[session_id] = running + 1
    return True


def _release_agent_slot(session_id: str) -> None:
    _active_agent_counts[session_id] = max(0, _active_agent_counts.get(session_id, 1) - 1)


def _concurrency_limit_message() -> str:
    return (
        f"[Concurrency limit] {MAX_CONCURRENT_AGENTS_PER_SESSION} agents are "
        "already running in this session. Wait for some to finish (Job (action list) "
        "shows them) before starting more."
    )


def _budget_exceeded_message(session_id: str) -> str | None:
    """'[Budget exceeded] ...' if this session's cost cap is ALREADY over,
    else None. Checked before dispatching a new agent — not only reactively
    inside its own round loop (server.chat.engine.runner's check_budget call,
    which is the sole existing call site), so agent N+1 of one reply never
    starts once agents 1..N's combined spend already cleared the cap. Without
    this, every sibling found out only after starting, each spending real
    tokens (system prompt, tool catalog) to reach its OWN first check —
    exactly why a real incident showed several agents each failing at a
    different, already-over-limit dollar figure instead of none of them
    starting at all.
    """
    from server.costs.budget import check_budget

    exceeded = check_budget(session_id)
    if exceeded is None:
        return None
    return f"[Budget exceeded] {exceeded.message}"


def _persist_agent_result(
    session_id: str, task: str, agent_type: str, model_id: str | None, result
) -> None:
    """Write a finished Agent's result into the durable task
    registry (server/tasks/registry.py), keyed by its OWN agent_id — the same
    store a background agent already lands in (server/tasks/agents.py), so
    Job.output/Job.status can find it later exactly the same way regardless
    of how the agent was started. Without this, a live agent's output existed
    only in the tool result the calling turn already read once: gone the
    moment it's out of context (compaction, a later round, a fresh turn) —
    which is what forced a real incident to spawn a whole EXTRA agent whose
    only job was asking already-finished siblings to repeat themselves,
    something Job.output could not do because they were never in this store.
    Best-effort: a registry write failure here must never fail the agent run
    it's merely recording.
    """
    agent_id = getattr(result, "agent_id", "") or ""
    if not agent_id:
        return  # pre-flight failure (never actually ran) — nothing to key by
    try:
        from server.tasks import registry

        if registry.get_task(agent_id) is not None:
            # The runtime's journal created and closed this row itself
            # (server/agents/journal.py); this path only backfills runs that
            # bypassed it (tests with a fake run_agent, older callers).
            return
        registry.create_task(
            "agent",
            session_id=session_id,
            title=task,
            meta={"agent_type": agent_type, "model": model_id or ""},
            task_id=agent_id,
        )
        status = result.status
        registry.finish_task(
            agent_id,
            status=status,
            exit_code=None,
            result_text=with_notes(result.notes, result.output).strip(),
        )
    except Exception as e:
        log.debug("agent result persistence failed: %s", e)
    finally:
        _mark_read(agent_id)


def _mark_read(agent_id: str) -> None:
    """The caller reads a blocking run's report as the tool result, so the
    next turn's background updates (server/agents/completion_inject.py) do not
    report it a second time."""
    from server.agents.completion_inject import mark_delivered

    mark_delivered([agent_id])


def _journal_report(agent_id: str, session_id: str) -> str:
    """The report a stopped agent left in its on-disk record, if any."""
    try:
        from server.agents import journal as journal_mod

        rec = journal_mod.load(agent_id, session_id or None) or {}
        report = rec.get("report") or ""
        # A report of only whitespace says nothing: the caller's fallback shows.
        return report if report.strip() else ""
    except Exception:  # noqa: BLE001 - best effort
        return ""


async def _deliver_orphaned_spawn(
    session_id: str,
    team_id: str,
    label: str,
    agent_type: str,
    task: str,
    agent_id: str,
    run_task,
) -> None:
    """A spawned agent whose launching turn was cancelled: wait briefly for
    its salvage report, then deliver it as an agent_report session row. The
    row does not wake the parent: the user stopped that turn."""
    import asyncio

    from server.agents import journal as journal_mod
    from server.tasks.events import emit_agent_report

    try:
        await asyncio.wait({run_task}, timeout=5.0)
    except (asyncio.CancelledError, Exception):  # noqa: BLE001 - best effort
        pass
    rec = journal_mod.load(agent_id, session_id or None) or {}
    meta = rec.get("meta") or {}
    report = rec.get("report") or ""
    emit_agent_report(
        session_id,
        {
            "team_id": team_id,
            "team_name": label,
            "description": task[:500],
            "reason": (
                "the turn that launched this agent ended before it could read the "
                "result; the agent was stopped and its record kept"
            ),
            "agents": [
                {
                    "name": label,
                    "agent_id": agent_id,
                    "agent_type": agent_type,
                    "task": task,
                    "result": delivered_text("", report)
                    if report.strip()
                    else "[No record was written before the stop]",
                    **record_outcome(meta),
                }
            ],
        },
        wake=False,
    )


def _spawn_label(task: str, max_len: int = 60) -> str:
    """A short, single-line title for a spawned agent's card, from its task."""
    first = (task or "").strip().splitlines()[0].strip() if task and task.strip() else "agent"
    return first if len(first) <= max_len else first[: max_len - 1].rstrip() + "…"


# A running blocking agent, by its row's card id: the run's task, and
# ``stop_requested`` once Stop reached it.
_live_runs: dict[str, dict] = {}


def stop_live_run(card_id: str) -> bool:
    """Cancel a running blocking Agent. The cancellation reaches run_agent,
    which publishes the agent's "killed" event before it re-raises; the tool
    then gives the model the agent's salvage report. False when nothing with
    that id is running."""
    run = _live_runs.get(card_id)
    task = run.get("task") if run else None
    if task is None or task.done():
        return False
    # Flag first, then cancel: the tool tells a user stop from an outer-turn
    # cancellation by this flag, not by the future's state.
    run["stop_requested"] = True
    task.cancel()
    return True


def _known_types_text() -> str:
    from server.agents.config import spawnable_agent_types

    return ", ".join(t["name"] for t in spawnable_agent_types())


def _start_background(
    task: str,
    agent_type: str,
    session_id: str,
    model_id: str | None,
    effort_label: str | None,
    isolation: str,
    name: str,
    fork=None,
) -> str:
    from server.tasks.agents import admission_refusal, start_detached_agent

    refusal = admission_refusal(session_id)
    if refusal:
        return json.dumps({"error": refusal})
    # Started from the chat a person sends: the agent asks in that chat
    # through approval cards, by the chat's permission mode
    # (server/approval/agent_asks.py). Started from a run nobody attends
    # (a scheduled or headless run): it approves its own gated calls, so it
    # runs under the read-only tool filter UNLESS it writes into its own
    # worktree (blast radius = the worktree, reviewable before it is applied).
    from server.approval.agent_asks import started_from_chat

    asks_in_chat = started_from_chat.get()
    read_only = isolation != "worktree" and not asks_in_chat
    task_id = start_detached_agent(
        task,
        agent_type=agent_type,
        session_id=session_id,
        model_id=model_id,
        effort_label=effort_label,
        read_only=read_only,
        isolation=isolation,
        agent_name=name,
        fork=fork,
        asks_in_chat=asks_in_chat,
    )
    return json.dumps(
        {
            "task_id": task_id,
            "name": name,
            "status": "started",
            "background": True,
            "hint": (
                (
                    "Running in the background (isolated worktree; when it ends, its "
                    "changes are applied uncommitted to the branch it started from and "
                    "the worktree is removed). "
                    if isolation == "worktree"
                    else "Running in the background (read-only). "
                    if read_only
                    else "Running in the background. Its gated calls ask the user "
                    "through approval cards in this chat. "
                )
                + "Do not poll it. End the turn or do other work: its "
                "completion wakes you with the report. To block until it "
                "ends, call Job (action wait) with this task_id."
            ),
        }
    )


async def execute_spawn_agent(
    tool_input: dict,
    session_id: str,
    model_id: str | None = None,
    effort_label: str | None = None,
    *,
    parent_agent_id: str | None = None,
    depth: int = 0,
    team_id: str | None = None,
    event_channel: str | None = None,
    in_fork: bool = False,
) -> str:
    """Start one agent with a full tool loop, the only way the model starts
    agent work. The agent runs on this chat's model (``model_id``) and effort:
    a call cannot pick another model.

    The type comes only from files: a built-in type, then ~/.whisper/agents,
    then the project's .whisper/agents (server/agents/config.py). A name that
    none of them has is refused before anything starts.

    ``background: true`` runs it in the background: the tool returns a
    task_id at once, and progress and completion ride the task registry
    (Job.status/Job.output, the header pill, a report in a later turn).

    ``parent_agent_id``/``depth``/``team_id``/``event_channel`` are set by
    server.tool_router.route_tool when the call comes from INSIDE another
    agent's turn (server.agents.runtime.agent_nesting_ctx): the child takes
    the parent's depth + 1 (so run_agent's depth guard holds) and the
    parent's card (``team_id``, the card id of the pinned agent-row frames)
    and event channel. A top-level call from chat leaves all four unset.

    ``fork: true`` starts the agent with this conversation (server/agents/
    fork.py): the request the caller's model just answered. ``in_fork`` is
    True when the caller is itself a fork, which cannot start one.
    """
    # Progress cards go where this turn drains them (a workflow run uses its
    # own channel so a concurrent chat turn never adopts its agents).
    progress_channel = event_channel or session_id
    from server.agents.brief import compose
    from server.agents.config import UnknownAgentType, get_agent_config
    from server.agents.runtime import run_agent
    from server.tool_inputs import ToolInputError

    try:
        task = compose(tool_input)
    except ToolInputError as exc:
        return f"Error: {exc}"
    fork = None
    if tool_input.get("fork"):
        from server.agents.fork import fork_source

        if in_fork:
            return (
                "Error: a fork cannot start a fork, so no agent started. Start a fresh "
                "agent (leave fork out) with a brief that gives it what it needs."
            )
        if str(tool_input.get("agent_type") or "").strip():
            return (
                "Error: a fork runs as this conversation, so it has no agent type. "
                "Leave agent_type out, or leave fork out to start an agent of that type."
            )
        fork = fork_source.get()
        if fork is None:
            return "Error: this call has no conversation to fork, so no agent started."
    agent_type = str(tool_input.get("agent_type") or "").strip() or "general"
    try:
        get_agent_config(agent_type)
    except UnknownAgentType:
        return (
            f"Error: no agent type is named {agent_type!r}, so no agent started. "
            f"The types are: {_known_types_text()}. An agent file adds a type."
        )
    if fork is not None:
        from server.agents.fork import FORK_TYPE

        # The rows and the record name the run a fork.
        agent_type = FORK_TYPE
    isolation = tool_input.get("isolation") or "none"
    background = bool(tool_input.get("background"))
    # The row is named after the agent's name, else the task alone (not the
    # whole brief).
    label = _spawn_label(str(tool_input.get("name") or tool_input.get("task") or ""))

    if parent_agent_id is not None:
        # Nested: this Agent call was made FROM INSIDE another agent's own
        # turn. The child's live progress nests under the PARENT's card, and
        # it runs while the parent waits: an agent's own agents run in the
        # foreground in the parent's checkout.
        if background or isolation != "none":
            return (
                "Error: an agent's own agents run in the foreground in its checkout. "
                "Call Agent again without background and isolation."
            )
        _budget_msg = _budget_exceeded_message(session_id)
        if _budget_msg:
            return _budget_msg
        if not _try_reserve_agent_slot(session_id):
            return _concurrency_limit_message()
        try:
            result = await run_agent(
                task,
                agent_type=agent_type,
                effort_label=effort_label,
                parent_agent_id=parent_agent_id,
                session_id=session_id,
                depth=depth + 1,
                agent_name=label,
                # The child runs on the parent's (the chat's) model, so the
                # whole tree uses one model.
                model_id_override=model_id,
                team_id=team_id,
                event_channel=event_channel,
                fork=fork,
            )
        finally:
            _release_agent_slot(session_id)
        _persist_agent_result(session_id, task, agent_type, model_id, result)
        return (
            f"[Agent {result.agent_id} ({result.agent_type})] "
            f"Status: {result.status} ({result.stop_reason}), Turns: {result.turns_used}\n"
            f"{RELAY_NOTE}\n"
            # The run's notes come before the report: the report's last line
            # stays the last line (server/agents/run_result.py).
            f"Output:\n{with_notes(result.notes, result.output)}"
        )

    if background:
        return _start_background(
            task, agent_type, session_id, model_id, effort_label, isolation, label, fork
        )

    # A blocking agent shares the session-wide concurrency cap and the
    # pre-flight budget check; background agents have their own cap above.
    _budget_msg = _budget_exceeded_message(session_id)
    if _budget_msg:
        return json.dumps({"status": "failed", "output": _budget_msg})
    if not _try_reserve_agent_slot(session_id):
        return json.dumps({"status": "failed", "output": _concurrency_limit_message()})

    # The agent gets a card of its own so its live events fold into an agent
    # row: the frontend folds per-agent events by the card id (``team_id`` in
    # the pinned frames). Keeping the run in _live_runs is what lets Stop in
    # the task list or the agent pane cancel it (cancel_task, then
    # stop_live_run).
    import asyncio

    from server.agents.event_bus import event_bus

    card_id = uuid.uuid4().hex[:8]
    _live_runs[card_id] = {"session_id": session_id}
    if progress_channel:
        event_bus.publish(
            progress_channel,
            {
                "phase": "team_started",
                "team_id": card_id,
                "team_name": label,
                "description": "",
                "agents": [
                    {
                        "name": label,
                        "task": task,
                        "agent_type": agent_type,
                        "role": "team",
                    }
                ],
            },
        )

    # Pre-assigned so the agent's on-disk record can be found and delivered
    # even when this call is cancelled before the run returns.
    spawn_agent_id = uuid.uuid4().hex[:10]
    run_task = asyncio.ensure_future(
        run_agent(
            task,
            agent_type=agent_type,
            session_id=session_id,
            # The chat's own agent is the first level (MAX_AGENT_DEPTH).
            depth=depth + 1,
            agent_name=label,
            team_id=card_id,
            event_channel=event_channel,
            model_id_override=model_id,
            effort_label=effort_label,
            isolation=isolation,
            agent_id=spawn_agent_id,
            fork=fork,
        )
    )
    _live_runs[card_id]["task"] = run_task

    stopped_by_user = False
    try:
        result = await run_task
    except asyncio.CancelledError:
        if not _live_runs.get(card_id, {}).get("stop_requested"):
            # Outer turn cancelled (ESC / stream disconnect / shutdown): nobody
            # will read this tool result, so the agent's salvage report goes
            # into the session as a row the next turn reads.
            run_task.cancel()
            await _deliver_orphaned_spawn(
                session_id, card_id, label, agent_type, task, spawn_agent_id, run_task
            )
            raise
        # Stop button: the agent already published its "killed" event; give the
        # model its salvage report instead of an exception.
        stopped_by_user = True
        result = None
    finally:
        _release_agent_slot(session_id)
        _live_runs.pop(card_id, None)
        # The card's end must fire on EVERY exit: skipping it on the exception
        # paths left the card stuck at "running" forever.
        if progress_channel:
            event_bus.publish(
                progress_channel,
                {
                    "phase": "team_completed",
                    "team_id": card_id,
                    "team_name": label,
                    "agents_completed": 1,
                },
            )

    if stopped_by_user:
        _mark_read(spawn_agent_id)
        return json.dumps(
            {
                "agent_id": spawn_agent_id,
                "name": label,
                "card_id": card_id,
                "agent_type": agent_type,
                "status": "killed",
                "stop_reason": "cancelled",
                "output": _journal_report(spawn_agent_id, session_id) or "[Stopped by user]",
                "relay": RELAY_NOTE,
            }
        )

    _persist_agent_result(session_id, task, agent_type, model_id, result)

    # Pre-flight failures (data-retention gate, no cloud model, depth cap)
    # return status="failed" WITHOUT emitting any per-agent event: publish a
    # synthetic one so the card's row shows the failure instead of a
    # forever-pending spinner.
    if progress_channel and result.status == "failed" and not result.agent_id:
        event_bus.publish(
            progress_channel,
            {
                "phase": "failed",
                "team_id": card_id,
                "agent_name": label,
                "agent_type": agent_type,
                "error": (result.output or "")[:500],
            },
        )

    from server.tool_surface import mention

    reply = {
        "agent_id": result.agent_id,
        # This assignment's run: a resume of the same agent is a new run.
        "run_id": result.run_id,
        "name": label,
        # The agent row's id: the chat view finds the agent's card by it.
        "card_id": card_id,
        "agent_type": result.agent_type,
        "status": result.status,
        "stop_reason": result.stop_reason,
        "turns_used": result.turns_used,
        # The parent model reads these: the names it calls the tools by.
        "tools_called": [mention(name) for name in result.tools_called],
        "usage": result.usage,
        # The report alone: its last line is the agent's own.
        "output": result.output,
        "relay": RELAY_NOTE,
    }
    if result.notes:
        # What the runtime says about the run (message receipts, the worktree).
        reply["notes"] = result.notes
    return json.dumps(reply)


def _agent_id_for(target: str, session_id: str) -> str:
    """The agent a SendMessage names: an agent id as it is, else the newest
    agent of this session with that name (a running one first)."""
    from server.agents.registry import agent_registry

    if agent_registry.get(target) is not None:
        return target
    from server.agents import journal as _journal

    if _journal.find_dir(target):
        return target
    try:
        from server.tasks import registry

        rows = registry.list_tasks(session_id=session_id, kind="agent", limit=200)
    except Exception:  # noqa: BLE001 - no registry, no names
        return target
    wanted = target.strip().lower()
    named = [
        r for r in rows if str((r.get("meta") or {}).get("agent_name") or "").lower() == wanted
    ]
    named.sort(key=lambda r: not is_active(r.get("status")))
    return named[0]["task_id"] if named else target


def _scheduled_run_reply(message_id: str, to_id: str) -> dict:
    return {
        "message_id": message_id,
        "to": to_id,
        "status": "queued",
        "note": (
            "A run of the agent waits for a slot. It reads this message in the first "
            "round of that run; no second run starts. The notes of its result say "
            "when it read it."
        ),
    }


def _queued_for_a_scheduled_run(from_id: str, to_id: str, content: str) -> dict:
    """Queue a message for an agent whose run is scheduled and has not
    started. A resume reads it as a follow-up, a first run as a message."""
    from server.agents import journal as _journal
    from server.agents.messaging import message_bus

    is_resume = bool(_journal.find_dir(to_id))
    msg = message_bus.send(from_id, to_id, content, follow_up=is_resume)
    return _scheduled_run_reply(msg.message_id, to_id)


def execute_send_message(tool_input: dict, session_id: str, from_id: str = "main") -> str:
    """Queue a message for an agent and reply with its id.

    A running agent reads its inbox at the start of each round
    (server/agents/inbox.py), so the message reaches it in its next round and
    the notes of its result say when it was read. An agent whose run waits
    for a slot (a pending job, or a resume that an earlier message scheduled)
    reads it in the first round of that run: no second run starts. An agent
    with no run is resumed with its stored context (server/tasks/agents.py
    resume_agent) and reads the message in its first round; with no stored
    record the call fails and nothing stays queued. A resume is one more job
    of the session: at DETACHED_PER_SESSION_CAP it is refused before its
    message is queued, and messages already in the inbox stay.

    ``from_id`` is "main" for the chat; server.tool_router.route_tool passes
    the calling agent's id for a call from inside an agent's own turn
    (server.agents.runtime.agent_nesting_ctx). A broadcast reaches the agents
    of ``session_id`` (the calling turn's).
    """
    from server.agents.messaging import message_bus

    to_id = str(tool_input.get("to_agent_id") or "").strip()
    content = str(tool_input.get("content") or "")
    if tool_input.get("broadcast", False):
        sent = message_bus.broadcast(from_id, content, session_id)
        return json.dumps(
            {
                "status": "queued",
                "broadcast": True,
                "recipients": len(sent),
                "message_ids": [m.message_id for m in sent],
            }
        )
    if not to_id:
        return json.dumps({"error": "specify to_agent_id or set broadcast=true"})
    to_id = _agent_id_for(to_id, session_id)

    from server.agents import journal as _journal
    from server.agents.registry import agent_registry

    info = agent_registry.get(to_id)
    state = info.status if info is not None else ""
    if state == "running":
        msg = message_bus.send(from_id, to_id, content)
        return json.dumps(
            {
                "message_id": msg.message_id,
                "to": to_id,
                "status": "queued",
                "note": (
                    "The agent reads it at the start of its next round. The notes of "
                    "its result say when it read it, or that it ended first."
                ),
            }
        )
    if state == "pending":
        return json.dumps(_queued_for_a_scheduled_run(from_id, to_id, content))
    if not _journal.find_dir(to_id):
        from server.tasks import registry

        if info is None and registry.get_task(to_id) is None:
            return json.dumps({"error": f"no agent {to_id} is running or recorded"})
        return json.dumps(
            {"error": f"agent {to_id} is not running and has no stored record to resume"}
        )
    from server.tasks.agents import admission_refusal, resume_agent

    # A resume is one more job of the session: refused at the cap before the
    # message is queued, so a refusal leaves the inbox as it was.
    refusal = admission_refusal(session_id)
    if refusal:
        return json.dumps({"error": f"could not resume agent {to_id}: {refusal}"})
    msg = message_bus.send(from_id, to_id, content, follow_up=True)
    try:
        # The caller's own session: the record must name it as its owner
        # (server/agents/runtime_support.py saved_run).
        scheduled = resume_agent(to_id, content, session_id=session_id)
    except Exception as e:  # noqa: BLE001 - report, never raise into the tool
        # Only this message goes: others queued for the agent stay.
        message_bus.discard(to_id, msg.message_id)
        return json.dumps({"error": f"could not resume agent {to_id}: {e}"})
    if not scheduled:
        # Another caller claimed the run first: this message is in its inbox.
        return json.dumps(_scheduled_run_reply(msg.message_id, to_id))
    return json.dumps(
        {
            "message_id": msg.message_id,
            "to": to_id,
            "status": "queued",
            "resumed": True,
            "note": (
                "The agent was not running. It resumes with its stored context and "
                "reads this message in its first round; its reply lands in this session "
                f"as an agent report (Job (action output) {to_id} shows progress)."
            ),
        }
    )
