"""HTTP routes of the chat's versions: /api/sessions/{id}/versions/*.

- POST preview {op, row_id, to_head?}: what an operation would undo and redo,
  and what it cannot (``blocked``). Changes nothing.
- POST edit {row_id, new_head_id}: the last user message is edited or
  regenerated. Its turns are kept as an earlier version; the new head row
  arrives with the client's next save.
- POST switch {row_id, to_head}: make another version of that message active.
- POST delete {row_id}: remove the last user message's version for good; the
  nearest other version, if any, becomes active.
- POST delete_reply {row_id}: remove the rows after the last user message for
  good.
- POST clear {}: the Clear of the chat. The chat history is emptied and every
  stored version goes for good. Undoes nothing: the files stay as the chat
  left them. It stops only a background summary of the last turn
  (server/chat/turn_end_compaction.py).

Every operation but clear first stops the work the removed turns started
(shell commands, background tasks, agents, workflows, a wake turn), and
waits for the session's turn to end. A turn that does not end in time
(another window's turn) refuses the operation with 409. Then it drops the
session's in-process turn state (server/chat/session_reset.py), and under the
session's locks works out the change and commits it
(server/infrastructure/session_versions.py): the session, its versions, and
the undo and redo of the file writes (server/workspace/rewind.py). The
answer is {chat_history, forks, history_rev, report: {undone, redone,
skipped}}. Each operation also tells the other windows of the session that
its history changed (a ``versions_changed`` event). Registered on the
sessions router (server/infrastructure/sessions.py).
"""

import asyncio
import logging
import time

from fastapi import Request
from fastapi.responses import JSONResponse

from server.infrastructure import session_store
from server.infrastructure import session_versions as versions
from server.infrastructure.sessions import _lock_for, load_session, router, store_session

log = logging.getLogger("whisper-studio")


def _error(e: versions.VersionsError) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=e.status)


# How long an operation waits for the session's turn to end after it was
# stopped: the client aborts its stream first, and the server sees that a
# moment later.
SLOT_WAIT_S = 5.0


def _load(session_id: str):
    """The stored session and its versions. Call under the session's locks:
    an operation that stopped part way is finished (or dropped) first."""
    session = load_session(session_id)
    if session is None:
        raise versions.VersionsError("not found", status=404)
    versions.recover(session_id, session.history_rev)
    return session, versions.read_sidecar(session_id)


def _preview_sync(session_id: str, op: str, row_id: str, to_head: str | None) -> dict:
    with session_store.locked(session_id):
        session, sidecar = _load(session_id)
        p = versions.plan(session.chat_history, sidecar, op, row_id, to_head)
        return versions.preview(session_id, session.chat_history, sidecar, p)


def _cut_epoch(session_id: str, op: str, row_id: str, to_head: str | None) -> float:
    """When the turns the operation removes began (epoch seconds). Checks
    the operation first, so a refused one stops nothing."""
    with session_store.locked(session_id):
        session, sidecar = _load(session_id)
        return versions.plan(session.chat_history, sidecar, op, row_id, to_head).cut.timestamp()


def _answer(session, sidecar: dict, report: dict) -> dict:
    return {
        "chat_history": session.chat_history,
        "forks": versions.fork_index(session.chat_history, sidecar),
        "history_rev": session.history_rev,
        "report": report,
    }


def _apply_sync(
    session_id: str, op: str, row_id: str, to_head: str | None, new_head_id: str | None
) -> dict:
    with session_store.locked(session_id):
        session, sidecar = _load(session_id)
        p = versions.plan(session.chat_history, sidecar, op, row_id, to_head)
        change = versions.prepare(session_id, session.chat_history, sidecar, p, new_head_id)
        report = versions.commit(session, change, store_session)
        return _answer(session, change.sidecar, report)


def _clear_sync(session_id: str) -> dict:
    with session_store.locked(session_id):
        session, sidecar = _load(session_id)
        report = versions.commit(session, versions.prepare_clear(sidecar), store_session)
        return _answer(session, {"forks": {}}, report)


def _announce(session_id: str, history_rev: int) -> None:
    """Tell the other windows of the session that its history changed: they
    load it again (src/stores/sessionRuntimes.ts)."""
    from server.agents.event_bus import event_bus

    event_bus.publish(
        session_id, {"type": "versions_changed", "versionsChanged": {"history_rev": history_rev}}
    )


async def stop_work(session_id: str, since: float) -> None:
    """Stop what the removed turns started: the chat's foreground commands
    and background shell tasks from ``since`` on
    (server/tasks/handoff.stop_turn_work), every running task-registry row of
    the session created from then on, of any kind, through the one stop of a
    task (server/tasks/stop.py), a wake turn that answers agent reports, and
    the background summary of the last turn
    (server/chat/turn_end_compaction.py), which holds the removed turns.
    The reports of the stopped tasks are not added to the chat
    (server/tasks/events.py mark_cut): they would land in the new version."""
    from server.agents import wake
    from server.chat import turn_end_compaction
    from server.tasks import events, registry
    from server.tasks.handoff import _started_at, stop_turn_work
    from server.tasks.stop import stop_row

    await asyncio.to_thread(stop_turn_work, session_id, since)
    running = await asyncio.to_thread(
        registry.list_tasks, session_id=session_id, status="running", limit=500
    )
    cut = [t for t in running if (_started_at(t) or -1.0) >= since]
    events.mark_cut(session_id, [t["task_id"] for t in cut])
    for task in cut:
        await stop_row(task)
    wake.yield_to_chat_turn(session_id, fresh=True)
    turn_end_compaction.cancel(session_id)


async def _turn_ended(session_id: str) -> bool:
    """Wait, up to SLOT_WAIT_S, for the session's chat turn to release its
    stream slot. True when no turn holds it."""
    from server.chat import stream_slot

    deadline = time.monotonic() + SLOT_WAIT_S
    while stream_slot.is_live(session_id):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def _run(session_id: str, op: str, body: dict) -> JSONResponse | dict:
    row_id = body.get("row_id")
    to_head = body.get("to_head")
    new_head_id = body.get("new_head_id")
    try:
        if op == "edit" and (
            not isinstance(new_head_id, str) or not new_head_id or new_head_id == row_id
        ):
            raise versions.VersionsError("new_head_id is required and must be a new id.")
        async with _lock_for(session_id):
            since = await asyncio.to_thread(_cut_epoch, session_id, op, row_id, to_head)
        await stop_work(session_id, since)
        if not await _turn_ended(session_id):
            raise versions.VersionsError(
                "A turn is running in this session. Stop it, then try again.", status=409
            )
        from server.chat.session_reset import reset_turn_state

        reset_turn_state(session_id)
        async with _lock_for(session_id):
            answer = await asyncio.to_thread(
                _apply_sync, session_id, op, row_id, to_head, new_head_id
            )
    except versions.VersionsError as e:
        return _error(e)
    _announce(session_id, answer["history_rev"])
    return answer


@router.post("/api/sessions/{session_id}/versions/preview")
async def preview_versions(session_id: str, request: Request):
    body = await request.json()
    try:
        async with _lock_for(session_id):
            return await asyncio.to_thread(
                _preview_sync, session_id, body.get("op"), body.get("row_id"), body.get("to_head")
            )
    except versions.VersionsError as e:
        return _error(e)


@router.post("/api/sessions/{session_id}/versions/edit")
async def edit_version(session_id: str, request: Request):
    return await _run(session_id, "edit", await request.json())


@router.post("/api/sessions/{session_id}/versions/switch")
async def switch_version(session_id: str, request: Request):
    return await _run(session_id, "switch", await request.json())


@router.post("/api/sessions/{session_id}/versions/delete")
async def delete_version(session_id: str, request: Request):
    return await _run(session_id, "delete", await request.json())


@router.post("/api/sessions/{session_id}/versions/delete_reply")
async def delete_reply(session_id: str, request: Request):
    return await _run(session_id, "delete_reply", await request.json())


@router.post("/api/sessions/{session_id}/versions/clear")
async def clear_versions(session_id: str):
    from server.chat import turn_end_compaction

    # A summary of the chat that is cleared is not needed (and its store
    # would refuse it: the Clear changes the history_rev).
    turn_end_compaction.cancel(session_id)
    try:
        async with _lock_for(session_id):
            answer = await asyncio.to_thread(_clear_sync, session_id)
    except versions.VersionsError as e:
        return _error(e)
    _announce(session_id, answer["history_rev"])
    return answer
