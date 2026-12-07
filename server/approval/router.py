"""FastAPI router for the declarative approval system.

Endpoints:
- POST /api/approval/execute, single hub the frontend calls when the
  user clicks Yes on an approval card. It names the card by its id, and the
  hub runs the action and payload the server recorded for that card, once
  (server/approval/cards.py). Only a `direct` action (one a person starts
  from the app's own UI, with no card) is named by action and payload.
  Returns {ok, output?, error?}.
- POST /api/approval/agent-answer, the answer to a background agent's card
  (server/approval/agent_asks.py): the waiting agent runs the action on Yes
  and gets a denial on No. Returns {ok, error?}.
- GET /api/approval/agent-cards, the agent cards still waiting, for a
  window that opened after they went out.

The frontend does not fetch the category list from the backend. It
seeds its session-memory approval state from a small hardcoded default
(write/delete/cli) and treats any unknown category as "ask" lazily, so
no dynamic categories fetch exists.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import cards, registry
from .spec import execute_approved_by_human

log = logging.getLogger("whisper-studio")

router = APIRouter(prefix="/api/approval", tags=["approval"])


class ExecuteRequest(BaseModel):
    # The card the user said Yes to (server/approval/cards.py).
    card_id: str | None = None
    # A `direct` action only: what to run, with no card behind it.
    action: str | None = None
    payload: dict = {}


class AgentAnswerRequest(BaseModel):
    card_id: str
    approved: bool


@router.post("/agent-answer")
async def approval_agent_answer(req: AgentAnswerRequest):
    from . import agent_asks

    error = agent_asks.answer(req.card_id, req.approved)
    return {"ok": error is None, "error": error}


@router.get("/agent-cards")
async def approval_agent_cards(session_id: str | None = None):
    from . import agent_asks

    return {"cards": agent_asks.pending(session_id)}


@router.post("/execute")
async def approval_execute(req: ExecuteRequest):
    if req.card_id:
        from . import agent_asks

        if agent_asks.is_waiting(req.card_id):
            # A background agent runs its own card's action after the answer.
            return {"ok": False, "error": agent_asks.ANSWER_IT}
        taken = cards.take(req.card_id)
        if isinstance(taken, str):
            log.info("approval/execute: card %s refused: %s", req.card_id, taken)
            return {"ok": False, "error": taken}
        # A Yes to the first script of a skill trusts the skill
        # (server/skills.py::untrusted_skill_of).
        from server import skills

        new_skill = skills.untrusted_skill_of(taken.action, taken.payload)
        if new_skill:
            skills.trust(new_skill)
        try:
            return await _execute(taken.action, _card_payload(taken))
        finally:
            cards.finish(taken.card_id)
    spec = registry.get(req.action or "")
    if spec is None or not spec.direct:
        # Every other action runs only from a card the server showed: a
        # payload posted here is not what any person was asked about.
        log.warning("approval/execute: %r posted without a card", req.action)
        raise HTTPException(status_code=403, detail="This action runs only from an approval card.")
    return await _execute(req.action or "", dict(req.payload or {}))


def _keep_for_export(action: str, payload: dict, outcome) -> None:
    from server.infrastructure import tool_results
    from server.tool_executor import PREVIEW_CHARS

    if outcome.ok:
        text = outcome.output or f"[OK] {action}"
    else:
        error = f"Error: {outcome.error or 'unknown error'}"
        text = f"{error}\n\n{outcome.output}" if outcome.output else error
    if len(text) > PREVIEW_CHARS:
        tool_results.record(
            str(payload.get("session_id") or ""), str(payload.get("__tool_use_id__") or ""), text
        )


def _card_payload(card: cards.Card) -> dict:
    payload = dict(card.payload)
    # The provider's id of the call the card paused on. A write keeps the
    # edit under it for the diff dialog (server/workspace/edits.py).
    if card.tool_use_id:
        payload["__tool_use_id__"] = card.tool_use_id
    return payload


async def _execute(action: str, payload: dict) -> dict:
    spec = registry.get(action)
    if not spec:
        log.warning("approval/execute: unknown action %r", action)
        raise HTTPException(status_code=404, detail=f"Unknown approval action: {action}")

    # Snapshot the connected workspace so we can tell the frontend to switch
    # panels if this action changed it (OpenFolder). We
    # detect the switch generically by diffing the path instead of teaching
    # this hub about specific actions, connect_workspace is the only thing
    # that mutates it, so a changed value is an unambiguous "open" signal.
    from server.workspace import get_workspace_path

    ws_before = get_workspace_path()
    # The action runs with the sandbox scope of the turn that raised the
    # card, never the mode live at the click (execute_approved_by_human).
    try:
        outcome = await execute_approved_by_human(spec, payload)
    except Exception as e:  # noqa: BLE001 - executor is user-registered
        log.exception("approval/execute: %s failed", action)
        return {"ok": False, "error": f"Executor crashed: {e}"}

    # Invalidate /api/git/changes cache for write-class categories so the
    # panel sees the new file state on the next refresh. "save" is not one
    # of them: that category is for files that land outside any workspace.
    if outcome.ok and spec.category in ("write", "delete", "cli"):
        from server.git.router import invalidate_changes_cache

        invalidate_changes_cache()

    # The chat row keeps a preview of this result (approvalLeg.ts); the whole
    # text is kept for the session's export, as for a call that ran inline.
    _keep_for_export(action, payload, outcome)

    ws_after = get_workspace_path()
    ws_folder_opened = ws_after if (outcome.ok and ws_after and ws_after != ws_before) else None

    from server.security import outside_content

    return {
        "ok": outcome.ok,
        # For the model: the card's continuation sends these as the tool
        # result, with the frame of outside content.
        "output": outcome.output,
        "error": outcome.error,
        # For the person: the row and the toast show the text without the
        # frame lines, as the row of an inline run does (tool_executor.py).
        "shown_output": outside_content.unframe(outcome.output),
        "shown_error": outside_content.unframe(outcome.error),
        "stopped": bool(getattr(outcome, "stopped", False)),
        "ws_folder_opened": ws_folder_opened,
        # A write's diff stats (ApprovalOutcome.stats), the same dict the
        # inline path puts in its skill_result meta; null for other actions.
        "stats": getattr(outcome, "stats", None),
        # A finished command's exit status, the one the inline path's
        # skill_result frame carries; null for every other action.
        "exit_code": getattr(outcome, "exit_code", None),
        # What only the model reads (ApprovalOutcome.model_note): the card's
        # continuation appends it to the tool result, the row never shows it.
        "model_note": getattr(outcome, "model_note", None),
    }
