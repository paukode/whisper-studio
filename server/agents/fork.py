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

A follow-up resumes a fork as a fork. Its record keeps the shape of the
request it started with (``fork.json``: the system prompt, the cache and
effort settings, and the tools array), and the resumed run sends that shape
again with its stored messages (``keep_request``, ``kept_request``,
``shaped_like``). What the resumed run may execute is decided again, by the
tool scope and the approval gate of the new run.
"""

from __future__ import annotations

import contextvars
import copy
import json
import os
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


# The file of a fork's record that keeps the shape of its request.
REQUEST_FILE = "fork.json"

# The fields of an adapter that shape its requests, by provider: the system
# prompt as the adapter sends it, and its cache and effort settings.
_SHAPE_FIELDS = {
    "anthropic": (
        "system_prompt",
        "system_static",
        "system_dynamic",
        "caching_on",
        "cache_ttl",
        "effort_label",
        # The output cap the first run sent: the kept value wins on a resume,
        # also when the configured cap changed since.
        "max_tokens",
    ),
    "openai": ("system", "effort"),
    "local": ("system_prompt", "thinking_level", "tools_enabled"),
}


def keep_request(record_dir: str, source: ForkSource) -> None:
    """Write the shape of a fork's request into its record, so a resume
    sends the same system prompt and tools array. ``available`` is the
    definitions behind the array (tool_inputs.ToolCatalog): a tool the
    caller found is declared from them, so the resume declares it again."""
    provider = source.adapter.provider
    kept = {
        "provider": provider,
        # The model the first run sent to; a resume builds the adapter of the
        # kept provider for it (adapter_choice).
        "model_key": getattr(source.adapter, "model_key", "") or "",
        "adapter": {name: getattr(source.adapter, name) for name in _SHAPE_FIELDS[provider]},
        "tools": list(source.tools),
        "available": list(getattr(source.tools, "available", source.tools)),
        "core_count": source.core_count,
    }
    path = os.path.join(record_dir, REQUEST_FILE)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(kept, f, ensure_ascii=False)
    os.replace(tmp, path)


def kept_request(record_dir: str) -> dict | None:
    """The request shape a fork's record keeps, or None when it has none."""
    try:
        with open(os.path.join(record_dir, REQUEST_FILE), encoding="utf-8") as f:
            kept = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(kept, dict):
        return None
    if not isinstance(kept.get("tools"), list) or not isinstance(kept.get("available"), list):
        return None
    return kept


def kept_tools(kept: dict) -> tuple[list[dict], int | None]:
    """(tools, core_count) of a kept request, as the catalog the fork's
    first run sent."""
    from server.tool_inputs import ToolCatalog

    return ToolCatalog(kept["tools"], available=kept["available"]), kept.get("core_count")


NO_KEPT_REQUEST = (
    "the record of this fork does not hold its request (the system prompt and tools "
    "it started with), so it cannot continue as a fork. Start a new fork."
)


def _provider_of(model_id: str) -> str | None:
    """The adapter provider a run on ``model_id`` gets now, or None when the
    global config does not know the model (a model a workspace alone
    defines)."""
    from server.agents.providers import model_key_for_id
    from server.chat.infra import _get_chat_model_meta
    from server.local.runtime import is_local_model_id

    if is_local_model_id(model_id):
        return "local"
    key = model_key_for_id(model_id)
    if not key:
        return None
    return (
        "openai"
        if _get_chat_model_meta().get(key, {}).get("provider") == "openai_bedrock"
        else "anthropic"
    )


def provider_refusal(kept: dict, model_id: str) -> str | None:
    """Why a fork whose record kept ``kept`` cannot continue on
    ``model_id``, or None when it can. A model the config does not know is
    taken as the kept provider's: the adapter is built by the kept provider."""
    provider = kept.get("provider")
    if provider not in _SHAPE_FIELDS:
        return f"its record names no known provider ({provider!r})"
    now = _provider_of(model_id)
    if now is not None and now != provider:
        return f"this fork started on a {provider} model and cannot continue on a {now} model"
    return None


def adapter_choice(kept: dict, model_key: str, effort_label: str | None):
    """(provider setting, model key, effort label) for the adapter of a
    resumed fork: the kept provider and model, and the kept effort, so the
    constructor derives its fields (the local thinking switches) from the
    level the first run sent."""
    shape = kept.get("adapter") or {}
    provider = {"openai": "openai_bedrock"}.get(kept.get("provider"), "anthropic")
    model_key = model_key or str(kept.get("model_key") or "")
    if kept.get("provider") == "local":
        effort_label = shape.get("thinking_level")
    elif kept.get("provider") == "anthropic":
        effort_label = shape.get("effort_label")
    return provider, model_key, effort_label


def shaped_like(adapter: Any, kept: dict) -> Any:
    """``adapter`` (the one a run on this model gets now) with the request
    shape a fork's record kept. Raises ValueError when the record is of
    another provider's request."""
    if kept.get("provider") != adapter.provider:
        raise ValueError(
            f"this fork started on a {kept.get('provider')} model and cannot continue "
            f"on a {adapter.provider} model"
        )
    for name, value in (kept.get("adapter") or {}).items():
        setattr(adapter, name, value)
    return adapter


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
