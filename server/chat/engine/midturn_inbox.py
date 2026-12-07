"""Per-session inbox for text that reaches a chat turn while it is running.

A NEW turn (not an approval continuation) that arrives at POST /api/chat while
the session is already streaming is delivered here: a user typing "stop, just
give me what you have" or extra context mid-run wants the RUNNING turn to take
it into account, the way Claude Code folds a message sent mid-turn into the turn
that's already in flight instead of starting a separate one.

Three producers push here:

- server/chat/routes.py, with the user's text (kind ``user``);
- server/agents/wake.py, with agent reports that land while a chat turn is
  live (kind ``agent_report``);
- server/tasks/wake.py, with the result of a background command the chat
  started (kind ``task_report``).

The runner frames reports and results as data, never as something the user
said.

Exactly one consumer drains it: the user-facing chat turn that owns the
session's busy slot (``TurnContext.midturn_inbox``). Subagents, cron
and wake turns share the chat session id but never read or wait on it.
run_turn drains it once per round and folds the text into the live message
list, persisted like every other mid-turn reminder.

Lifecycle, driven by the slot owner:

- a fresh chat turn claims the slot and clears whatever is left: every older
  entry is already in the history the client sent with this turn;
- an approval continuation keeps the entries, since it is the same turn;
- the runner closes the inbox at its final look (``close_if_empty``, then
  ``close_and_take`` on every exit that reads no more), with no await in
  between, so a push that comes after it is refused and the caller starts
  the next turn instead of queueing text that nobody will read. What was
  accepted but never read is handed on: agent reports and command results
  get a wake turn, and a user message is announced as unanswered;
- a turn that is stopped or disconnected clears it, as does /reset.

The reader says which turn it is (``turn``: the token it claimed the
session's slot with, server/chat/stream_slot.py). A turn that does not hold
the slot any more (a reset, a stale reclaim or a newer turn took it) reads
nothing and closes nothing: what is queued belongs to the turn that holds
the slot now.

The inbox also keeps what the turn read, from the fresh turn's start through
its continuations: the ids of the report and result rows it took from here
(``rows_read``), and the tasks whose result it read with a call of its own
(``tasks_read``, noted by server/tasks/delivery.py). The summary of a long
turn uses both: a row the turn did not read stays after the summary
(server/chat/turn_end_compaction.py).

A turn that ends before its round loop runs (a failed or cancelled local
model load, a setup error, a refusal) takes the same last look
(``close_and_announce``) right before its [DONE].
"""

import threading
from typing import NamedTuple

USER = "user"
AGENT_REPORT = "agent_report"
TASK_REPORT = "task_report"


class Entry(NamedTuple):
    kind: str
    text: str
    # The payload behind an agent_report or task_report entry, so what the
    # turn never read can still be handed to a wake turn.
    payload: dict | None = None


_lock = threading.Lock()
_inboxes: dict[str, list[Entry]] = {}
# Sessions whose running turn has taken its last look at the inbox.
_closed: set[str] = set()
# Session id -> the ids of the report and result rows its turn read here.
_read: dict[str, set[str]] = {}
# Session id -> the tasks whose result its turn read with a call of its own.
_tasks_read: dict[str, set[str]] = {}
# A reader that is no turn (a wait that looks for a message of the user).
ANY = object()


def _owns(session_id: str, turn) -> bool:
    from server.chat import stream_slot

    return stream_slot.owns(session_id, turn)


def _row_ids(payload: dict | None) -> list[str]:
    """The ids of the chat rows a report payload stands for: the producer
    puts them in ``row_ids`` (server/tasks/wake.py, server/tasks/events.py)."""
    ids = payload.get("row_ids") if isinstance(payload, dict) else None
    return [i for i in ids if isinstance(i, str) and i] if isinstance(ids, list) else []


def push(session_id: str, text: str, kind: str = USER, payload: dict | None = None) -> bool:
    """Queue text for the turn currently running in ``session_id``.

    Returns False when that turn is ending and no longer reads the inbox; the
    caller must then treat the session as idle. A blank text needs no
    delivery and is not queued, but still returns True."""
    text = (text or "").strip()
    if not session_id:
        return False
    with _lock:
        if session_id in _closed:
            return False
        if text:
            _inboxes.setdefault(session_id, []).append(Entry(kind, text, payload))
        return True


def drain(session_id: str, turn=None) -> list[Entry]:
    """Return and clear every entry queued for this session, in order. The
    running chat turn is the one reader (server/chat/engine/runner.py), so
    the reports and results it takes here are delivered
    (server/tasks/delivery.py) and their rows are noted (rows_read). A turn
    that does not hold the session's slot gets nothing."""
    with _lock:
        if not _owns(session_id, turn):
            return []
        entries = _inboxes.pop(session_id, [])
        for entry in entries:
            if entry.kind != USER:
                _read.setdefault(session_id, set()).update(_row_ids(entry.payload))
    reports = [e.payload for e in entries if e.kind != USER and e.payload]
    if reports:
        from server.tasks import delivery

        delivery.read_from_inbox(session_id, reports)
    return entries


def rows_read(session_id: str) -> frozenset[str]:
    """The ids of the agent_report and task_report rows this session's turn
    read from its inbox."""
    with _lock:
        return frozenset(_read.get(session_id, ()))


def note_tasks_read(session_id: str, task_ids) -> None:
    """The turn that holds the session's slot read the results of
    ``task_ids`` (server/tasks/delivery.py mark_read). With no turn on the
    slot nothing is noted: a wake turn is not the chat's turn."""
    from server.chat import stream_slot

    ids = {str(t) for t in task_ids or [] if t}
    with _lock:
        if ids and session_id in stream_slot.active_streams:
            _tasks_read.setdefault(session_id, set()).update(ids)


def tasks_read(session_id: str) -> frozenset[str]:
    """The tasks whose result this session's turn read: from its inbox, in
    the history it started with, or with a call of its own."""
    with _lock:
        return frozenset(_tasks_read.get(session_id, ()))


def has_pending(session_id: str, turn=ANY) -> bool:
    with _lock:
        if turn is not ANY and not _owns(session_id, turn):
            return False
        return bool(_inboxes.get(session_id))


def has_user_message(session_id: str, turn=ANY) -> bool:
    """Whether a message the user sent is waiting. Agent reports and command
    results do not count: only the user's own words make the running chat
    turn stop a round that has not answered yet (server/chat/engine/runner.py)."""
    with _lock:
        if turn is not ANY and not _owns(session_id, turn):
            return False
        return any(e.kind == USER for e in _inboxes.get(session_id, ()))


def close_if_empty(session_id: str, turn=None) -> bool:
    """Close the inbox when nothing is pending; False means something landed
    and the turn should read it before it ends. For a turn that does not
    hold the session's slot nothing is pending and nothing is closed."""
    with _lock:
        if not _owns(session_id, turn):
            return True
        if _inboxes.get(session_id):
            return False
        _closed.add(session_id)
        return True


def close_and_take(session_id: str, turn=None) -> list[Entry]:
    """Stop accepting pushes and return what was queued but never read. A
    turn that does not hold the session's slot closes and takes nothing."""
    with _lock:
        if not _owns(session_id, turn):
            return []
        _closed.add(session_id)
        return _inboxes.pop(session_id, [])


def reopen(session_id: str) -> None:
    """Accept pushes again (a turn claimed the slot, or the slot was freed)."""
    with _lock:
        _closed.discard(session_id)


def clear(session_id: str) -> None:
    """Drop every queued entry and what the turn read, and reopen: a fresh
    turn, a Stop, or /reset."""
    with _lock:
        _inboxes.pop(session_id, None)
        _read.pop(session_id, None)
        _tasks_read.pop(session_id, None)
        _closed.discard(session_id)


UNANSWERED = (
    "Your message reached this turn as it was ending, so it was not answered. "
    "Send a follow-up to get a reply."
)


def close_and_announce(session_id: str, turn=None) -> list[str]:
    """Close the chat turn's inbox for good and hand on what it accepted but
    never read: agent reports get a wake turn (server/agents/wake.py) and
    command results ask the app for one (server/tasks/wake.py), the same as a
    push the closed inbox refuses, and a message the user sent is
    announced as unanswered, on the stream and in the notifications, instead
    of going quiet on the composer's promise. Returns the SSE frames to send
    before the turn's [DONE]. Synchronous on purpose: nothing may reach the
    inbox between the close and the hand-on. A push after it is refused.
    A turn that does not hold the session's slot hands nothing on."""
    import logging

    log = logging.getLogger("whisper-studio")
    left = close_and_take(session_id, turn)
    reports = [e.payload for e in left if e.kind == AGENT_REPORT and e.payload]
    if reports:
        try:
            from server.agents import wake

            how = wake.deliver_unread(session_id, reports)
            log.info("Unread agent reports at turn end (session %s): %s", session_id, how)
        except Exception as e:  # noqa: BLE001 - the reports are rows in the chat already
            log.warning("Unread agent reports not handed on (session %s): %s", session_id, e)
    results = [e.payload for e in left if e.kind == TASK_REPORT and e.payload]
    if results:
        from server.tasks import wake as task_wake

        task_wake.deliver_unread(session_id, results)
        log.info("Unread command results at turn end (session %s): wake asked", session_id)
    if not any(e.kind == USER for e in left):
        return []
    log.info("Mid-turn message left unanswered at turn end (session %s)", session_id)
    try:
        from server.notifications import record_notification

        record_notification(
            session_id=session_id,
            source="chat",
            title="Message not answered",
            message=UNANSWERED,
            status="warning",
        )
    except Exception as e:  # noqa: BLE001 - the stream frame still says it
        log.debug("unanswered-message notification skipped: %s", e)
    from server.utils import ndjson_dumps

    return [f"data: {ndjson_dumps({'status': UNANSWERED})}\n\n"]
