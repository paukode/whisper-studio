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

The row's timestamp is the start of the turn's last model call. The row goes
before the first row after that time that is not an assistant row
(sessions.place_compact_summary), so a message or a report that came after
the turn stays after the summary and is never hidden behind it.

A new turn does not wait for the summary and does not stop it: a turn that
starts first runs on the history as it is, and the summary still lands at
its place for the turns after it. A newer turn-end summary of the same
session stops an older one that is still running (the newer one is the one
the next turn starts from). A summary that fails changes nothing; the log
and the session's compaction record have the reason.

An edit, a delete, a switch or a Clear of the chat
(server/infrastructure/session_versions_routes.py) stops a running summary
(cancel): it holds turns that are no longer in the chat. A summary that
finishes after such an operation is not stored either: the store compares
the session's history_rev with the one read when the summary started
(sessions.add_compact_summary).

Inside a turn, compaction starts at 90% of the model's input budget instead
(windows.COMPACT_TRIGGER_FRACTION): a summary in the middle of a task loses
detail the task still needs.
"""

from __future__ import annotations

import asyncio
import logging

log = logging.getLogger("whisper-studio")

# A turn whose last model call read more prompt tokens than this ends with a
# background summary. User decision 2026-12-06.
TURN_END_TOKENS = 250_000

# The running summary of each session, so a newer one can stop it.
_running: dict[str, asyncio.Task] = {}


def start(
    session_id: str, context: list, model_key: str, prompt_tokens: int, since: str
) -> asyncio.Task | None:
    """Start the background summary of a turn that ended with ``context``
    (its whole message list, answer included) when its last model call read
    more than TURN_END_TOKENS prompt tokens. ``since`` is when that call
    started (ISO 8601), the summary row's timestamp. Returns the task, or
    None when the turn was small enough."""
    if not session_id or not context or prompt_tokens <= TURN_END_TOKENS:
        return None
    older = _running.pop(session_id, None)
    if older is not None and not older.done():
        older.cancel()
    task = asyncio.create_task(
        _summarize(session_id, context, model_key, prompt_tokens, since),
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


async def _summarize(
    session_id: str, context: list, model_key: str, prompt_tokens: int, since: str
) -> None:
    from server.chat.compaction import CompactionError, compact_on_request
    from server.infrastructure.session_store import new_row_id
    from server.infrastructure.sessions import add_compact_summary, history_rev_of

    # The chat's revision before the summary: a versions operation that
    # changes the chat while the summary runs makes the store refuse it.
    history_rev = await history_rev_of(session_id)
    if history_rev is None:
        return
    try:
        summary, before, after = await compact_on_request(
            context, model_key, session_id, trigger="turn-end"
        )
    except CompactionError:
        # compact_on_request logged the reason and wrote the compaction record.
        return
    # The id is given here, before the live publish, so the client's copy
    # of the row and the stored row have the same one.
    row = {
        "id": new_row_id(),
        "role": "compact_summary",
        "content": summary,
        "timestamp": since,
        "compactSummary": {
            "note": "",
            "messages": len(context),
            "before_chars": before,
            "after_chars": after,
            "background": True,
            "before_tokens": prompt_tokens,
        },
    }
    if not await add_compact_summary(session_id, row, history_rev=history_rev):
        log.info(
            "Background compaction of session %s dropped: the session is gone or its chat changed",
            session_id,
        )
        return
    from server.agents.event_bus import event_bus

    event_bus.publish(
        session_id, {"type": "compact_summary", "row": row, "history_rev": history_rev}
    )
