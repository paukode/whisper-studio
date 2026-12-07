"""The result of an agent run, and the step that settles it.

The turn loop of a run ends in one of four ways: the model answered, a limit
forced the last round, the hard end of the time cut the run, or an error ended
it. ``settle_run`` reads which one it was from the engine and the run's frames
(server/agents/run_frames.py), gets the structured result when the caller asked
for one and the run's limits still allow a paid request, writes the record, and
returns the ``AgentResult``.

The stop reason is the one the engine acted on. A round that the soft time
limit forced is a ``deadline`` stop (TurnContext.deadline_forced), and so is a
cut at the hard end. An answer the model gave by itself is ``completed``, also
when the round that wrote it crossed the soft limit.

The report and the run's notes stay apart. The report is the model's text: a
caller reads the fixed last line of a review or verify report
(server/agents/report_checks.py). The notes are what the runtime says about the
run: the receipt of each message it got (server/agents/inbox.py) and where its
worktree went. A channel with one text gives the notes before the report
(``journal.with_notes``), so the last line of the report stays last.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from server.agents.journal import AgentJournal, close_quietly, salvage_report
from server.agents.outcome import RunStatus, hit_limit, run_status
from server.agents.run_clock import own_time_left, with_reply
from server.agents.runtime_support import distill_run_output


@dataclass
class AgentResult:
    """Result from an agent execution."""

    agent_id: str
    agent_type: str
    # The report: the model's own text, or the one the runtime assembled for a
    # run that never wrote one.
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
    # What the runtime says about the run, apart from the report: the receipt
    # of each message it got and where its worktree went.
    notes: str = ""

    @property
    def status(self) -> RunStatus:
        """completed | killed | failed, from stop_reason (outcome.run_status)."""
        return run_status(self.stop_reason)

    @property
    def stopped_early(self) -> bool:
        """A limit ended the run: its work is partial, so the worktree harvest
        keeps the worktree instead of applying it (see _agent_finished)."""
        return hit_limit(self.stop_reason)

    def add_note(self, note: str) -> None:
        self.notes = f"{self.notes}\n\n{note}" if self.notes else note


async def settle_run(
    *,
    agent_id: str,
    config,
    ctx,
    frames,
    inbox,
    journal: AgentJournal | None,
    emit: Callable,
    extension: dict | None,
    out_of_time: bool,
    started: float,
    clock: Callable[[], float],
    structured_schema: dict | None,
    system: str,
    model_key: str,
    model_id: str,
    session_id: str,
    cost_source: str,
) -> AgentResult:
    """Settle a run whose turn loop ended without a cancel or an exception.
    ``out_of_time``: the watchdog cut it at the hard end of its time.
    ``started`` and ``clock`` are the run's start and its clock."""
    rounds_used = frames.rounds_used
    final_usage = frames.final_usage
    tools_called = frames.tools_called
    all_text_parts = frames.all_text_parts
    last_round_text = frames.last_round_text
    cost_capped = frames.cost_capped

    ext = extension or {}
    cap = config.max_turns + int(ext.get("rounds") or 0)
    # The engine's own last-round handling (the round cap, the soft time limit,
    # the cost cap: each forces a round without tools) already produced a
    # best-effort final answer, so no extra "finalize now" call is made here.
    time_up = out_of_time or bool(ctx.deadline_forced)
    # Repeated refused calls ended the run (ToolScope.refused, round_cap).
    refused_stop = bool(ext.get("finish"))
    stopped_early = cost_capped or rounds_used >= cap or time_up or refused_stop

    collected_text = "\n\n".join(all_text_parts)
    # The report is the final round's message (the agent's last word is its
    # return value); a terse last message keeps the tail of the earlier notes
    # so a finding stated two rounds back is not lost either way. A report
    # that must end with fixed lines (report_checks.py) stands alone.
    report_text = last_round_text
    if not config.report_rule and len(report_text.strip()) < 300 and len(all_text_parts) > 1:
        earlier = "\n\n".join(all_text_parts[:-1] if last_round_text else all_text_parts)
        if len(earlier) > 2500:
            earlier = "…" + earlier[-2500:]
        report_text = (report_text.strip() + "\n\nEarlier notes:\n" + earlier).strip()
    body_text = frames.finalize(report_text or collected_text)
    # Every error frame ends the turn (runner.py): the run failed.
    failed = frames.error_text is not None

    # The moment on the run's clock at which its own time ends: one value
    # for every paid request the settle step makes.
    deadline = None
    if config.deadline_seconds is not None:
        deadline = clock() + own_time_left(started, config.deadline_seconds, extension, clock)

    structured = None
    if structured_schema is not None and not failed and not out_of_time:
        # One-shot structured-output calls on the old provider adapters
        # (server.agents.providers): the chat/engine adapters have no
        # equivalent. They are paid requests of this run, so each one starts
        # only inside the run's time and the session's cost cap.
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
            deadline=deadline,
            clock=clock,
        )

    notes = inbox.note()
    if failed:
        # Keep every partial note, without another model request or success.
        body_text = frames.finalize(
            f"[Agent Error] {frames.error_text}\n\n{collected_text}".strip()
        )
        stop_reason = "failed"
    elif not stopped_early:
        stop_reason = "completed"
    else:
        if cost_capped:
            stop_reason, reason_text = "cost_cap", "reached the session cost cap"
        elif time_up:
            stop_reason, reason_text = "deadline", "reached time limit"
        elif refused_stop and rounds_used < cap:
            stop_reason, reason_text = "refused_calls", "stopped after repeated refused calls"
        else:
            stop_reason, reason_text = "round_limit", f"reached the round limit ({cap})"
        if out_of_time or not body_text.strip():
            # A run cut while a tool ran never wrote its report.
            body_text = salvage_report(
                stop_reason,
                texts=all_text_parts,
                tools_called=tools_called,
                turns_used=rounds_used,
                agent_id=agent_id,
            )
        body_text = f"[Agent stopped - {reason_text}]\n\n{body_text}"

    # A limit stop is "killed" (outcome.run_status): its work is partial. The
    # stop reason names the limit for the UI and the parent.
    status = run_status(stop_reason)
    if status == "killed":
        emit("killed", turns_used=rounds_used, status=status, stop_reason=stop_reason)
    else:
        emit(
            status, turn=rounds_used, turns_used=rounds_used, status=status, stop_reason=stop_reason
        )
    close_quietly(
        journal,
        stop_reason,
        body_text,
        notes=notes,
        turns_used=rounds_used,
        usage=final_usage,
        messages=with_reply(ctx.messages, last_round_text),
    )
    return AgentResult(
        agent_id=agent_id,
        agent_type=config.agent_type,
        output=body_text,
        stop_reason=stop_reason,
        turns_used=rounds_used,
        tools_called=tools_called,
        usage=final_usage,
        structured_output=structured,
        notes=notes,
    )
