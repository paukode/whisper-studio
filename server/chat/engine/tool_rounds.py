"""The tool phase of a round: the model's calls, run through the safety gate.

The round loop (runner.py) streams one provider round; when that round ended
with tool calls, ``run_tool_round`` does everything between those calls and
the next round. It starts the batch (execute_tool_batch) and, while the batch
runs, relays the agent event bus to the client as team_progress frames; it
gates the finished states (process_tool_results, which also decides the size
of each result once, server/chat/result_store.py) and sends the frames they
produced; it stashes a turn that stopped for an approval or a question in the paused store; and on the way to the next round
it appends the results to the message list and compacts the conversation
once it has grown past the threshold. The loop keeps
the exits: it ends the stream when the phase reports a pause or no result to
send back.

Every tool result flows through execute_tool_batch and process_tool_results
(server/tool_executor.py): this module relays what they return and never
reads tool output itself. The frames it yields belong to the SSE vocabulary
pinned by tests/golden_fixtures.

runner.py imports this module; nothing here imports the runner.
"""

import asyncio
import contextvars
import logging
import time
from dataclasses import dataclass, field

from server.chat import stream_slot
from server.utils import ndjson_dumps

from .cache_watch import latch_key
from .context import TurnContext
from .pause import paused_sessions

log = logging.getLogger("whisper-studio")


@dataclass
class ToolRound:
    """What the round loop needs once the round's tool calls have run.
    ``run_tool_round`` fills it in as the phase progresses; it is complete
    when the generator is exhausted."""

    # The message list the next round continues from: the one handed in, or
    # the compacted list that replaced it.
    messages: list = field(default_factory=list)
    # The tool_result blocks the batch produced, in request order. Empty
    # means there is nothing to send back and the loop ends the stream.
    tool_results: list = field(default_factory=list)
    # An approval-gated tool or a question stopped the turn: its state is in
    # the paused store, and the loop ends the stream marked paused.
    paused: bool = False


def _route_event(ev: dict) -> dict | None:
    """Agent-runtime events become team_progress frames; typed events
    delivered by the long-lived session stream are skipped to prevent
    double delivery."""
    if ev.get("type") in (
        "cron_event",
        "task_event",
        "cron_progress",
        "session_message",
        # A finished agent's report row (server/tasks/events.py
        # emit_agent_report): the session stream delivers it, and relabelled
        # here it failed the team_progress schema while a turn waited on it.
        "agent_report",
        # A workflow's own events reach the UI two other ways: the run
        # card's per-run EventSource for live progress, and a task_event
        # (above) for the terminal outcome. Without this they were
        # relabelled as team_progress mid-batch, which renders a detached
        # workflow as if it were this turn's subagent team.
        "workflow_event",
    ):
        return None
    if ev.get("type") == "tool_step":
        # The step of a Browser call that runs now (server/preview/batch.py).
        return {"tool_step": {k: v for k, v in ev.items() if k != "type"}}
    return {"team_progress": ev}


async def run_tool_round(
    ctx: TurnContext,
    messages: list,
    tool_uses: list,
    outcome: ToolRound,
    *,
    tool_schemas: dict,
    scope_id: str,
    round_num: int,
    tools: list | None = None,
    core_count: int | None = None,
):
    """Yield the SSE strings of one round's tool phase.

    ``ctx`` is the turn's TurnContext. ``messages`` is the live
    message list, with the round's assistant content (the one holding
    ``tool_uses``) already appended. ``tools`` and ``core_count`` are the
    tools array the round sent, for a fork started in the batch
    (server/agents/fork.py). ``scope_id`` keys the turn-scoped
    stores (the paused store, the auto-mode breaker, the loop guard).
    ``outcome`` is filled in as the phase progresses. Closing the generator
    mid-phase (the turn torn down by a Stop or a closed tab) cancels a tool
    batch still running."""
    from server.agents.event_bus import event_bus as _agent_event_bus
    from server.chat.attachment_context import ensure_attachments_present
    from server.chat.compaction import (
        compact_messages_with_claude,
        estimate_message_size,
        limit_tool_pictures,
        summary_held,
        thresholds_for,
    )
    from server.chat.tool_pool import _is_tool_concurrent_safe
    from server.tool_executor import execute_tool_batch, process_tool_results

    session_id = ctx.session_id
    outcome.messages = messages

    _agent_channel = ctx.event_channel or session_id
    _event_queue = _agent_event_bus.subscribe(_agent_channel)
    # The batch runs in its own context copy: a blocking wait in it reads how
    # this turn bounds it (server/tasks/wait.py::WaitBounds), and a child
    # turn a tool starts sets its own.
    from server.tasks.wait import WaitBounds, wait_bounds

    _batch_context = contextvars.copy_context()
    _batch_context.run(
        wait_bounds.set,
        WaitBounds(
            inbox_session=session_id if ctx.midturn_inbox else "",
            deadline=ctx.wait_deadline,
            scoped=ctx.tool_scope is not None,
        ),
    )
    # Which file reads still have their result in this conversation: a repeat
    # read of one gets a sentence, not the content again (server/file_state.py).
    from server import file_state

    _batch_context.run(file_state.reads_in_context.set, file_state.reads_in_messages(messages))
    # The turn a skill call runs in: the scope its allowed-tools grants are
    # kept under, and the skill the user asked for (server/skill_invoke.py).
    from server.skill_invoke import SkillTurn, skill_turn

    _batch_context.run(skill_turn.set, SkillTurn(scope_id=scope_id, user_skill=ctx.user_skill))
    # A background agent started here asks in this chat (agent_asks.py).
    from server.approval.agent_asks import started_from_chat

    _batch_context.run(started_from_chat.set, ctx.midturn_inbox)
    # The request this round sent, for an Agent call with fork true.
    from server.agents.fork import ForkSource, fork_source

    if tools is not None:
        _batch_context.run(
            fork_source.set,
            ForkSource(
                adapter=ctx.adapter, tools=tools, core_count=core_count, messages=list(messages)
            ),
        )
    _batch_task = asyncio.create_task(
        execute_tool_batch(
            tool_uses,
            tool_schemas=tool_schemas,
            is_concurrent_safe=_is_tool_concurrent_safe,
            loop=ctx.loop,
            executor=ctx.executor,
            transcript=ctx.transcript,
            attachments=ctx.current_attachments,
            session_id=session_id,
            session_denials=ctx.session_denials,
            model_id=ctx.model_id if ctx.tool_exec_model_id is None else ctx.tool_exec_model_id,
            agent_model_id=ctx.agent_model_id,
            plan_mode=ctx.plan_mode,
            mode=ctx.mode,
            # Agents inherit the turn's clamped thinking level. The
            # Ultracode switch goes along for ToolSearch only, so a search
            # sees the same catalog as the round's tools array.
            effort_label=ctx.effort_label,
            ultracode=ctx.ultracode,
            unattended=ctx.unattended,
            guard_scope=scope_id,
            event_channel=ctx.event_channel,
            workspace_latch=ctx.ws_latch,
            tool_scope=ctx.tool_scope,
        ),
        context=_batch_context,
    )
    _gate_task: asyncio.Task | None = None

    async def _relay(task: asyncio.Task):
        """The frames of the events published while ``task`` runs."""
        while not task.done():
            try:
                _ev = await asyncio.wait_for(_event_queue.get(), timeout=0.05)
            except TimeoutError:
                continue
            _payload = _route_event(_ev)
            if _payload is not None:
                yield f"data: {ndjson_dumps(_payload)}\n\n"
        while not _event_queue.empty():
            _payload = _route_event(_event_queue.get_nowait())
            if _payload is not None:
                yield f"data: {ndjson_dumps(_payload)}\n\n"

    try:
        try:
            async for _frame in _relay(_batch_task):
                yield _frame
            states = _batch_task.result()
            # The gate runs pre-approved actions (a command, the steps of a
            # Browser call), so what they publish is relayed live too.
            card_calls: dict[str, str] = {}
            _gate_task = asyncio.create_task(
                process_tool_results(
                    states,
                    session_approvals=ctx.session_approvals,
                    config=ctx.session_config,
                    model_id=(
                        ctx.model_id if ctx.tool_exec_model_id is None else ctx.tool_exec_model_id
                    ),
                    recent_messages=[m for m in messages if m.get("role") == "assistant"][-3:],
                    mode=ctx.mode,
                    # The auto-mode breaker keys on the turn scope (like the
                    # goal store); the classifier and explainer bill to the
                    # chat session.
                    session_id=scope_id,
                    cost_session_id=session_id,
                    unattended=ctx.unattended,
                    # Pre-approved actions run in there, under the batch's latch.
                    workspace_latch=ctx.ws_latch,
                    ask_person=ctx.ask_person,
                    slot_token=ctx.slot_token,
                    card_calls=card_calls,
                ),
            )
            async for _frame in _relay(_gate_task):
                yield _frame
            (
                tool_results,
                sse_events,
                has_pending_approval,
                has_user_question,
            ) = _gate_task.result()
        finally:
            _agent_event_bus.unsubscribe(_agent_channel, _event_queue)

        outcome.tool_results = tool_results

        if has_user_question or has_pending_approval:
            outcome.paused = True
            if not stream_slot.owns(scope_id, ctx.slot_token):
                return
            # Publish before yielding any card: its answer can arrive as
            # soon as the client sees it. No yield separates the slot check
            # from this write, and no later write can resurrect the pause.
            paused_sessions[scope_id] = {
                "slot_token": ctx.slot_token,
                "messages": list(messages),
                "pending_tool_results": list(tool_results),
                "card_calls": card_calls,
                "provider": ctx.adapter.provider,
                # When the model last spoke: a card answered an hour or more
                # later finds no prompt cache, and the continuation then
                # clears old tool results (compaction.clear_idle_tool_results).
                "paused_at": time.time(),
                # The continuation is the same turn: it keeps the source the
                # route bound (server/chat/turn_end_compaction.py).
                "turn_source": ctx.turn_source,
                # The adapter holds what the turn latched at its start (model
                # id, effort, output limit, system text). The continuation
                # reuses it while the settings below still hold, so answering
                # a card does not rebuild the system text and end the cache
                # of every earlier round (server/chat/routes.py).
                "latched": (
                    ctx.adapter,
                    latch_key(
                        model_key=ctx.model_key,
                        effort_label=ctx.effort_label,
                        ultracode=ctx.ultracode,
                        plan_mode=ctx.plan_mode,
                        mode=ctx.mode,
                        ws_path=ctx.ws_path,
                    ),
                ),
            }

        for evt in sse_events:
            if outcome.paused and not stream_slot.owns(scope_id, ctx.slot_token):
                return
            yield f"data: {evt}\n\n"
        if outcome.paused:
            return

        log.info("Round %d: %d tool results, continuing loop", round_num, len(tool_results))

        if not tool_results:
            return

        messages.append({"role": "user", "content": tool_results})
        # Too many pictures from tools in one request: the oldest go. This is
        # the one step that changes earlier results while a turn runs, and
        # only once the request holds more than MAX_TOOL_PICTURES of them.
        messages = limit_tool_pictures(messages, ctx.model_key)

        # Proactive compaction: char estimate, supplemented by TOKEN truth
        # (the per-round usage crossed COMPACT_NUDGE_FRACTION of the window).
        from server.chat.loop_hints import should_nudge_compaction

        # The token count is the truth. When it alone asks for compaction, the
        # estimate missed something, so clearing by the estimate is not enough.
        over_estimate = (
            estimate_message_size(messages, ctx.model_key) > thresholds_for(ctx.model_key)[0]
        )
        over_tokens = should_nudge_compaction(scope_id)
        _trigger = "pressure" if over_estimate else "token-pressure"
        if (over_estimate or over_tokens) and not summary_held(
            session_id, messages, ctx.model_key, _trigger
        ):
            # An LLM summarization call sits between rounds here; without a
            # frame the wait reads as a mid-turn hang.
            yield f"data: {ndjson_dumps({'status': 'Compacting conversation context...'})}\n\n"
            # A failed summary here does not end the turn: compaction returns
            # the history as it was and the turn goes on. Only a real
            # overflow is terminal (runner.py).
            compacted = await compact_messages_with_claude(
                messages,
                ctx.model_id,
                session_id=session_id,
                model_key=ctx.model_key,
                trigger=_trigger,
            )
            messages = compacted
            # Restore any attachment the summary swallowed. The REACTIVE
            # path (the prompt-too-long rescue in runner.py) deliberately
            # does not re-inject (it must shrink; AnalyzeDocument has
            # session-wide access as the fallback).
            messages = ensure_attachments_present(messages, session_id, model_key=ctx.model_key)
        outcome.messages = messages
    finally:
        # Torn down mid-phase (Stop / tab-close): cancel a tool batch still
        # running. A batch that finished is left alone.
        if not _batch_task.done():
            _batch_task.cancel()
        if _gate_task is not None and not _gate_task.done():
            _gate_task.cancel()
