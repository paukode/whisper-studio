"""Which rows of a message list belong to the current turn.

The loop files more than the user's words under role=user: tool results,
completion gate feedback, a mid-turn message or reminder written after an
assistant tail (runner._remind), the max_tokens continuation (its own opening
sentence, so a user who types "continue where you left off" still starts a
turn), the salvage round's note (runner.py) and a scheduled run's verifier
row (cron_run.py). Those rows carry a turn on and never start one. A
compaction summary is not listed: once it has replaced the prompt it is the
best anchor left, and it quotes the user verbatim.

Pure functions over the provider-neutral message list.
"""

from __future__ import annotations

# The opening sentence of continuation.CONTINUE_AFTER_MAX_TOKENS.
CONTINUE_PREFIX = "Continue exactly where you left off. Do not repeat anything."

ENGINE_PREFIXES = (
    "[completion gate]",
    "<user_message_mid_turn>",
    "<system-reminder>",
    CONTINUE_PREFIX,
    "[The conversation no longer fits",
    "[verify]",
)


def _texts(content) -> list[str]:
    """The text of each text block of one message (a string is one block)."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [
        str(b.get("text", "")) for b in content if isinstance(b, dict) and b.get("type") == "text"
    ]


def is_user_prompt(m: dict) -> bool:
    """A real user turn, as opposed to tool results, gate feedback or other
    engine rows that the loop also files under role=user. A row of blocks is
    the user's when it carries no tool result and either holds an image or a
    document with no text, or has a text block of their own: the
    background-task note (agents/completion_inject.py) goes in front of the
    prompt as a block of its own, while an engine row holds engine text
    only."""
    if m.get("role") != "user":
        return False
    content = m.get("content")
    if isinstance(content, str):
        return not content.startswith(ENGINE_PREFIXES)
    if isinstance(content, list):
        blocks = [b for b in content if isinstance(b, dict)]
        if not blocks or any(b.get("type") == "tool_result" for b in blocks):
            return False
        texts = _texts(blocks)
        if not texts:
            return True
        return any(not t.startswith(ENGINE_PREFIXES) for t in texts)
    return False


def turn_messages(messages: list) -> list:
    """Messages since the last real user prompt (the current turn)."""
    for i in range(len(messages) - 1, -1, -1):
        if is_user_prompt(messages[i]):
            return messages[i + 1 :]
    return list(messages)
