"""The state of a session that changes from turn to turn, sent as a message.

Memory, session memory, git status and the task list are data, not rules.
They used to be the tail of the system prompt. The system prompt is at the
front of every request (a GPT or an on-device request carries it as one
item), so data that changed between two turns made the provider read the
whole request again at the full price. Now the system prompt holds only text
that stays the same for a session, and this data goes into the user message
of the turn it belongs to, as a leading block of its own. The message is the
newest row of the conversation, so everything before it is unchanged.

The block is written once, when the turn starts, and stays in the turn's
message for every round of it (an approval continuation and a compaction
inside the turn keep the turn's own message). It opens with
``<system-reminder>``: the completion gate and the summary of a compaction
already read such a block as text from the app, not as the user's words.
"""

from __future__ import annotations

OPENING = (
    "<system-reminder>State of this session, written by the app when this turn began. "
    "It is not part of the user's message.\n"
)
CLOSING = "\n</system-reminder>"


def state_block(state: str) -> str:
    """The text of the block that carries ``state``."""
    return f"{OPENING}{state.strip()}{CLOSING}"


def inject_turn_state(messages: list[dict], state: str) -> bool:
    """Put ``state`` at the front of the last user message. Call it on a new
    turn only: a continuation of a paused turn keeps the message that turn
    began with. Returns False when there is nothing to add or no user message
    to add it to."""
    if not (state or "").strip() or not messages or messages[-1].get("role") != "user":
        return False
    note = {"type": "text", "text": state_block(state)}
    last = messages[-1]
    content = last.get("content")
    if isinstance(content, str):
        last["content"] = [note, {"type": "text", "text": content}] if content else [note]
    elif isinstance(content, list):
        content.insert(0, note)
    else:
        return False
    return True
