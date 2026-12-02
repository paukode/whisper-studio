"""Post-turn learning review as a cache-parity fork of the live turn.

The old extractor re-sent a 20-message, 500-char-per-message excerpt of the
conversation to a separate agent with its own system prompt: a cold request
that paid full input price for a lossy transcript. The fork instead replays
the turn's OWN request: the same adapter (same system prompt, same cache
breakpoints), the same tools array byte for byte, the same messages, plus one
appended user message asking "what should be remembered or encoded as a
skill?". Every token before that message is a warm prompt-cache read, and the
reviewer sees the full conversation, not an excerpt.

Only memory and skill tools (and read-only workspace reads) may run inside
the fork; anything else the model calls gets a refusal tool_result. The
request itself is the parent's: the fork sets no effort, output limit or tool
choice of its own and never changes the tools array. What it may add to the
history is bounded: MAX_ROUNDS model calls, each tool result within the caps
of server/chat/result_store.py, and a workspace read within REVIEW_READ_CAP.
The fork never touches the live conversation, never emits SSE, and records its usage
against the session with a distinct turn number so the cost is visible.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("whisper-studio")

MAX_ROUNDS = 5
# The most characters one workspace read (READ_TOOLS) adds to the review,
# about 3,000 tokens. The general limits allow a 100,000 character file read
# (25,000 tokens), which every later round of the review would send again;
# the review writes a few lines of memory and needs a passage, not a file.
# 12,000 characters still hold a whole memory-sized note or about 300 lines
# of code, and four reads at the cap add less than 12,000 tokens to a review.
REVIEW_READ_CAP = 12_000
READ_TOOLS: frozenset[str] = frozenset({"ws_read_file", "ws_grep", "ws_glob"})
REVIEW_TURN_BASE = 900  # cost rows for fork rounds are numbered from here

ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "memory_read",
        "memory_write",
        "memory_list",
        "memory_delete",
        "skill_list",
        "skill_manage",
        "ws_read_file",
        "ws_grep",
        "ws_glob",
    }
)

_FORK_PROVIDERS = frozenset({"anthropic", "openai"})


@dataclass
class ReviewFork:
    """Everything needed to replay the turn's request with one extra message."""

    adapter: Any
    tools: list
    core_count: int | None
    messages: list  # the turn's final message list INCLUDING the last assistant reply
    model_key: str
    model_id: str
    session_id: str
    ws_path: str | None
    loop: Any
    executor: Any
    transcript: str = ""
    attachments: dict = field(default_factory=dict)


def supports_fork(adapter: Any) -> bool:
    return getattr(adapter, "provider", "") in _FORK_PROVIDERS


def count_user_prompts(messages: list, since_index: int = 0) -> int:
    from server.chat.compaction_anchors import _is_real_user_prompt

    return sum(1 for m in messages[max(0, since_index) :] if _is_real_user_prompt(m))


async def _dispatch(fork: ReviewFork, tool_use: dict, tool_schemas: dict) -> str:
    from server.tool_router import route_tool

    name = str(tool_use.get("name") or "")
    if name not in ALLOWED_TOOLS:
        return (
            f"[Learning review] '{name}' is not available during the post-turn review; only "
            "memory tools, skill tools and read-only workspace reads are. Save what you learned "
            "or reply 'Nothing to save.'"
        )
    from server.security.secret_reads import SECRET_READS_KEY
    from server.tool_inputs import ToolInputError, validate_tool_input

    try:
        validate_tool_input(name, tool_use.get("input"), tool_schemas)
    except ToolInputError as exc:
        return f"[Refused] {exc}"
    call_input = dict(tool_use["input"])
    call_input["__session_id__"] = fork.session_id
    call_input["__agent__"] = True
    call_input[SECRET_READS_KEY] = False
    try:
        output, _effects = await route_tool(
            name,
            call_input,
            loop=fork.loop,
            executor=fork.executor,
            transcript=fork.transcript,
            attachments=fork.attachments,
            session_id=fork.session_id,
            model_id=fork.model_id,
            tool_use_id=str(tool_use.get("id") or ""),
            origin="review",
        )
    except Exception as e:  # noqa: BLE001 - a tool bug must not kill the review
        return f"[Tool Error] {e}"
    return output if isinstance(output, str) else str(output)


def _bounded(fork: ReviewFork, tool_use: dict, output: str) -> str:
    """``output`` as it enters the review's history: within REVIEW_READ_CAP
    for a workspace read, and within the tool's own cap for every tool
    (server/chat/result_store.py, the same intake limit as a chat turn)."""
    from server.chat import result_store

    name = str(tool_use.get("name") or "")
    call_id = str(tool_use.get("id") or "")
    if name in READ_TOOLS and len(output) > REVIEW_READ_CAP:
        if name == "ws_read_file":
            # The file is on disk already: no copy, the model reads less of it.
            return (
                f"[Learning review] This read is {len(output):,} characters, over the review's "
                f"limit of {REVIEW_READ_CAP:,} for one read. Read a smaller range (offset and "
                "limit), or search the file with Grep."
            )
        return result_store.save_result(
            fork.session_id,
            call_id,
            name,
            output,
            f"over the review's limit of {REVIEW_READ_CAP:,} for one search",
        )
    return result_store.cap_result(fork.session_id, call_id, name, output)


def _record_usage(fork: ReviewFork, round_num: int, usage: Any) -> None:
    """Record one billed review round. A failure ends the review and reaches
    the extraction's outer handler, which logs it."""
    from server.costs.tracker import record_turn

    record_turn(
        session_id=fork.session_id,
        turn_number=REVIEW_TURN_BASE + round_num,
        model=fork.model_key,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_creation_tokens=usage.cache_write_tokens,
        source="memory",
        estimated=usage.estimated,
        detail=usage.detail,
    )


async def run_review(
    fork: ReviewFork,
    *,
    since_index: int = 0,
    review_skills: bool = True,
    project_scope: bool = False,
    existing_memory: str = "",
    max_rounds: int = MAX_ROUNDS,
) -> dict:
    """Replay the turn with one appended review message and let the model
    call memory and skill tools. ``existing_memory`` is the list of memory
    files for that message. Returns a small stats dict."""
    from server.chat.engine.events import RoundError, RoundResult
    from server.memory.prompts import build_learning_review_prompt
    from server.tool_dispatch import resolve_calls, with_handler_schemas
    from server.tool_inputs import (
        ToolInputError,
        schemas_for_tools,
        validate_call_ids,
        validate_tool_input,
    )

    prompt = build_learning_review_prompt(
        recent_user_turns=count_user_prompts(fork.messages, since_index),
        review_skills=review_skills,
        project_scope=project_scope,
        existing_memory=existing_memory,
    )
    messages = list(fork.messages) + [{"role": "user", "content": prompt}]
    stats: dict[str, Any] = {
        "rounds": 0,
        "tool_calls": [],
        "cache_read_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "ended": "no_result",
    }
    for round_num in range(max_rounds):
        tool_schemas = schemas_for_tools(fork.tools)
        result: RoundResult | None = None
        try:
            async for ev in fork.adapter.stream_round(
                messages, fork.tools, fork.core_count, REVIEW_TURN_BASE + round_num, False
            ):
                if isinstance(ev, RoundResult):
                    result = ev
                elif isinstance(ev, RoundError):
                    log.warning("learning review round %d failed: %s", round_num, ev.message)
                    stats["ended"] = "error"
                    return stats
        except Exception as e:  # noqa: BLE001 - never propagate into the turn's aftermath
            log.warning("learning review aborted: %s", e)
            stats["ended"] = "error"
            return stats
        finally:
            # An attempt that failed mid-stream was still billed for what the
            # provider processed (the same rule as the turn engine).
            probe = getattr(fork.adapter, "inflight_usage", None)
            try:
                unfinished = probe() if result is None and callable(probe) else None
            except Exception as e:  # noqa: BLE001 - a cost read never breaks the review
                log.warning("review fork inflight usage unreadable, not billed: %s", e)
                unfinished = None
            if unfinished is not None:
                _record_usage(fork, round_num, unfinished)
        if result is None:
            return stats
        stats["rounds"] += 1
        stats["input_tokens"] += result.usage.input_tokens
        stats["output_tokens"] += result.usage.output_tokens
        stats["cache_read_tokens"] += result.usage.cache_read_tokens
        _record_usage(fork, round_num, result.usage)
        tool_uses = [
            b for b in result.content if isinstance(b, dict) and b.get("type") == "tool_use"
        ]
        if result.stop_reason != "tool_use" or not tool_uses:
            stats["ended"] = "done"
            return stats
        # Preflight every executable sibling before even the first memory write.
        # A dispatcher call is judged as the call it stands for, here and in
        # _dispatch, so it reaches exactly what a direct call reaches. The
        # history keeps the call as the model sent it.
        try:
            validate_call_ids(tool_uses)
            tool_uses, undispatched, _ = resolve_calls(tool_uses, tool_schemas)
            tool_schemas = with_handler_schemas(tool_schemas)
            for tu in tool_uses:
                if tu["id"] in undispatched:
                    continue
                if tu["name"] in ALLOWED_TOOLS:
                    validate_tool_input(tu["name"], tu.get("input"), tool_schemas)
        except ToolInputError as exc:
            stats["ended"] = "error"
            stats["error"] = f"[Refused] No tools from this review round ran. {exc}"
            log.warning("learning review round %d: %s", round_num, stats["error"])
            return stats
        messages.append({"role": "assistant", "content": result.content})
        tool_results = []
        for tu in tool_uses:
            if tu["id"] in undispatched:
                output = f"[Refused] This call did not run. {undispatched[tu['id']]}"
            else:
                output = await _dispatch(fork, tu, tool_schemas)
            stats["tool_calls"].append(tu.get("name"))
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tu.get("id"),
                    "content": _bounded(fork, tu, output),
                }
            )
        messages.append({"role": "user", "content": tool_results})
    stats["ended"] = "round_cap"
    return stats


__all__ = [
    "ALLOWED_TOOLS",
    "MAX_ROUNDS",
    "READ_TOOLS",
    "REVIEW_READ_CAP",
    "REVIEW_TURN_BASE",
    "ReviewFork",
    "count_user_prompts",
    "run_review",
    "supports_fork",
]
