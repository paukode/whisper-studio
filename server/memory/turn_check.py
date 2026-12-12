"""The memory check at the end of a turn.

The memory prompt (memdir.instructions) tells the model when to save a fact,
but a prompt alone does not make it save: in practice turns of real work
ended with nothing saved. So the runner asks this module, once per turn,
before the turn ends. A turn that ran at least ``MIN_TOOL_ROUNDS`` rounds of
tools and wrote nothing to a memory folder (and recorded no rule) is sent
back one time with ``NUDGE``: the model saves what a later session needs, or
ends the turn with no more text. Short turns, turns that saved something,
and turns with memory off are never sent back.
"""

from __future__ import annotations

import os

# Rounds of tool calls that count as real work.
MIN_TOOL_ROUNDS = 5

# The tools that write a file the model names by path (handler-resolved
# surface names, as server/code_tools/turn_checks.py reads them).
_WRITE_TOOLS = frozenset({"Write.replace", "Edit", "Write.create", "SaveFile"})

# A rule recorded with Remember is a save too.
_RULE_TOOLS = frozenset({"Remember"})

MARKER = "[memory check]"

NUDGE = (
    f"{MARKER} This turn did work and saved no memory fact. Before the turn ends, "
    "decide if a later session needs a fact from this turn. Use the Memory section "
    "of your instructions: a decision, a constraint, a correction or a confirmed "
    "approach from the user, a root cause, a setup that works, an approach that "
    "failed. If yes, save the fact now with Write and add its index line. If no, "
    "end the turn. In both cases, do not write more text to the user and do not "
    "mention this check."
)


def _tool_calls(messages: list):
    """(resolved name, input, assistant message index) of each tool call of
    the current turn."""
    from server.chat.turn_rows import turn_messages
    from server.tool_dispatch import resolved_call

    for i, m in enumerate(turn_messages(messages)):
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        content = m.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name, given = resolved_call(block)
                yield name, given, i


def _already_asked(messages: list) -> bool:
    from server.chat.turn_rows import turn_messages

    for m in turn_messages(messages):
        content = m.get("content") if isinstance(m, dict) else None
        if isinstance(content, str) and MARKER in content:
            return True
        if isinstance(content, list) and any(
            isinstance(b, dict) and MARKER in str(b.get("text") or "") for b in content
        ):
            return True
    return False


def _saved(name: str, given: dict, ws_path: str | None) -> bool:
    from server.memory.memdir import in_memory_of

    if name in _RULE_TOOLS:
        return True
    if name not in _WRITE_TOOLS:
        return False
    named = str(given.get("destination") or given.get("path") or "")
    if not named:
        return False
    resolved = os.path.expanduser(named)
    if not os.path.isabs(resolved) and ws_path:
        resolved = os.path.join(ws_path, resolved)
    return os.path.isabs(resolved) and in_memory_of(os.path.realpath(resolved), ws_path)


def nudge(messages: list, ws_path: str | None) -> str | None:
    """``NUDGE`` when this turn must be sent back to save memory, else None."""
    from server.memory.memdir import enabled

    if not enabled() or _already_asked(messages):
        return None
    rounds: set[int] = set()
    for name, given, index in _tool_calls(messages):
        if _saved(name, given, ws_path):
            return None
        rounds.add(index)
    return NUDGE if len(rounds) >= MIN_TOOL_ROUNDS else None
