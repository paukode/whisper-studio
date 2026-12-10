"""Refuse a chat request that was sent before the chat's history changed.

Every POST /api/chat carries ``history_rev``: the revision of the chat
history the client held when it sent the request (src/hooks/useChatStream.ts).
A Clear and every other versions operation raise the stored revision
(server/infrastructure/session_versions.py). A request with a lower revision
than the stored one left before that change: its question and its history
belong to a chat that is gone. It is refused before any of it is queued into
a running turn, starts a turn, reaches a model or is stored; the client loads
the chat again (src/hooks/useChatStream.ts).

The route holds the session's store lock (``held``) from this check through
the mid-turn push or the claim of the stream slot, with no await in between.
A versions operation writes the new revision under the same lock, so it lands
either before the check (the request is refused) or after the request was
queued or its turn claimed the slot. A message queued before it is dropped by
the reset that follows the operation (server/chat/session_reset.py) or by the
claim of the next fresh turn (server/chat/stream_slot.py).

A request without ``history_rev`` counts as revision 0, the same as a save
(server/infrastructure/sessions_routes.py).
"""

from __future__ import annotations

import logging
from contextlib import contextmanager

from fastapi.responses import JSONResponse

from server.infrastructure import session_store

log = logging.getLogger("whisper-studio")

STALE_HISTORY = "STALE_HISTORY"
STALE_MESSAGE = (
    "This chat changed after the message was sent (it was cleared, or a version "
    "changed), so nothing was sent. The chat has been loaded again: send it again."
)
UNREADABLE = "SESSION_UNREADABLE"


def request_rev(body: dict) -> int:
    rev = body.get("history_rev")
    return rev if isinstance(rev, int) and not isinstance(rev, bool) else 0


@contextmanager
def held(session_id: str, body: dict):
    """Hold the session's store lock for the check and what the route does
    on it. Yields the refusal of the request, or None when it may go on."""
    with session_store.locked(session_id):
        try:
            stored = session_store.stored_history_rev(session_id)
        except session_store.SessionFileError as e:
            yield _unreadable(session_id, e)
            return
        yield _stale(session_id, body, stored)


def _stale(session_id: str, body: dict, stored: int | None) -> JSONResponse | None:
    """The answer to a request older than the stored revision, or None when
    the request is of the stored revision (or the session is new)."""
    sent = request_rev(body)
    if stored is None or sent >= stored:
        return None
    log.info(
        "Session %s: chat request of history_rev %d refused, the chat is at %d",
        session_id,
        sent,
        stored,
    )
    return JSONResponse(
        {
            "queued_into_running_turn": False,
            "error": STALE_MESSAGE,
            "error_code": STALE_HISTORY,
            "history_rev": stored,
        },
        status_code=409,
    )


def _unreadable(session_id: str, error: Exception) -> JSONResponse:
    log.error("Session %s: chat request refused, the session file: %s", session_id, error)
    return JSONResponse(
        {
            "queued_into_running_turn": False,
            "error": f"The stored chat cannot be read, so nothing was sent: {error}",
            "error_code": UNREADABLE,
        },
        status_code=409,
    )
