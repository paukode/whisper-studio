"""
Agent runtime — executes an agent with a full tool loop.

An agent runs the chat's turn engine unattended until it writes a final
text response or a limit ends the run: its rounds, its time (cancelled at the
hard end, server/agents/run_clock.py) or the session's cost cap.
"""

import asyncio
import contextvars
import copy
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from server.agents import agent_hooks
from server.agents import extensions as budget_extensions
from server.agents.config import (
    MAX_AGENT_DEPTH,
    AgentConfig,
    UnknownAgentType,
    get_agent_config,
    with_run_limits,
)
from server.agents.event_bus import event_bus
from server.agents.fork import FORK_TYPE, ForkSource, fork_adapter, fork_messages
from server.agents.inbox import AgentInbox
from server.agents.journal import REPORT_TEMPLATE, AgentJournal, salvage_report
from server.agents.journal import close_quietly as _close_journal
from server.agents.messaging import message_bus
from server.agents.outcome import RunStatus, hit_limit, run_status
from server.agents.providers.base import AGENT_CALL_CONCURRENCY
from server.agents.registry import agent_registry
from server.agents.report_checks import with_report_check
from server.agents.run_clock import pair_interrupted, watch_deadline, with_reply
from server.agents.run_frames import RunFrames, preview
from server.agents.runtime_support import (  # noqa: F401 - re-exported for callers/tests
    _agent_finished,
    _enter_agent_worktree,
    _git_executor,
    _harvest_worktree,
    _resolve_agent_model,
    _spawned_by_released_turn,
    budget_readout,
    distill_run_output,
    no_agent_model_reason,
)
from server.approval.agent_asks import Asker
from server.chat.engine.runner import SOFT_LIMIT_FRACTION
from server.skill_invoke import preload_text
from server.tasks.handoff import stop_owned_work
from server.tasks.owner import run_owned

log = logging.getLogger("whisper-studio")

# Shared executor for the blocking tool calls and side calls of agent runs.
# Sized from the ONE concurrency knob (server/agents/providers/base.py) rather
# than its own literal, so the workflow runtime's 16-way fan-out has a worker
# for each agent. Agent model calls do not use it: each runs on a thread of
# its own (server/infrastructure/own_thread.py), so 16 answers in flight no
# longer hold every worker while the agents' tools wait.
_agent_executor = ThreadPoolExecutor(max_workers=AGENT_CALL_CONCURRENCY)
# Ambient nesting context for an Agent/SendMessage.agent
# tool call dispatched from INSIDE this unattended
# loop, as opposed to interactive chat. server.tool_router.route_tool reads
# this so a nested call threads the CALLING agent's real id/depth/team/event-
# channel through (server/agent_tools/spawn.py) instead of behaving like a
# fresh, disconnected top-level spawn every time — that would both lose the
# MAX_DEPTH recursion guard (every route_tool call defaults to depth=0) and
# stop nested progress from nesting under the parent's own card.
# None outside an agent's own loop. Set via .set()/.reset() bracketing the
# run_turn() drain in _run_agent_loop: contextvars copy the AMBIENT context
# at asyncio.create_task() time, so this propagates into the task run_turn
# creates for execute_tool_batch (and from there into a further nested
# run_agent's own task), but a sibling task never sees it.
agent_nesting_ctx: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "agent_nesting_ctx", default=None
)


@dataclass
class AgentResult:
    """Result from an agent execution."""

    agent_id: str
    agent_type: str
    output: str
    # Why the run ended (server.agents.outcome.STOP_REASONS). The only outcome
    # a run sets: status and stopped_early are read from it.
    stop_reason: str = "completed"
    turns_used: int = 0
    tools_called: list[str] = field(default_factory=list)
    # Aggregated token usage across the agent's turns (provider-normalized:
    # input/output/cache_read/cache_creation). Empty dict when unavailable.
    usage: dict = field(default_factory=dict)
    # Schema-validated result object when the caller passed structured_schema.
    structured_output: dict | None = None
    # This assignment's run: the agent id names the conversation, each run
    # (the first brief, each resume) has its own id, rounds and deadline.
    run_id: str = ""

    @property
    def status(self) -> RunStatus:
        """completed | killed | failed, from stop_reason (outcome.run_status)."""
        return run_status(self.stop_reason)

    @property
    def stopped_early(self) -> bool:
        """A limit ended the run: its work is partial, so the worktree harvest
        keeps the worktree instead of applying it (see _agent_finished)."""
        return hit_limit(self.stop_reason)


def _stop_owned_work(session_id: str, owner: str, wait: bool = True) -> None:
    """Stop the commands a run started (server/tasks/handoff.py). From a
    cancelled task, ``wait=False``: the kills run on a thread of their own."""
    if wait:
        stop_owned_work(session_id, owner)
        return
    threading.Thread(
        target=stop_owned_work, args=(session_id, owner), daemon=True, name=f"stop-{owner}"
    ).start()


async def run_agent(
    task: str,
    *,
    agent_type: str = "general",
    config: AgentConfig | None = None,
    parent_agent_id: str | None = None,
    session_id: str = "",
    model_id_override: str | None = None,
    context: str = "",
    depth: int = 0,
    agent_name: str | None = None,
    team_id: str | None = None,
    event_channel: str | None = None,
    effort_label: str | None = None,
    structured_schema: dict | None = None,
    isolation: str = "none",
    workspace_path: str | None = None,
    agent_id: str | None = None,
    resume_agent_id: str | None = None,
    cost_source: str = "agent",
    workflow_run_id: str | None = None,
    fork: ForkSource | None = None,
    follow_up_queued: bool = False,
    asks_in_chat: bool = False,
) -> AgentResult:
    """Run an agent with full tool execution loop.

    Args:
        cost_source: ``source`` of the run's cost rows (server.costs.sources);
            workflows pass "workflow", memory runs "memory".
        task: The task description for the agent.
        agent_type: Type name from AGENT_TYPES.
        config: Optional custom AgentConfig (overrides agent_type lookup).
        parent_agent_id: ID of spawning agent (for hierarchy tracking).
        session_id: Session scope for tool execution.
        model_id_override: Explicit Bedrock model ID. If None, resolved from the config default.
        context: Additional context prepended to the task.
        depth: Nesting depth (prevents infinite recursion).
        fork: The caller's request (server/agents/fork.py): the agent starts
            with the caller's system prompt, tools and messages instead of a
            fresh conversation, as a general agent of the type "fork".
        asks_in_chat: A background agent the chat started: a person in the
            chat decides its gated calls (server/approval/agent_asks.py).
        follow_up_queued: For a resume, the follow-up (``task``) is already in
            the agent's inbox: SendMessage queued it with its id.
        workspace_path: Pin this agent's workspace to an explicit root instead
            of whatever is globally connected — a workflow run's frozen
            launch-time workspace (server.workflows.manager.
            resolve_workflow_workspace). Ignored outside that caller; None
            preserves the ambient global-workspace behavior every other
            caller already gets.

    Returns:
        AgentResult with the agent's final output.
    """
    if depth > MAX_AGENT_DEPTH:
        return AgentResult(
            agent_id="",
            agent_type=agent_type,
            output=(
                f"[Agent Error] Agents nest at most {MAX_AGENT_DEPTH} levels; "
                "this agent cannot start another."
            ),
            stop_reason="failed",
        )

    # Resolve config; a config passed in takes the limits it leaves unset from
    # Settings too (with_run_limits).
    try:
        if fork is not None or agent_type == FORK_TYPE:
            # A fork is a general agent (a background one may come read-only);
            # a resumed fork keeps the type with its stored messages.
            from dataclasses import replace as _dc_replace

            base = with_run_limits(config) if config is not None else get_agent_config("general")
            config = _dc_replace(base, agent_type=FORK_TYPE)
        else:
            config = get_agent_config(agent_type) if config is None else with_run_limits(config)
    except UnknownAgentType as e:
        return AgentResult(
            agent_id="",
            agent_type=agent_type,
            output=f"[Agent Error] {e}",
            stop_reason="failed",
        )
    # Agents approve their own writes, so an agent may only read when it is
    # started from a plan-mode turn or by a read-only agent (a resume through
    # SendMessage.agent included; server.agents.tool_access.read_only_scope), the
    # app's own memory agents too: SendMessage.agent resumes any agent by id. While
    # the app is in plan mode (a workflow approved from its card)
    # every other agent starts read-only; the memory agents keep their tools
    # for their post-turn runs, which never start under the scope.
    from server.agents.tool_access import read_only_scope, started_read_only
    from server.workspace.state import is_plan_mode

    if not config.read_only and (started_read_only() or is_plan_mode()):
        from dataclasses import replace as _dc_replace

        config = _dc_replace(config, read_only=True)

    # Resolve model. Agents inherit the session-selected model via
    # model_id_override (threaded from /api/chat through the spawn handlers).
    # With no override, fall back to the user's configured default chat model,
    # never a hardcoded per-agent-type model. On-device models are first-class
    # here when they support tool calling (LocalAdapter below); chat-only
    # local models are refused up front, and so is a cloud model in Local mode.
    model_id = _resolve_agent_model(model_id_override, config)
    if not model_id:
        why_not = no_agent_model_reason(model_id_override)
        log.warning("Agent %s cannot run: %s", config.agent_type, why_not)
        return AgentResult(
            agent_id="",
            agent_type=config.agent_type,
            output=f"[Agent Error] {why_not}",
            stop_reason="failed",
        )

    from server.agents.providers import model_key_for_id as _model_key_for_id
    from server.local.runtime import is_local_model_id as _is_local_id
    from server.local.runtime import supports_tools as _supports_tools

    _is_local = _is_local_id(model_id)
    if _is_local:
        from server.infrastructure import model_mode as _mm

        _local_key = _model_key_for_id(model_id)
        # _distill_structured still runs on the old cloud provider-adapter
        # system, which has no local branch, so a schema is refused readably
        # rather than failing at the distill call after the whole run. The
        # remedy is worded for the mode (Local offers no cloud model).
        _why = (
            _mm.chat_only_agent_refusal(_local_key or model_id, _mm.current_mode())
            if not _supports_tools(_local_key)
            else _mm.on_device_schema_refusal(_mm.current_mode())
            if structured_schema is not None
            else None
        )
        if _why:
            return AgentResult(
                agent_id="",
                agent_type=config.agent_type,
                output=f"[Agent Error] {_why}",
                stop_reason="failed",
            )

    # Pre-flight data-retention gate. Mythos-class models (e.g. Fable 5) reject
    # InvokeModel with "data retention mode 'none' is not available for this
    # model" when the account isn't in provider_data_share. Fail ONE agent fast
    # with an actionable message instead of spawning a fan-out of agents that
    # each burn a turn hitting the same ValidationException. Never flips the
    # account setting (that's a consented UI action), and fails open if the mode
    # can't be read. Skipped for on-device models: the gate is a Bedrock
    # control-plane call, and a local run must stay fully offline.
    from server.infrastructure.data_retention import retention_block_reason

    # The gate can hit the Bedrock CONTROL-PLANE (sync boto3, up to tens of
    # seconds on a degraded endpoint) — run it in the executor like every other
    # boto3 call in this runtime, never directly on the event loop.
    _dr_reason = (
        None
        if _is_local
        else await asyncio.get_running_loop().run_in_executor(
            _agent_executor, retention_block_reason, model_id
        )
    )
    if _dr_reason:
        log.warning("Agent (%s) blocked by data-retention gate: %s", config.agent_type, _dr_reason)
        return AgentResult(
            agent_id="",
            agent_type=config.agent_type,
            output=f"[Data retention required] {_dr_reason}",
            stop_reason="failed",
        )

    # Generate agent ID and register. A caller may pre-assign the id (team
    # members, detached runs) so the on-disk record can be found even when
    # this call never returns; a resume reuses a stopped agent's id and picks
    # up its stored messages.
    _resume = None
    if resume_agent_id:
        from server.agents import journal as _journal_mod

        _resume = _journal_mod.load(resume_agent_id, session_id or None)
        if _resume is None or not _resume.get("messages"):
            return AgentResult(
                agent_id=resume_agent_id,
                agent_type=agent_type,
                output=f"[Agent Error] No stored record for agent {resume_agent_id}; nothing to resume.",
                stop_reason="failed",
            )
        agent_id = resume_agent_id
    else:
        agent_id = agent_id or uuid.uuid4().hex[:10]
    message_bus.create_mailbox(agent_id, session_id=session_id)

    agent_registry.register(
        agent_id,
        config.agent_type,
        task,
        parent_id=parent_agent_id,
        # Record the RESOLVED model so every registry entry and progress
        # event carries a real model id.
        model=model_id,
        session_id=session_id,
    )
    # The on-disk record (and its task registry row) exists from this moment,
    # so a run that is cancelled, crashes or outlives the parent turn still
    # leaves its transcript, checkpoints and a report behind. The agent id
    # names the conversation; this assignment is a run of its own.
    run_id = uuid.uuid4().hex[:12]
    journal = AgentJournal.open(
        agent_id,
        session_id=session_id,
        task=task,
        agent_type=config.agent_type,
        model=model_id,
        max_turns=config.max_turns,
        deadline_seconds=config.deadline_seconds,
        parent_agent_id=parent_agent_id,
        team_id=team_id,
        agent_name=agent_name,
        workflow_run_id=workflow_run_id,
        resumed=_resume is not None,
        run_id=run_id,
        read_only=config.read_only,
        isolation=isolation,
        asks_in_chat=asks_in_chat,
    )
    # Live budget grant (Extend on the card): rounds/seconds added to the cap
    # and deadline, read by the runner at every round start.
    _extension = budget_extensions.new_extension()
    budget_extensions.register(agent_id, _extension)

    # Give this agent its own scope (server/agent_scope.py): its working
    # directory, the files it read and its task list are its own, so a fresh
    # agent starts with none of the chat's and changes none of them. A fork
    # starts with a copy of what its caller read. Worktree isolation already
    # separates working directories by path, but a NON-isolated agent shares
    # its session_id (and, in a pinned workflow run, its workspace path) with
    # every sibling: without the scope, one agent's `cd sub` relocates the next
    # agent's commands and its Tasks call replaces the chat's list.
    from server import agent_scope, file_state

    _caller_scope = agent_scope.current()
    _scope_token = agent_scope.enter(agent_id)
    if fork is not None:
        file_state.copy_scope(session_id, _caller_scope, agent_id)

    def _pin_plain_override(path: str):
        # Mark the override live BEFORE any tool call can dispatch a command
        # against it, so a command that outlives this agent's own cancellation
        # (still running in a worker thread when the finally below retires the
        # override) gets refused instead of resurrecting a cwd entry nothing
        # will ever clear again.
        from server.cwd_tracker import register_override
        from server.workspace.state import set_workspace_override

        tok = set_workspace_override(path)
        register_override(path)
        return tok

    _ws_token = None
    _wt_session = None
    _override_path = None
    if isolation == "worktree":
        # git worktree add does a full checkout (seconds on a big repo) — offload
        # it so a fan-out of agents doesn't serialize on the event loop. Fork
        # from the caller's pinned root when it gave one (a workflow run),
        # else whatever is globally connected (loop.run_in_executor does NOT
        # propagate contextvars, so the ambient override wouldn't be visible
        # here anyway — repo_root is how a pin actually reaches this thread).
        _wt_session = (
            None  # no worktree of the folder connected in place of the parent's
            if _spawned_by_released_turn(workspace_path)
            else await asyncio.get_running_loop().run_in_executor(
                _git_executor, _enter_agent_worktree, agent_id, session_id, workspace_path
            )
        )
        if _wt_session:
            _override_path = _wt_session.worktree_path
            _ws_token = _pin_plain_override(_override_path)
        else:
            if not config.read_only:
                # Isolation was REQUESTED but could not be created (non-git
                # workspace, transient git error). Never let an agent that was
                # meant to be isolated — possibly a detached one with no human
                # and auto-approved writes — write into the shared workspace
                # instead. Degrade to read-only for this run.
                from dataclasses import replace as _dc_replace

                config = _dc_replace(config, read_only=True)
                log.warning(
                    "agent %s requested worktree isolation but none was created; "
                    "running read-only to protect the shared workspace",
                    agent_id,
                )
            if workspace_path:
                # Isolation degraded (or was already unavailable), but a
                # pinned root still exists — this agent must still resolve
                # every workspace tool against IT, not whatever is globally
                # connected. Without this fallback, a workflow pinned to a
                # plain (non-git) folder silently lost its pin the moment a
                # script asked for isolation:"worktree".
                _override_path = workspace_path
                _ws_token = _pin_plain_override(_override_path)
    elif workspace_path:
        # No isolation requested, but the caller has a pinned root (a workflow
        # run without isolation:"worktree") — this agent must still resolve
        # every workspace tool against THAT root, not whatever the global
        # connection happens to be by the time this particular agent starts.
        _override_path = workspace_path
        _ws_token = _pin_plain_override(_override_path)
    # Whatever a read-only agent starts or resumes may only read as well.
    _ro_token = read_only_scope.set(True) if config.read_only else None
    try:
        result = await _run_agent_loop(
            effort_label=effort_label,
            structured_schema=structured_schema,
            cost_source=cost_source,
            agent_id=agent_id,
            task=task,
            context=context,
            config=config,
            model_id=model_id,
            session_id=session_id,
            parent_agent_id=parent_agent_id,
            depth=depth,
            agent_name=agent_name,
            team_id=team_id,
            event_channel=event_channel,
            journal=journal,
            resume_messages=_resume["messages"] if _resume else None,
            extension=_extension,
            fork=fork,
            follow_up_queued=follow_up_queued,
            asks_in_chat=asks_in_chat,
        )
        result.run_id = run_id
        if _wt_session is not None:
            # Bring the agent's work home: apply its changes UNCOMMITTED to the
            # originating working tree (git status shows them) and remove the
            # worktree + branch. Only a genuinely finished agent's work is
            # applied — a turn-limited/deadline/failed run keeps its worktree
            # for inspection. Clear _wt_session BEFORE awaiting so a harvest
            # failure can't double-harvest via the finally, and guard the await
            # so it can never discard the completed result.
            sess = _wt_session
            _wt_session = None
            try:
                note = await _harvest_worktree(sess, agent_id, _agent_finished(result))
                if note:
                    result.output = (
                        f"{result.output}\n\n[worktree] {note}"
                        if result.output
                        else f"[worktree] {note}"
                    )
                    # Also surface the note as a progress event so it survives
                    # even when result.output is truncated downstream (detached
                    # task result cap) and lands in the detached output file.
                    progress_channel = event_channel or session_id
                    if progress_channel:
                        event_bus.publish(
                            progress_channel,
                            {
                                "agent_id": agent_id,
                                "agent_name": agent_name,
                                "agent_type": config.agent_type,
                                "team_id": team_id,
                                "phase": "text",
                                "text": f"[worktree] {note}",
                            },
                        )
            # BaseException, not Exception: a CancelledError arriving during the
            # post-completion harvest must not throw away the finished result
            # (incl. structured_output for workflow callers).
            except BaseException as e:  # noqa: BLE001 — never lose a finished result
                log.warning("worktree harvest interrupted for %s: %s", agent_id, e)
        agent_registry.update_status(agent_id, result.status, result.output[:500])
        return result
    except asyncio.CancelledError:
        # The agent was stopped (Stop team button, user clicked Stop, or the
        # SSE client disconnected). Mark it killed so Job (action list) reflects it
        # and tell the UI so the card row flips to the killed state, then
        # re-raise so the cancellation propagates normally.
        log.info("Agent %s cancelled", agent_id)
        agent_registry.update_status(agent_id, "killed", "Cancelled by user")
        _close_journal(journal, "cancelled", "[Agent cancelled before it started working]")
        stop_channel = event_channel or session_id
        if stop_channel:
            event_bus.publish(
                stop_channel,
                {
                    "agent_id": agent_id,
                    "agent_name": agent_name,
                    "agent_type": config.agent_type,
                    "team_id": team_id,
                    "parent_agent_id": parent_agent_id,
                    "phase": "killed",
                    "stop_reason": "cancelled",
                },
            )
        raise
    except Exception as e:
        log.error("Agent %s failed: %s", agent_id, e, exc_info=True)
        agent_registry.update_status(agent_id, "failed", str(e))
        _close_journal(journal, "failed", f"[Agent Error] {e}")
        fail_channel = event_channel or session_id
        if fail_channel:
            event_bus.publish(
                fail_channel,
                {
                    "agent_id": agent_id,
                    "agent_name": agent_name,
                    "agent_type": config.agent_type,
                    "team_id": team_id,
                    "phase": "failed",
                    "stop_reason": "failed",
                    "error": str(e),
                },
            )
        return AgentResult(
            agent_id=agent_id,
            agent_type=config.agent_type,
            output=f"[Agent Error] {e}",
            stop_reason="failed",
            run_id=run_id,
        )
    finally:
        if _ro_token is not None:
            read_only_scope.reset(_ro_token)
        if _ws_token is not None:
            try:
                from server.workspace.state import reset_workspace_override

                reset_workspace_override(_ws_token)
            except Exception as e:  # noqa: BLE001 - teardown continues
                log.warning("agent %s teardown: workspace override reset failed: %s", agent_id, e)
        if _override_path:
            try:
                from server.cwd_tracker import clear_override

                clear_override(session_id, _override_path)
            except Exception as e:  # noqa: BLE001 - teardown continues
                log.warning("agent %s teardown: cwd override clear failed: %s", agent_id, e)
        try:
            from server.cwd_tracker import clear_scope
            from server.tasks_tracker import forget_agent_tasks

            agent_scope.leave(_scope_token)
            # Drop this agent's own entries so a long-lived server does not
            # keep one per agent forever. Its task list stays in its record
            # folder for a resume.
            clear_scope(session_id, agent_id)
            file_state.clear_scope(session_id, agent_id)
            forget_agent_tasks(session_id, agent_id)
        except Exception as e:  # noqa: BLE001 - teardown continues
            log.warning("agent %s teardown: scope clear failed: %s", agent_id, e)
        if _wt_session is not None:
            # Non-success exit (cancel / unexpected exception): never apply, but
            # tidy a pristine worktree and keep a dirty one for inspection —
            # surfacing WHERE it is via a progress event, since the except
            # branches already built their return value and can't carry the note.
            try:
                note = await _harvest_worktree(_wt_session, agent_id, False)
                progress_channel = event_channel or session_id
                if note and progress_channel:
                    event_bus.publish(
                        progress_channel,
                        {
                            "agent_id": agent_id,
                            "agent_name": agent_name,
                            "agent_type": config.agent_type,
                            "team_id": team_id,
                            "phase": "text",
                            "text": f"[worktree] {note}",
                        },
                    )
            except BaseException as e:  # noqa: BLE001 - incl. CancelledError mid-teardown
                log.warning("agent %s teardown: worktree tidy failed: %r", agent_id, e)
        message_bus.delete_mailbox(agent_id)
        budget_extensions.unregister(agent_id)
        # Prune stale completed agents once the top-level run
        # finishes consuming results. register()/update_status() are the only
        # things that ever touched the in-memory _agents dict, so without a
        # caller for cleanup_completed() it grew unbounded for the server's
        # lifetime (each entry holds up to 500 chars of result text) — a leak
        # in a long-running server with cron-spawned subagents. cleanup_completed
        # only removes entries older than its age threshold, so it never drops
        # the run that just finished. Gate on depth 0 so nested children don't
        # each re-sweep, and never let teardown break a run.
        if depth == 0:
            try:
                agent_registry.cleanup_completed()
            except Exception as e:
                log.warning("agent_registry.cleanup_completed failed: %s", e)


async def _run_agent_loop(
    *,
    agent_id: str,
    task: str,
    context: str,
    config: AgentConfig,
    model_id: str,
    session_id: str,
    parent_agent_id: str | None,
    depth: int,
    agent_name: str | None = None,
    team_id: str | None = None,
    event_channel: str | None = None,
    effort_label: str | None = None,
    structured_schema: dict | None = None,
    journal: AgentJournal | None = None,
    resume_messages: list | None = None,
    extension: dict | None = None,
    cost_source: str = "agent",
    fork: ForkSource | None = None,
    follow_up_queued: bool = False,
    asks_in_chat: bool = False,
) -> AgentResult:
    """Internal agent loop — the shared chat/engine turn loop
    (server.chat.engine.runner.run_turn) instead of a hand-rolled round loop.

    Shares chat's round budgets, fail-closed compaction and tool safety gate.
    Unattended runs resolve approvals through that gate. completion_gate is
    off: an agent must never trigger its parent's goal judge. turn_scope_id
    isolates this run's goal, breaker and pause state from its parent.

    Not migrated, by design: _distill_structured (a one-shot structured-output
    call over the finished transcript; chat/engine's adapters have no
    equivalent yet) still goes through server.agents.providers' own adapter
    system, unchanged — run_agent refuses structured_schema on a local model
    for exactly this reason.

    On-device models run through the same LocalAdapter interactive chat uses:
    the model is served (ensure_serving, mark_busy so a switch can never stop
    the server mid-run, end_turn in the drain's finally) and the turn stays
    fully offline (no permission-explainer model id). Only tool-capable local
    models reach this point — run_agent gates on supports_tools up front.
    """
    from server.agents.tool_access import AgentToolAccess
    from server.attachment_store import load_session_attachments
    from server.workspace import get_workspace_path

    loop = asyncio.get_event_loop()

    # Subagents inherit the parent session's durable attachments (documents,
    # images) so AnalyzeDocument etc. work the same as they do in interactive
    # chat — same lookup routes.py uses, just keyed off the same session_id
    # Agent already threads through for messaging/progress routing.
    current_attachments = (
        await asyncio.to_thread(load_session_attachments, session_id) if session_id else {}
    )

    # Build system prompt: the project folder the run's tools resolve against
    # (its worktree, a pinned root, or the connected folder), since tools give
    # paths relative to it and a report gives absolute ones; else a warning.
    ws_path = get_workspace_path()
    ws_note = f"\n\nThe project folder is {ws_path}." if ws_path else ""
    if not ws_path and config.agent_type in ("explore", "plan", "verify", "general"):
        ws_note = (
            "\n\nIMPORTANT: No workspace folder is currently open. File tools (Read, "
            "Grep, Glob, etc.) are not available. You can only use non-workspace tools. "
            "If the task requires file access, explain that a workspace must be opened first."
        )

    from server.agents.type_prompts import GENERAL

    system = config.system_prompt or GENERAL
    if ws_note and fork is None:
        system += ws_note

    # Messages to this agent reach it through its inbox, read at the start of
    # each round (server/agents/inbox.py).
    inbox = AgentInbox(agent_id, record=journal.event if journal is not None else None)
    user_content = f"{context}\n\n" if context else ""
    # The SubagentStart and SubagentStop hooks (server/agents/agent_hooks.py).
    who = {"agent_id": agent_id, "agent_type": config.agent_type, "task": task}
    who.update(session_id=session_id, workspace=ws_path, model_id=model_id)
    if not resume_messages:
        user_content += await agent_hooks.start_context(**who)
    if resume_messages:
        # A stopped agent continued with its context intact: its stored
        # messages, an interrupted result for each call left open, then the
        # follow-up, which the first round reads from the inbox, once.
        stored = copy.deepcopy(resume_messages)  # the round adds to its last message
        messages = pair_interrupted(stored, "the run stopped before it returned")
        if not follow_up_queued:
            message_bus.send("main", agent_id, task, follow_up=True)
    elif fork is not None:
        user_content += f"Task: {task}"
        messages = fork_messages(fork, user_content)
    else:
        # The skills the agent file names come first (server/skill_invoke.py).
        user_content += preload_text(config.skills, session_id) + f"Task: {task}"
        messages = [{"role": "user", "content": user_content}]

    # Tool access (server/agents/tool_access.py): the rules of what this run
    # may execute are fixed here and applied to the current catalog each
    # round, and the engine refuses every other name (ctx.tool_scope). The
    # tools array is fixed for the run (a run is one turn): a tool loaded
    # with ToolSearch runs through the dispatcher (UseTool). A resumed
    # run's own earlier calls re-activate into its own set, never the parent
    # session's. Repeated refused calls end the run through the live budget
    # (extension).
    access = AgentToolAccess(
        config,
        agent_id=agent_id,
        depth=depth,
        session_id=session_id,
        budget=extension,
    )
    from server.agents.providers import model_key_for_id
    from server.tool_dispatch import uses_dispatcher

    deferred_tool_index = access.deferred_index(
        dispatcher=uses_dispatcher(model_key_for_id(model_id))
    )
    if deferred_tool_index and fork is None:
        system += "\n\n" + deferred_tool_index

    from server.chat.tool_pool import fixed_for_turn

    if fork is not None:
        # The caller's tools array, unchanged, so the request keeps the
        # caller's prefix. What runs is still the fork's own scope, read again
        # each round.
        def _fork_catalog():
            access.refresh()
            return fork.tools, fork.core_count

        _tool_catalog = fixed_for_turn(_fork_catalog)
    else:
        _tool_catalog = fixed_for_turn(lambda: (access.offered(), None))

    # Provider adapter selection — the same chat_model_meta.provider check
    # server/chat/routes.py uses to choose between the two chat/engine
    # adapters for interactive chat.
    from server.chat.infra import _get_chat_model_meta
    from server.local.runtime import is_local_model_id

    model_key = model_key_for_id(model_id)
    _agent_meta = _get_chat_model_meta().get(model_key, {})
    _provider = _agent_meta.get("provider", "anthropic")
    # Checked BEFORE _provider: _normalize_chat_models defaults a local entry's
    # provider to "anthropic", so the provider field cannot identify one.
    _is_local_agent = is_local_model_id(model_id)

    # The parent's effort was clamped to the PARENT's model. An agent can run on
    # a different one (opts.model, a config default, a per-agent-type pin), so
    # re-resolve against this model rather than forwarding a label it may not
    # support: an ultracode parent used to hand a Sonnet child a raw reasoning
    # value from Opus's ladder. resolve_effort keeps the level where it is when
    # the model does support it, drops to the nearest lower rung when it does
    # not, and returns None for models with no effort at all (Haiku).
    # This value rides ctx.effort_label too, so agents nested below this one
    # inherit the same level instead of restarting from a default.
    # Skipped for OpenAI children: reasoning_effort_for already maps EVERY app
    # label to that model's ladder itself, including "extra", which the openai
    # tier list deliberately omits because the GPT picker does not offer it.
    # Clamping against that list would read the omission as "unsupported" and
    # demote an extra-effort parent's GPT child from xhigh to high.
    from server.infrastructure.effort import default_effort_for, resolve_effort

    if _is_local_agent:
        # An on-device agent thinks at the parent's level, clamped to its own
        # thinking levels, or at its default (max) when the parent gave none.
        effort_label = resolve_effort(
            _agent_meta, model_key, effort_label or default_effort_for(_agent_meta, model_key)
        )
    elif effort_label is not None and _provider != "openai_bedrock":
        effort_label = resolve_effort(_agent_meta, model_key, effort_label)
    if _is_local_agent:
        # Built after _emit exists (below): serving the model can fail, and
        # that failure must reach the team card as a failed phase.
        adapter = None
    elif fork is not None:
        # The caller's request shape: its system prompt, cache settings, model
        # and effort.
        adapter = fork_adapter(fork.adapter)
    elif _provider == "openai_bedrock":
        from server.chat.engine.openai import OpenAIResponsesAdapter

        adapter = OpenAIResponsesAdapter(
            model_key=model_key,
            model_id=model_id,
            system_prompt=system,
            effort_label=effort_label,
            session_id=session_id,
        )
    else:
        from server.chat.caching import agent_cache_args
        from server.chat.engine.anthropic import AnthropicAdapter

        adapter = AnthropicAdapter(
            model_key=model_key,
            model_id=model_id,
            system_prompt=system,
            # Checkpoints on the tools, the system prompt and the last message.
            **agent_cache_args(system),
            effort_label=effort_label,
        )

    # Progress events publish to event_channel when set (e.g. a background
    # subagent's private channel) so they don't bleed into a concurrent
    # /api/chat turn draining the session channel; otherwise to session_id.
    progress_channel = event_channel or session_id

    def _emit(phase: str, **extra) -> None:
        """Journal a progress event for this agent and publish it (the publish
        is a no-op without a channel; the journal write always happens). The
        journal's sequence number rides along so the pane merges live events
        into the record it loaded without duplicates."""
        seq = journal.event(phase, **extra) if journal is not None else None
        if not progress_channel:
            return
        ev = {
            "agent_id": agent_id,
            "agent_name": agent_name,
            "agent_type": config.agent_type,
            "team_id": team_id,
            "parent_agent_id": parent_agent_id,
            "phase": phase,
            "seq": seq,
            **extra,
        }
        event_bus.publish(progress_channel, ev)

    # Full task text (generous cap): the card shows the whole brief for rows
    # that were not pre-announced by team_started — spawned children mainly.
    # Report the RESOLVED model_id (threaded into this loop).
    _emit(
        "started",
        task=preview(task, 2000),
        model=model_id,
        max_turns=config.max_turns,
        deadline_s=config.deadline_seconds,
    )

    _local_turn_marked = False
    if _is_local_agent:
        # Serve the on-device model and register this run as a live turn
        # (mark_busy) so a model switch waits instead of stopping the server
        # mid-run; end_turn releases it in the drain's finally. ensure_serving
        # itself gives up with a clear error after its busy-wait timeout when a
        # displacing switch cannot proceed (e.g. the parent chat turn holds a
        # DIFFERENT local model busy for as long as this very agent runs).
        # serve_turn releases the mark itself when the run is cancelled mid-load.
        from server.chat.engine.local import LocalAdapter
        from server.local import serving

        try:
            base_url = await serving.serve_turn(model_key, executor=_agent_executor)
        except Exception as e:
            _emit("failed", error=str(e)[:500])
            return AgentResult(
                agent_id=agent_id,
                agent_type=config.agent_type,
                output=f"[Agent Error] On-device model '{model_key}' could not be served: {e}",
                stop_reason="failed",
            )
        _local_turn_marked = True
        adapter = (
            fork_adapter(fork.adapter)
            if fork is not None
            else LocalAdapter(
                model_key=model_key,
                base_url=base_url,
                system_prompt=system,
                thinking_level=effort_label,
                # Only tool-capable local models reach this loop (run_agent gates
                # on supports_tools), and an agent without tools is pointless.
                tools_enabled=True,
                wire_model=serving.wire_model(model_key),
                supports_tool_choice=serving.supports_tool_choice(model_key),
            )
        )

    from server.chat.engine.policy import TurnPolicy
    from server.chat.engine.runner import TurnContext, run_turn
    from server.workspace.state import latch_workspace

    ctx = TurnContext(
        session_id=session_id,
        model_key=model_key,
        # Local plumbing (memory/cost hooks) keys on the model KEY, same as
        # interactive local chat (server/local/route.py).
        model_id=(model_key if _is_local_agent else model_id),
        messages=messages,
        adapter=adapter,
        policy=TurnPolicy(
            max_rounds=config.max_turns,
            deadline_seconds=config.deadline_seconds,
            # Agents must never trigger the parent chat turn's goal-gate
            # evaluator.
            completion_gate=False,
        ),
        loop=loop,
        executor=_agent_executor,
        cost_source=cost_source,
        current_attachments=current_attachments,
        # Offline invariant for local runs: no permission-explainer model.
        tool_exec_model_id=("" if _is_local_agent else model_id),
        # An agent's own agents run on its model.
        agent_model_id=model_id,
        effort_label=effort_label,
        unattended=True,
        turn_scope_id=f"agent:{agent_id}",
        tool_catalog=_tool_catalog,
        tool_scope=access.scope,
        # Round-start checkpoint into the journal, and the report template for
        # whichever limit forces the final round.
        on_round=(journal.checkpoint if journal is not None else None),
        agent_inbox=inbox.read,
        finish_check=with_report_check(config.ends_with_verdict, agent_hooks.stop_check(**who)),
        ask_person=Asker(session_id, agent_id, agent_name or config.agent_type)
        if asks_in_chat
        else None,
        final_round_hint=REPORT_TEMPLATE,
        budget_extension=extension,
        # The spawning turn's latch (latch_workspace inherits it): an unpinned
        # agent's workspace tools are refused once the user lets go of that
        # turn's workspace; a pinned one keeps its root.
        ws_latch=latch_workspace(),
    )

    # Drain run_turn (server/agents/run_frames.py reads its frames) as a task
    # of its own, so the watchdog (server/agents/run_clock.py) can cancel it
    # at the hard end of the run's time while a tool still blocks. The
    # commands the run starts are owned by it (server/tasks/owner.py): a
    # cancel or the deadline stops them too.
    turn_start = time.monotonic()
    frames = RunFrames(
        _emit, config=config, extension=extension, elapsed=lambda: time.monotonic() - turn_start
    )
    owner = f"agent:{agent_id}"

    async def _drain() -> None:
        async for chunk in run_turn(ctx):
            frames.feed(chunk)

    def _salvage(reason: str, error: str = "") -> str:
        return salvage_report(
            reason,
            texts=frames.all_text_parts,
            tools_called=frames.tools_called,
            turns_used=frames.rounds_used,
            error=error,
            agent_id=agent_id,
        )

    _nesting_token = agent_nesting_ctx.set(
        {
            "agent_id": agent_id,
            "depth": depth,
            "team_id": team_id,
            "event_channel": event_channel,
            # A fork cannot start a fork (server/agent_tools/spawn.py).
            "fork": config.agent_type == FORK_TYPE,
        }
    )
    drain = asyncio.ensure_future(run_owned(owner, _drain()))
    watchdog = asyncio.ensure_future(
        watch_deadline(
            drain,
            started=turn_start,
            limit_s=config.deadline_seconds,
            extension=extension,
            clock=time.monotonic,
        )
    )
    out_of_time = False
    try:
        try:
            await drain
        except asyncio.CancelledError:
            this_task = asyncio.current_task()
            cut_by_clock = watchdog.done() and not watchdog.cancelled() and watchdog.result()
            if not cut_by_clock or (this_task is not None and this_task.cancelling()):
                raise
            out_of_time = True
    except asyncio.CancelledError:
        # The run is being killed (Stop, the parent stream closing, a server
        # shutdown). Its commands are stopped, every open call gets an
        # interrupted result, and the record gets a report assembled from
        # what the agent said last and what it ran.
        _stop_owned_work(session_id, owner, wait=False)
        frames.flush_round_text()
        _close_journal(
            journal,
            "cancelled",
            _salvage("cancelled"),
            turns_used=frames.rounds_used,
            usage=frames.final_usage,
            messages=pair_interrupted(ctx.messages, "the run was cancelled"),
        )
        raise
    except Exception as e:
        frames.flush_round_text()
        _close_journal(
            journal,
            "failed",
            _salvage("failed", str(e)),
            turns_used=frames.rounds_used,
            usage=frames.final_usage,
            messages=pair_interrupted(ctx.messages, "the run failed"),
        )
        raise
    finally:
        watchdog.cancel()
        agent_nesting_ctx.reset(_nesting_token)
        frames.flush_round_text()  # catch trailing text with no following usage frame
        if _local_turn_marked:
            from server.local import serving as _serving

            _serving.end_turn()
    if out_of_time:
        # The hard end: the calls that were running get interrupted results
        # with their own ids, and their commands are stopped before the
        # record closes.
        await asyncio.get_running_loop().run_in_executor(
            _agent_executor, _stop_owned_work, session_id, owner
        )
        ctx.messages = pair_interrupted(ctx.messages, "the run reached its time limit")
    rounds_used = frames.rounds_used
    final_usage = frames.final_usage
    tools_called = frames.tools_called
    all_text_parts = frames.all_text_parts
    last_round_text = frames.last_round_text
    error_text = frames.error_text
    cost_capped = frames.cost_capped
    _finalize = frames.finalize

    elapsed = time.monotonic() - turn_start
    # run_turn's own last-round handling (the max_rounds cap, or a deadline
    # hit — both force tools off for that round, see server/chat/engine/
    # runner.py) already produces a best-effort final answer; there is no
    # separate "out of budget, finalize now" call to make here. stopped_early
    # cannot be read off the drained frames (no frame says "this was the
    # capped round"), so it is inferred: the round budget was exhausted, or
    # the wall-clock deadline passed.
    _ext = extension or {}
    _cap = config.max_turns + int(_ext.get("rounds") or 0)
    _deadline_total = (
        float(config.deadline_seconds) + float(_ext.get("seconds") or 0.0)
        if config.deadline_seconds is not None
        else None
    )
    # Its own time: waiting on agents it started does not count (ToolScope.waited).
    _own_elapsed = elapsed - float(_ext.get("waited") or 0.0)
    _time_up = out_of_time or (
        _deadline_total is not None and _own_elapsed >= SOFT_LIMIT_FRACTION * _deadline_total
    )
    # Repeated refused calls ended the run (ToolScope.refused, round_cap).
    _refused_stop = bool(_ext.get("finish"))
    stopped_early = cost_capped or rounds_used >= _cap or _time_up or _refused_stop

    collected_text = "\n\n".join(all_text_parts)
    # The report is the final round's message (the agent's last word is its
    # return value); a terse last message keeps the tail of the earlier notes
    # so a finding stated two rounds back is not lost either way. A report
    # that must end with its verdict (report_checks.py) stands alone.
    report_text = last_round_text
    if not config.ends_with_verdict and len(report_text.strip()) < 300 and len(all_text_parts) > 1:
        earlier = "\n\n".join(all_text_parts[:-1] if last_round_text else all_text_parts)
        if len(earlier) > 2500:
            earlier = "\u2026" + earlier[-2500:]
        report_text = (report_text.strip() + "\n\nEarlier notes:\n" + earlier).strip()
    body_text = _finalize(report_text or collected_text)
    # Every error frame ends the turn (runner.py): the run failed.
    failed = error_text is not None

    structured = None
    if structured_schema is not None and not failed:
        # One-shot structured-output calls on the old provider adapters
        # (server.agents.providers): the chat/engine adapters have no
        # equivalent. See distill_run_output.
        structured, final_usage = await distill_run_output(
            model_key=model_key,
            model_id=model_id,
            system=system,
            messages=ctx.messages,
            final_text=collected_text,
            stopped_early=stopped_early,
            schema=structured_schema,
            config=config,
            usage=final_usage,
            session_id=session_id,
            source=cost_source,
        )

    if failed:
        # Keep every partial note, without another model request or success.
        body_text = _finalize(f"[Agent Error] {error_text}\n\n{collected_text}".strip())
    if stopped_early and not failed:
        if cost_capped:
            stop_reason, reason_text = "cost_cap", "reached the session cost cap"
        elif _time_up:
            stop_reason, reason_text = "deadline", "reached time limit"
        elif _refused_stop and rounds_used < _cap:
            stop_reason, reason_text = "refused_calls", "stopped after repeated refused calls"
        else:
            stop_reason, reason_text = "round_limit", f"reached the round limit ({_cap})"
        stop_note = f"[Agent stopped - {reason_text}]"
        if out_of_time or not body_text.strip():
            # A run cut while a tool ran never wrote its report.
            body_text = salvage_report(
                stop_reason,
                texts=all_text_parts,
                tools_called=tools_called,
                turns_used=rounds_used,
                agent_id=agent_id,
            )
        final_output = f"{stop_note}\n\n{body_text}{inbox.note()}"
        # A limit stop is "killed" (outcome.run_status): its work is partial.
        # The stop reason names the limit for the UI and the parent.
        _emit("killed", turns_used=rounds_used, status="killed", stop_reason=stop_reason)
        _close_journal(
            journal,
            stop_reason,
            final_output,
            turns_used=rounds_used,
            usage=final_usage,
            messages=with_reply(ctx.messages, last_round_text),
        )
        return AgentResult(
            agent_id=agent_id,
            agent_type=config.agent_type,
            output=final_output,
            stop_reason=stop_reason,
            turns_used=rounds_used,
            tools_called=tools_called,
            usage=final_usage,
            structured_output=structured,
        )

    body_text += inbox.note()
    reason = "failed" if failed else "completed"
    status = run_status(reason)
    _emit(status, turn=rounds_used, turns_used=rounds_used, status=status, stop_reason=reason)
    _close_journal(
        journal,
        reason,
        body_text,
        turns_used=rounds_used,
        usage=final_usage,
        messages=with_reply(ctx.messages, last_round_text),
    )
    return AgentResult(
        agent_id=agent_id,
        agent_type=config.agent_type,
        output=body_text,
        stop_reason=reason,
        turns_used=rounds_used,
        tools_called=tools_called,
        usage=final_usage,
        structured_output=structured,
    )
