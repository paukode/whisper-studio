"""Loop hygiene hints: near-cap wind-down, token-aware context tracking and
the progress-line reminder.

Three loop gaps close here:

1. The model is told it is approaching the tool-round cap (the run limit
   from Settings): a wind-down reminder with 5 rounds left and a final-round
   notice, so it consolidates instead of opening new work.

2. Context accounting uses the TRUE prompt size. Every round's
   message_start usage reports it
   (input + cache_read + cache_creation tokens). The usage frame carries it
   to the composer's context readout (TokenCounter), and recording it per
   session gives an early compaction nudge at COMPACT_NUDGE_FRACTION of the
   model's window, both at zero added cost.

3. The chat turn the user watches is reminded to write one plain progress
   line after SILENT_ROUNDS_NUDGE tool rounds in a row with no text
   (server/prompts/reply_style.py PROGRESS_LINES is the rule it follows).

Reminders are PERSISTED into history (appended to the last user message):
injecting request-only would fork the token prefix between rounds and destroy
the moving cache checkpoint's hits. Two small blocks per capped turn is
negligible bloat, and they are honest context for later turns anyway.
"""

import logging
import threading

from server.chat.engine.windows import COMPACT_TRIGGER_FRACTION

log = logging.getLogger("whisper-studio")

# Nudge when the TRUE prompt size crosses this fraction of the usable input
# budget: the same fraction as the char-estimate trigger (windows.py), so the
# two signals ask for compaction at the same point; the ceiling is 98%.
COMPACT_NUDGE_FRACTION = COMPACT_TRIGGER_FRACTION

WIND_DOWN_AT = 5
FINAL_ROUND_AT = 1
# Tool rounds in a row with no text for the user before the chat turn is
# reminded to write a progress line (user decision 2026-12-18).
SILENT_ROUNDS_NUDGE = 3

PROGRESS_LINE_REMINDER = (
    "<system-reminder>You ran "
    f"{SILENT_ROUNDS_NUDGE} tool rounds without a line for the user. In your next "
    "response, before its tool calls, write one short plain line: what you found or did "
    "so far, and what comes next.</system-reminder>"
)

_lock = threading.Lock()
# session_id -> {"used": int, "max": int, "nudged": bool}
_context: dict[str, dict] = {}
_MAX_SESSIONS = 512


def context_window_for(model_key: str) -> int:
    """USABLE input budget for a model key (context window minus the tokens
    reserved for the answer), via the engine's window accounting: a
    1M-window Claude model budgets against ~872K, GPT-on-mantle against its
    real 278,528-token prompt cap, and a local model against its live n_ctx.
    Feeds both the composer's context readout (the usage frame's
    context_max, shown by TokenCounter) and the compaction nudge."""
    from server.chat.engine.windows import input_budget

    return input_budget(model_key)


def note_prompt_tokens(session_id: str, tokens: int, context_max: int) -> None:
    """Record the latest round's true prompt size for a session."""
    if not session_id or tokens <= 0:
        return
    with _lock:
        if len(_context) >= _MAX_SESSIONS and session_id not in _context:
            _context.pop(next(iter(_context)), None)
        # Pop+reinsert makes the dict order LRU-by-update, so eviction
        # targets the least-recently-ACTIVE session, never the busy one
        # (plain setdefault would leave order FIFO-by-first-insert).
        entry = _context.pop(session_id, None) or {"used": 0, "max": context_max, "nudged": False}
        entry["used"] = tokens
        entry["max"] = context_max
        # Back under the line (a compaction worked): the next crossing nudges again.
        if tokens < context_max * COMPACT_NUDGE_FRACTION:
            entry["nudged"] = False
        _context[session_id] = entry


def should_nudge_compaction(session_id: str) -> bool:
    """True once each time the real prompt size crosses the nudge fraction of
    the window (again only after it went back under): lets proactive compaction fire on token truth
    even when the char estimate is still under the compaction trigger."""
    with _lock:
        entry = _context.get(session_id)
        if not entry or entry["nudged"]:
            return False
        if entry["used"] >= entry["max"] * COMPACT_NUDGE_FRACTION:
            entry["nudged"] = True
            return True
        return False


def near_cap_reminder(rounds_left: int) -> str | None:
    """Wind-down text at exactly two thresholds; None otherwise."""
    if rounds_left == WIND_DOWN_AT:
        return (
            "<system-reminder>Only "
            f"{WIND_DOWN_AT} tool rounds remain in this turn. Consolidate: "
            "finish what is in flight, do not open new lines of work, and "
            "prepare your final answer.</system-reminder>"
        )
    if rounds_left == FINAL_ROUND_AT:
        return (
            "<system-reminder>This is the final tool round. Answer now with "
            "what you have; further tool calls will not execute.</system-reminder>"
        )
    return None


def _blocks(message: dict) -> list:
    content = message.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return content if isinstance(content, list) else []


def silent_tool_rounds(messages: list[dict]) -> int:
    """How many of this turn's last rounds called tools with no text.

    Walks back from the end. A user message that carries tool results is part
    of the loop; any other user message (the prompt, a mid-turn message) ends
    the walk, so rounds of an earlier turn never count. An assistant message
    with text in it ends the walk too. Thinking blocks are not text.
    """
    count = 0
    for message in reversed(messages):
        blocks = _blocks(message)
        if message.get("role") == "user":
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks):
                continue
            break
        if message.get("role") != "assistant":
            break
        if any(
            isinstance(b, dict) and b.get("type") == "text" and str(b.get("text", "")).strip()
            for b in blocks
        ):
            break
        if not any(isinstance(b, dict) and b.get("type") == "tool_use" for b in blocks):
            break
        count += 1
    return count


def progress_line_reminder(messages: list[dict]) -> str | None:
    """The progress-line reminder after every SILENT_ROUNDS_NUDGE tool rounds
    with no text in a row; None otherwise."""
    silent = silent_tool_rounds(messages)
    if silent and silent % SILENT_ROUNDS_NUDGE == 0:
        return PROGRESS_LINE_REMINDER
    return None


def inject_reminder(messages: list[dict], text: str) -> bool:
    """Append a reminder text block to the LAST user message in place.

    Returns True when injected. Only user-role tails are eligible (that is
    where the loop sits when it is about to call the model again).
    """
    if not messages or not text:
        return False
    last = messages[-1]
    if last.get("role") != "user":
        return False
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = [{"type": "text", "text": content}] if content else []
        content = last["content"]
    if not isinstance(content, list):
        return False
    content.append({"type": "text", "text": text})
    return True
