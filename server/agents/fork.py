"""A fork: an agent that starts with its caller's conversation.

A fresh agent knows only its brief. A fork (Agent with fork true) gets the
request its caller's model just answered: the same system prompt, the same
tools array, the same messages up to and including the reply that holds the
Agent call. Every tool call of that reply gets the same placeholder result,
then the fork's brief follows in the same user message. So two forks of one
reply send byte-identical requests up to their briefs, and both read the
prefix the caller's own request wrote to the prompt cache.

The tool phase of each round (server/chat/engine/tool_rounds.py) records the
round's request in ``fork_source`` before the batch starts. The Agent tool
reads it; a call with no recorded request (a workflow's agent() call) cannot
fork. A fork's tools array is its caller's, unchanged, so the prefix stays
the same: what the fork may run is decided at execution by its tool scope
(server/agents/tool_access.py), as for any agent. A fork cannot start
another fork; the Agent tool refuses the call (server/agent_tools/spawn.py).
"""

from __future__ import annotations

import contextvars
import copy
from dataclasses import dataclass
from typing import Any

# The result every tool call of the forked reply gets in a fork's request.
# One text for all calls, so sibling forks share the prefix up to the brief.
PLACEHOLDER = "Started a fork. Its report comes back to the conversation it was forked from."

# The type name a fork's record and rows carry. No agent file can take it:
# a fork is started with fork true, never by type.
FORK_TYPE = "fork"

BRIEF_INTRO = (
    "[Fork] You are a fork of the conversation above: you have its instructions, "
    "tools and history, and you work for the assistant that started you, not for "
    "the user, who does not see this conversation. The placeholder results above "
    "belong to the calls that started you and other agents. Do only the task "
    "below. Do not ask the user anything and do not start a fork. End with your "
    "report: it is the only part of your work the caller gets.\n\n"
)


@dataclass(frozen=True)
class ForkSource:
    """The request a round sent, as a fork needs it."""

    adapter: Any
    tools: list
    core_count: int | None
    # The messages of the request, then the reply that holds the calls.
    messages: list


fork_source: contextvars.ContextVar[ForkSource | None] = contextvars.ContextVar(
    "fork_source", default=None
)


def fork_messages(source: ForkSource, brief: str) -> list:
    """The first request of a fork: a copy of the caller's messages, then one
    user message with the placeholder result for each call of the last reply
    and the brief."""
    messages = copy.deepcopy(source.messages)
    reply = messages[-1] if messages else {}
    calls = [
        block["id"]
        for block in (reply.get("content") or [])
        if isinstance(block, dict) and block.get("type") == "tool_use"
    ]
    content: list[dict] = [
        {"type": "tool_result", "tool_use_id": call_id, "content": PLACEHOLDER} for call_id in calls
    ]
    content.append({"type": "text", "text": BRIEF_INTRO + brief})
    messages.append({"role": "user", "content": content})
    return messages


# What a provider adapter keeps for the round in flight. A fork's adapter
# starts with none of its caller's.
_ROUND_STATE = ("_inflight", "_inflight_received", "_inflight_usage", "_turn_out_chars")


def fork_adapter(adapter: Any) -> Any:
    """An adapter that shapes requests as ``adapter`` does (the same system
    prompt, cache settings, model and effort) with no round in flight."""
    clone = copy.copy(adapter)
    for name in _ROUND_STATE:
        if hasattr(clone, name):
            setattr(clone, name, 0 if name in ("_inflight_received", "_turn_out_chars") else None)
    if hasattr(clone, "on_retry_request"):
        clone.on_retry_request = None
    return clone
