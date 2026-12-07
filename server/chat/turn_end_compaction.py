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

The summary is of one turn and of one revision of the chat: the one the
turn's history came from. The route binds both to the turn when the turn
gets its history (bind_source): the turn carries its source from there on
(TurnContext.turn_source, kept with a turn that waits on a card), and hands
it back at its end (start). Nothing here looks a turn up by its session, so
a turn that a Clear, a reset or a newer turn replaced can use only its own
source. The summary is stored only while the session still has that
revision (sessions.add_compact_summary), so an edit, a delete, a switch or a
Clear of the chat at any moment after the turn started leaves no row and no
event. Such an operation also stops a summary that runs (cancel), and a
summary whose chat is another revision already is not started. A turn that
does not hold the session's slot at its end starts no summary
(server/chat/engine/runner.py), and an older turn never stops the summary
of a newer one.

The row goes before the first row the summary does not hold
(sessions.place_compact_summary):

- a row after the start of the turn's last model call that is not an
  assistant row (the row keeps that time as ``through``), so a message or a
  report that came after the turn stays after the summary;
- a message from another session, a report or a result that the turn did
  not read (the row names them as ``unread``, unread_rows), so the next
  prompt still holds it, one time.

A row the turn read can come after an unread one, so it is below the
summary too. The row names each row below it that it holds as ``held``
(sessions._held_rows), and the next request leaves those out by id: the
model does not get a result it read, or the turn's own reply, a second time.

What a turn read is a record, not a guess from the time a row came: the ids
of the rows in the history its request carried (the source's ``sent``), the
ids of the rows it took from its inbox, and the tasks whose result it read
with a call of its own (server/chat/engine/midturn_inbox.py). A row that
the last stored summary names as unread and that this turn did not read is
named again, so it stays unread across summaries. The client keeps a row
the summary names when it cuts its history to the last 40 conversation rows
(src/hooks/chatStream/history.ts).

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
import itertools
import logging
import uuid
from typing import NamedTuple

log = logging.getLogger("whisper-studio")

# A turn whose last model call read more prompt tokens than this ends with a
# background summary. User decision 2026-12-06.
TURN_END_TOKENS = 250_000

# The backend rows the model reads as messages (sessions.visible_chat_history).
MODEL_REPORT_ROLES = frozenset({"session_message", "agent_report", "agent_answer", "task_report"})


class TurnSource(NamedTuple):
    """One turn and the history it runs on. Never changed after the bind."""

    # The turn's own id. A continuation of the turn has the same one.
    turn_id: str
    # The order of the binds: a later turn has a larger number.
    seq: int
    # The history_rev of the chat the turn's history is a part of.
    history_rev: int
    # The ids of the rows the model got in that history.
    sent: frozenset[str]


class _Running(NamedTuple):
    seq: int
    task: asyncio.Task


_seq = itertools.count(1)
# The running summary of each session, so a newer one can stop it.
_running: dict[str, _Running] = {}


def sent_ids(history) -> frozenset[str]:
    """The ids of the rows of a request's ``history`` that the model gets:
    the last compact_summary row and the rows after it (the summary stands
    in for every row before it, sessions.visible_chat_history)."""
    rows = [r for r in history or [] if isinstance(r, dict)]
    marks = [i for i, r in enumerate(rows) if r.get("role") == "compact_summary"]
    if marks:
        rows = rows[marks[-1] :]
    return frozenset(r["id"] for r in rows if isinstance(r.get("id"), str) and r["id"])


def bind_source(history_rev, history, *, resumed: TurnSource | None = None) -> TurnSource | None:
    """The source of a turn, made at the moment the turn gets its history
    (POST /api/chat, with the ``history_rev`` and the ``history`` its
    request carries).

    A continuation of a paused turn runs on the messages of that turn, so it
    keeps the source of that turn (``resumed``, kept with the paused turn).
    A continuation with none (the server started again while the card
    waited) runs on the history its own request carries, and gets a source
    of that one.

    A request with no revision count gets no source: its turn gets no
    summary, because nothing says which chat the summary is of."""
    if resumed is not None:
        return resumed
    if isinstance(history_rev, bool) or not isinstance(history_rev, int):
        return None
    return TurnSource(uuid.uuid4().hex, next(_seq), history_rev, sent_ids(history))


def unread_rows(
    history: list[dict],
    *,
    sent: frozenset[str],
    read: frozenset[str],
    tasks_read: frozenset[str],
) -> list[str]:
    """The ids of the stored rows a turn did not read, of those its summary
    would stand in for.

    A message from another session, a report or a result is stored and shown
    at once. The turn read it when its request carried the row (``sent``),
    when it took the row from its inbox (``read``), or when it read the
    result of each task the row reports with a call of its own
    (``tasks_read``). The time a row came says nothing: a row that came
    after the client built its request and before the server got it is
    older than the turn and was not read.

    A row before the last stored summary, or a row below it that it names
    as held, is held by that summary. A row before the oldest stored row of
    the request is outside the history window of the turn and stays where
    it is, unless the last stored summary names it as unread: then it is
    still unread."""
    from server.tasks.delivery import reported_ids

    last = max(
        (i for i, row in enumerate(history) if row.get("role") == "compact_summary"), default=-1
    )
    info = (history[last].get("compactSummary") or {}) if last >= 0 else {}
    carried = info.get("unread")
    carried = set(carried) if isinstance(carried, list) else set()
    held = info.get("held")
    held = set(held) if isinstance(held, list) else set()
    window = next(
        (i for i, row in enumerate(history) if i > last and row.get("id") in sent), last + 1
    )
    ids = []
    for i, row in enumerate(history):
        row_id = row.get("id")
        if i <= last or row.get("role") not in MODEL_REPORT_ROLES or not row_id:
            continue
        if row_id in held:
            continue
        if row_id in sent or row_id in read or (i < window and row_id not in carried):
            continue
        tasks = reported_ids([row])
        if tasks and all(t in tasks_read for t in tasks):
            continue
        ids.append(row_id)
    return ids


def start(
    session_id: str,
    source: TurnSource | None,
    context: list,
    model_key: str,
    prompt_tokens: int,
    since: str,
    *,
    read: frozenset[str] = frozenset(),
    tasks_read: frozenset[str] = frozenset(),
) -> asyncio.Task | None:
    """Start the background summary of the turn ``source`` that ended with
    ``context`` (its whole message list, answer included) when its last
    model call read more than TURN_END_TOKENS prompt tokens. ``since`` is
    when that call started (ISO 8601). ``read`` and ``tasks_read`` are what
    the turn read while it ran (midturn_inbox.rows_read, tasks_read), taken
    by the caller now: the next turn clears them.

    Returns the task, or None when the turn was small enough, has no source
    (bind_source), or is older than the turn whose summary runs."""
    if not session_id or not context or prompt_tokens <= TURN_END_TOKENS or source is None:
        return None
    older = _running.get(session_id)
    if older is not None and not older.task.done():
        if older.seq > source.seq:
            log.info(
                "Background compaction of session %s not started: a newer turn has one", session_id
            )
            return None
        older.task.cancel()
    task = asyncio.create_task(
        _summarize(session_id, context, model_key, prompt_tokens, since, source, read, tasks_read),
        name=f"turn-end-compaction:{session_id}",
    )
    _running[session_id] = _Running(source.seq, task)

    def _forget(done: asyncio.Task) -> None:
        now = _running.get(session_id)
        if now is not None and now.task is done:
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
    running = _running.pop(session_id, None)
    if running is None or running.task.done():
        return False
    running.task.cancel()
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
    source: TurnSource,
    read: frozenset[str],
    tasks_read: frozenset[str],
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
        unread_of=lambda history: unread_rows(
            history, sent=source.sent, read=read, tasks_read=tasks_read
        ),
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
