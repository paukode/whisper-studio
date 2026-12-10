"""
Per-session file read tracking: repeat reads, staleness detection, write gate.

A repeat read (the same file and the same range, the file unchanged) gets
one sentence that points at the earlier result, never the content a second
time. That is only true while the earlier result is in the conversation the
model sees, so the turn engine says which reads are (``reads_in_context``,
set for each tool batch from the live message list by
server/chat/engine/tool_rounds.py). Whatever removes results from the
conversation (a summary, the clearing of old results after a long pause, a
new turn, which is rebuilt from text only) therefore resets it with no call
from here: the result is gone from the list, so the read returns the content
again. A caller that sets nothing (a workflow, the memory review) never gets
the sentence.

The gate is for a whole-file write (Write.replace): the session must know
the whole file as it is on disk, or the write replaces content the model
never saw. An edit (Edit) has no gate: it replaces text that must
match the file on disk exactly, so it cannot act on content that is stale or
unseen. A model that read the file through a shell command (cat, grep) used
to lose two calls to "must read file before writing" on each such edit.

Keyed by (session key, the file's resolved absolute path), so a read through
a relative path and a write through the absolute one (or the reverse) are
the same file, and the same relative path in another workspace is not. The
session key is the session id in the chat and the session id with the agent
id in an agent (server/agent_scope.py): a fresh agent knows no file the chat
read, and its reads do not count for the chat. A fork starts with a copy of
its caller's reads (``copy_scope``). The only server module it imports is
that leaf.
"""

import os
import re
from contextvars import ContextVar

from server import agent_scope

# The (path as the call gave it, offset, limit) of each Read call
# whose result, with file text in it, is still in the running turn's
# messages. None: no conversation is known, so no read counts as a repeat.
reads_in_context: ContextVar[frozenset[tuple[str, int | None, int | None]] | None] = ContextVar(
    "reads_in_context", default=None
)

# What a repeat read returns opens with this (server/tool_meta.py reads it).
UNCHANGED_PREFIX = "File unchanged since the earlier read"
# One line of a Read result: a line number, a tab, the text.
_NUMBERED_LINE_RE = re.compile(r"^ *\d+\t", re.MULTILINE)


def read_key(tool_input: dict) -> tuple[str, int | None, int | None]:
    """How one Read call names what it reads, the same for the call
    that runs now and for the calls found in the messages."""
    return (
        str(tool_input.get("path", "")).strip(),
        tool_input.get("offset", 1),
        tool_input.get("limit"),
    )


def reads_in_messages(messages: list) -> frozenset[tuple[str, int | None, int | None]]:
    """The Read calls of ``messages`` whose result still holds file
    text (not an error, not the repeat-read sentence, not a cleared marker)."""
    from server.tool_dispatch import resolved_call

    calls: dict[str, tuple[str, int | None, int | None]] = {}
    found: set[tuple[str, int | None, int | None]] = set()
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                # A read sent through the dispatcher is the same read.
                name, given = resolved_call(block)
                if name == "Read" and isinstance(block.get("input"), dict):
                    calls[str(block.get("id") or "")] = read_key(given)
            elif block.get("type") == "tool_result":
                key = calls.get(str(block.get("tool_use_id") or ""))
                text = block.get("content")
                if key and isinstance(text, str) and _NUMBERED_LINE_RE.search(text):
                    found.add(key)
    return frozenset(found)


_read_state: dict[tuple[str, str], dict] = {}


def _key(session_id: str, abs_path: str) -> tuple[str, str]:
    return agent_scope.key(session_id), os.path.realpath(abs_path)


def record_read(
    session_id: str,
    abs_path: str,
    offset: int | None,
    limit: int | None,
    line_count: int,
    total_lines: int | None = None,
):
    """Record a file read with mtime and parameters.

    A read that returned every line counts as a read of the whole file, with
    or without a limit. A read of one part after a read of the whole file
    keeps the whole-file read while the file stays unchanged."""
    start = max(offset or 1, 1)
    full_read = (offset in (None, 1) and limit is None) or (
        total_lines is not None and start == 1 and start + line_count - 1 >= total_lines
    )
    try:
        mtime = os.path.getmtime(abs_path)
    except OSError:
        return
    key = _key(session_id, abs_path)
    previous = _read_state.get(key)
    ranges: set = set()
    if previous is not None and previous["mtime"] == mtime:
        full_read = full_read or previous["full_read"]
        ranges = previous["ranges"]
    ranges.add((offset, limit))
    _read_state[key] = {"mtime": mtime, "full_read": full_read, "ranges": ranges}


def record_write(session_id: str, abs_path: str, whole: bool = True):
    """Record that the app just wrote ``abs_path`` for this session (a write,
    an edit or a create, inline or approved on a card).

    After a write or a create (``whole``) the session knows the whole file,
    so a second write needs no re-read; without this every second write of a
    file failed as "modified since last read". After an edit the session
    knows the whole file only when it knew it before the edit: an edit of a
    file it never read whole leaves a whole-file write still asking for a
    read. Only the write itself counts: a formatter that changes the file
    afterwards moves the mtime, and the next write asks for a re-read. A
    later read returns the content, never the repeat-read sentence: the
    session read no range of the file as it is now."""
    try:
        mtime = os.path.getmtime(abs_path)
    except OSError:
        return
    key = _key(session_id, abs_path)
    previous = _read_state.get(key)
    _read_state[key] = {
        "mtime": mtime,
        "full_read": whole or bool(previous and previous["full_read"]),
        "ranges": set(),
    }


_READ_FIRST = "Read the file first (Read with no offset or limit), then repeat this call."
_READ_WHOLE = (
    "Only part of the file was read. Read it with Read with no offset or limit, "
    "then repeat this call."
)
_READ_AGAIN = (
    "The file changed on disk since it was read. Read it again with Read, then repeat this call."
)


def check_write_allowed(session_id: str, abs_path: str) -> tuple[bool, str]:
    """Whether the session may replace the whole file: it knows all of it and
    the file did not change since. Returns (allowed, reason)."""
    entry = _read_state.get(_key(session_id, abs_path))
    if entry is None:
        return False, _READ_FIRST
    try:
        current_mtime = os.path.getmtime(abs_path)
    except OSError:
        return False, "Cannot stat file."
    if current_mtime != entry["mtime"]:
        return False, _READ_AGAIN
    if not entry["full_read"]:
        return False, _READ_WHOLE
    return True, ""


def check_repeat_read(
    session_id: str,
    abs_path: str,
    tool_input: dict,
) -> str | None:
    """The sentence for a repeat read, or None when the content must be
    returned: this session read the same range of the file, the file did not
    change since, and that result is still in the conversation
    (``reads_in_context``)."""
    in_context = reads_in_context.get()
    key = read_key(tool_input)
    if not in_context or key not in in_context:
        return None
    entry = _read_state.get(_key(session_id, abs_path))
    if entry is None or (key[1], key[2]) not in entry["ranges"]:
        return None
    try:
        if os.path.getmtime(abs_path) != entry["mtime"]:
            return None
    except OSError:
        return None
    return (
        f"{UNCHANGED_PREFIX} of {key[0]} in this conversation. "
        "Use that result: it is still current."
    )


def clear_session(session_id: str):
    """Remove all entries for a session, its agents' entries included."""
    keys = [k for k in _read_state if agent_scope.of_session(k[0], session_id)]
    for k in keys:
        del _read_state[k]


def clear_scope(session_id: str, scope: str) -> None:
    """Remove the entries of one agent of a session, when its run ends."""
    owner = agent_scope.key_for(session_id, scope)
    for k in [k for k in _read_state if k[0] == owner]:
        del _read_state[k]


def copy_scope(session_id: str, source: str | None, target: str) -> None:
    """Give agent ``target`` a copy of the reads of ``source`` (the chat when
    None): a fork starts knowing what its caller read. Later reads and writes
    of either one do not change the other."""
    owner = agent_scope.key_for(session_id, source)
    into = agent_scope.key_for(session_id, target)
    for (who, path), entry in list(_read_state.items()):
        if who == owner:
            _read_state[(into, path)] = {**entry, "ranges": set(entry["ranges"])}


def forget(session_id: str, abs_path: str):
    """Forget what the session knew of one file, in the chat and in each of
    its agents: the app put back an older copy of it
    (server/workspace/rewind.py), so the next whole-file write asks for a
    read and the next read returns the content."""
    path = os.path.realpath(abs_path)
    for k in [k for k in _read_state if k[1] == path and agent_scope.of_session(k[0], session_id)]:
        del _read_state[k]
