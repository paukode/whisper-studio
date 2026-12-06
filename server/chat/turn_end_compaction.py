"""Compaction at the end of a long chat turn, in the background.

A chat turn whose last model call read more than TURN_END_TOKENS prompt
tokens (the number the composer's context readout shows) ends as usual:
[DONE] goes out and the session is free for the next message. Then one
summary of the turn's whole context runs in the background: the history the
turn started from, its tool calls and results, and its answer
(compaction.compact_on_request, trigger "turn-end"). The summary becomes a
compact_summary row, the row /compact writes, so the next turn starts from
it (visible_chat_history). The row is also the session's note that the
compaction happened: it is stored in the session and sent on the session's
event channel, and the chat shows it as "Compacted in the background".

The summary is of one revision of the chat: the one the turn's history came
from. The route notes it when the turn gets its history (bind_source), with
the time. The summary is stored only while the session still has that
revision (sessions.add_compact_summary), so an edit, a delete, a switch or a
Clear of the chat at any moment after the turn started leaves no row and no
event. Such an operation also stops a summary that runs (cancel), and a
summary whose chat is another revision already is not started.

The row goes before the first row the summary does not hold
(sessions.place_compact_summary):

- a row after the start of the turn's last model call that is not an
  assistant row (the row keeps that time as ``through``), so a message or a
  report that came after the turn stays after the summary;
- a message from another session, a report or a result that was stored
  while the turn ran and that the turn did not read from its inbox (the row
  names them as ``unread``), so the next prompt still holds it, one time.

The row's own timestamp is the time it is stored, held between the times of
the rows around it: the times of the stored rows agree with their order.

A new turn does not wait for the summary and does not stop it: a turn that
starts first runs on the history as it is, and the summary still lands at
its place for the turns after it. A newer turn-end summary of the same
session stops an older one that is still running (the newer one is the one
the next turn starts from). A summary that fails changes nothing; the log
and the session's compaction record have the reason.

A summary by a cloud model is paid for. It does not start when the session
or the daily spend cap is reached (server/costs/budget.py), checked right
before the call. A summary by a model on this Mac costs nothing and always
runs.

Inside a turn, compaction starts at 90% of the model's input budget instead
(windows.COMPACT_TRIGGER_FRACTION): a summary in the middle of a task loses
detail the task still needs.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import NamedTuple

log = logging.getLogger("whisper-studio")

# A turn whose last model call read more prompt tokens than this ends with a
# background summary. User decision 2026-12-06.
TURN_END_TOKENS = 250_000

# The running summary of each session, so a newer one can stop it.
_running: dict[str, asyncio.Task] = {}


class _Source(NamedTuple):
    """Where the history of a session's turn came from."""

    # The history_rev of the chat that history is a part of.
    history_rev: int
    # When the turn got it (ISO 8601): a row stored later was not in it.
    started_at: str


# Session id -> the source of the turn that runs, or that waits on a card.
_sources: dict[str, _Source] = {}


def bind_source(session_id: str, history_rev, *, new_turn: bool = True) -> None:
    """Note the revision of the chat a turn's history came from, at the
    moment the turn gets that history (POST /api/chat, with the
    ``history_rev`` the client held when it built the request).

    A continuation of a paused turn (``new_turn`` False) runs on the
    messages of that turn, so the note of that turn stays. A continuation
    with no note (the server started again while the card waited) runs on
    the history its own request carries, and notes that one.

    A request with no revision count leaves no note: its turn gets no
    summary, because nothing says which chat the summary is of."""
    if not session_id or (not new_turn and session_id in _sources):
        return
    if isinstance(history_rev, bool) or not isinstance(history_rev, int):
        _sources.pop(session_id, None)
        return
    _sources[session_id] = _Source(history_rev, datetime.now(UTC).isoformat())


def start(
    session_id: str, context: list, model_key: str, prompt_tokens: int, since: str
) -> asyncio.Task | None:
    """Start the background summary of a turn that ended with ``context``
    (its whole message list, answer included) when its last model call read
    more than TURN_END_TOKENS prompt tokens. ``since`` is when that call
    started (ISO 8601). Returns the task, or None when the turn was small
    enough or has no noted source (bind_source). The note is used one time:
    the turn ended."""
    source = _sources.pop(session_id, None)
    if not session_id or not context or prompt_tokens <= TURN_END_TOKENS or source is None:
        return None
    from server.chat.engine import midturn_inbox

    # What the turn read from its inbox, taken now: the next turn clears it.
    read = midturn_inbox.reports_read(session_id)
    older = _running.pop(session_id, None)
    if older is not None and not older.done():
        older.cancel()
    task = asyncio.create_task(
        _summarize(session_id, context, model_key, prompt_tokens, since, source, read),
        name=f"turn-end-compaction:{session_id}",
    )
    _running[session_id] = task

    def _forget(done: asyncio.Task) -> None:
        if _running.get(session_id) is done:
            _running.pop(session_id, None)
        if not done.cancelled() and done.exception() is not None:
            log.error(
                "Background compaction of session %s failed",
                session_id,
                exc_info=done.exception(),
            )

    task.add_done_callback(_forget)
    log.info(
        "Turn ended at %d prompt tokens (over %d): background compaction of session %s",
        prompt_tokens,
        TURN_END_TOKENS,
        session_id,
    )
    return task


def cancel(session_id: str) -> bool:
    """Stop the session's running background summary. True when one ran."""
    task = _running.pop(session_id, None)
    if task is None or task.done():
        return False
    task.cancel()
    log.info("Background compaction of session %s stopped: the chat changed", session_id)
    return True


def _cap_reached(session_id: str, model_key: str) -> str:
    """Why a paid summary must not start: the message of the spend cap that
    is reached, or "" (also for a summary by a model on this Mac)."""
    from server.chat.compaction import summary_runs_on_device
    from server.costs.budget import check_budget

    if summary_runs_on_device(model_key):
        return ""
    over = check_budget(session_id)
    return over.message if over else ""


def _record_not_started(session_id: str, context: list, reason: str) -> None:
    """The session's compaction record says why no summary was made."""
    from server.chat.compaction import estimate_message_size
    from server.chat.compaction_log import record_end, record_start

    size = estimate_message_size(context)
    record_start(session_id, trigger="turn-end", before_chars=size)
    record_end(session_id, outcome="unchanged", after_chars=size, detail=reason)


async def _summarize(
    session_id: str,
    context: list,
    model_key: str,
    prompt_tokens: int,
    since: str,
    source: _Source,
    read: frozenset[str],
) -> None:
    from server.chat.compaction import CompactionError, compact_on_request
    from server.infrastructure.session_store import new_row_id
    from server.infrastructure.sessions import add_compact_summary, history_rev_of

    # The chat is another revision already (or the session is gone): the
    # store would refuse the row, so no summary is made.
    if await history_rev_of(session_id) != source.history_rev:
        log.info("Background compaction of session %s not started: its chat changed", session_id)
        return
    # Right before the call that costs: the turn's own usage is recorded.
    cap = await asyncio.to_thread(_cap_reached, session_id, model_key)
    if cap:
        log.info("Background compaction of session %s not started: %s", session_id, cap)
        _record_not_started(session_id, context, cap)
        return
    try:
        summary, before, after = await compact_on_request(
            context, model_key, session_id, trigger="turn-end"
        )
    except CompactionError:
        # compact_on_request logged the reason and wrote the compaction record.
        return
    # The id is given here, before the live publish, so the client's copy
    # of the row and the stored row have the same one. The store gives the
    # row its time and the rows it does not hold.
    row = {
        "id": new_row_id(),
        "role": "compact_summary",
        "content": summary,
        "compactSummary": {
            "note": "",
            "messages": len(context),
            "before_chars": before,
            "after_chars": after,
            "background": True,
            "before_tokens": prompt_tokens,
            "through": since,
        },
    }
    stored = await add_compact_summary(
        session_id,
        row,
        history_rev=source.history_rev,
        started_at=source.started_at,
        read=read,
    )
    if stored is None:
        log.info(
            "Background compaction of session %s dropped: the session is gone or its chat changed",
            session_id,
        )
        return
    from server.agents.event_bus import event_bus

    event_bus.publish(
        session_id,
        {"type": "compact_summary", "row": stored, "history_rev": source.history_rev},
    )
