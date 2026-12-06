"""The SubagentStart and SubagentStop hooks of an agent run.

Both are shell hooks of the hook engine (server/hooks/engine.py), with the
contract of its other events. The matcher selects agent types, as a tool
matcher selects tools (``explore|general``, ``*``).

- SubagentStart runs before the first round of a fresh or forked run. What
  its hooks add as context (JSON ``additionalContext``, or plain stdout)
  goes into the run's first message, before the task. It cannot stop the
  run: a deny is logged and ignored.
- SubagentStop runs when the run is about to end with its report. A deny
  (exit 2, or JSON ``decision: deny``) sends the reason back to the agent,
  and the run goes on. It is bounded like the Stop hooks of a chat turn
  (``goal_max_consecutive_blocks``) and by the run's own round and time
  limits: at the last round no check runs, and the run ends.

The stdin payload carries ``agent_id``, ``agent_type`` and ``task``; a
SubagentStop payload also carries ``last_message`` (the report the agent
wants to end with) and ``stop_hook_active`` (a hook already sent it back).
"""

from __future__ import annotations

import logging

from server.hooks.engine import run_hooks
from server.hooks.schema import build_stdin_payload

log = logging.getLogger("whisper-studio")


def _payload(event: str, *, session_id: str, workspace: str | None, model_id: str, **agent) -> dict:
    payload = build_stdin_payload(
        event, session_id=session_id, workspace=workspace or "", model_id=model_id
    )
    payload.update(agent)
    return payload


async def start_context(
    *,
    agent_id: str,
    agent_type: str,
    task: str,
    session_id: str,
    workspace: str | None,
    model_id: str,
) -> str:
    """The context SubagentStart hooks add, as the start of the first
    message; "" when none ran or none added any."""
    payload = _payload(
        "SubagentStart",
        session_id=session_id,
        workspace=workspace,
        model_id=model_id,
        agent_id=agent_id,
        agent_type=agent_type,
        task=task,
    )
    outcome = await run_hooks(
        "SubagentStart", payload, tool_name=agent_type, workspace=workspace, allow_rewrite=False
    )
    if outcome.blocked:
        log.info("SubagentStart hook denied agent %s; a start hook cannot stop a run", agent_id)
    if not outcome.contexts:
        return ""
    return "[Context from a SubagentStart hook]\n" + "\n\n".join(outcome.contexts) + "\n\n"


def stop_check(
    *,
    agent_id: str,
    agent_type: str,
    task: str,
    session_id: str,
    workspace: str | None,
    model_id: str,
):
    """The run's TurnContext.finish_check: the SubagentStop hooks' reason the
    run must go on, or None to let it end."""

    async def check(last_message: str, sent_back: bool) -> str | None:
        payload = _payload(
            "SubagentStop",
            session_id=session_id,
            workspace=workspace,
            model_id=model_id,
            agent_id=agent_id,
            agent_type=agent_type,
            task=task,
            last_message=last_message,
            stop_hook_active=sent_back,
        )
        outcome = await run_hooks(
            "SubagentStop", payload, tool_name=agent_type, workspace=workspace, allow_rewrite=False
        )
        if not outcome.blocked:
            return None
        return f"A SubagentStop hook did not let you finish yet: {outcome.reason}"

    return check
