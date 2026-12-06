"""The hard end of an agent run, and the record a cut run leaves.

At SOFT_LIMIT_FRACTION of its time the runner gives a run one last round
without tools (server/chat/engine/runner.py), so it can write its report. A
tool can still block past the whole limit. ``watch_deadline`` cancels the run
at 100% of its own time: the time the run took, less the time it waited on
agents it started, against the limit plus any time the user granted. While a
wait on such agents runs (the budget's "waiting" count), the clock of the run
stands still: those agents have limits of their own.

A cancelled run leaves tool calls with no result. ``pair_interrupted`` gives
each one an interrupted result with the same call id, so the stored messages
stay a valid conversation: a resume sends them to the model as they are. The
turn loop keeps no final reply in its message list, so ``with_reply`` adds
the run's last text to the stored messages: a resumed agent sees what it
reported before it reads the follow-up.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

# How often the watchdog reads the clock. A run ends at most this late.
POLL_S = 1.0

INTERRUPTED = "Interrupted: {why}. This call has no result."


def own_time_left(
    started: float, limit_s: float, extension: dict | None, clock: Callable[[], float]
) -> float:
    """Seconds of the run's own time that remain (negative once it is over)."""
    ext = extension or {}
    total = float(limit_s) + float(ext.get("seconds") or 0.0)
    own = clock() - started - float(ext.get("waited") or 0.0)
    return total - own


async def watch_deadline(
    work: asyncio.Future,
    *,
    started: float,
    limit_s: float | None,
    extension: dict | None,
    clock: Callable[[], float] | None = None,
) -> bool:
    """Cancel ``work`` once the run's own time reaches its limit. Returns
    True when it cancelled the run, False when the work ended first.
    ``clock`` is the run's own clock (its ``time.monotonic``)."""
    if limit_s is None:
        return False
    clock = clock or time.monotonic
    while not work.done():
        if int((extension or {}).get("waiting") or 0) > 0:
            await asyncio.sleep(POLL_S)
            continue
        left = own_time_left(started, limit_s, extension, clock)
        if left <= 0:
            work.cancel()
            return True
        await asyncio.sleep(min(POLL_S, left))
    return False


def open_call_ids(messages: list) -> list[str]:
    """The ids of the last assistant message's tool calls that no tool
    result answers."""
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            return []
        calls = [
            b.get("id")
            for b in content
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id")
        ]
        answered: set[str] = set()
        for later in messages[i + 1 :]:
            if later.get("role") == "user" and isinstance(later.get("content"), list):
                answered |= {
                    b.get("tool_use_id")
                    for b in later["content"]
                    if isinstance(b, dict) and b.get("type") == "tool_result"
                }
        return [c for c in calls if c not in answered]
    return []


def pair_interrupted(messages: list, why: str) -> list:
    """``messages`` with an interrupted result for each open tool call of the
    last assistant message. The results join the user message after it, or a
    new user message when there is none. A list with no open call comes back
    as it was."""
    open_ids = open_call_ids(messages)
    if not open_ids:
        return messages
    results = [
        {
            "type": "tool_result",
            "tool_use_id": call_id,
            "content": INTERRUPTED.format(why=why),
            "is_error": True,
        }
        for call_id in open_ids
    ]
    out = list(messages)
    last = out[-1]
    if last.get("role") == "user" and isinstance(last.get("content"), list):
        out[-1] = {**last, "content": [*last["content"], *results]}
    else:
        out.append({"role": "user", "content": results})
    return out


def with_reply(messages: list, text: str) -> list:
    """``messages`` with the run's final reply ``text`` as the last assistant
    message, when the list ends with a user message and there is text."""
    if not text.strip() or not messages or messages[-1].get("role") != "user":
        return messages
    return [*messages, {"role": "assistant", "content": [{"type": "text", "text": text}]}]
