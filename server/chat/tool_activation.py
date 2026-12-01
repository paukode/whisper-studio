"""Per-session activation registry for deferred tools.

The tools array is fixed for a whole turn: it sits at the front of every
request, so a change to it costs the provider's prompt cache for everything
after it. The registry therefore keeps two ordered lists per key. ADVERTISED
is what the running turn's tools array holds after the core set, and nothing
adds to it while the turn runs. FOUND is what the turn has loaded since it
began: a tool_search match, the artifact tools after create_artifact, a
skill. A found tool is callable at once through the dispatcher
(server/tool_dispatch.py) and joins ADVERTISED when the next turn begins
(``begin_turn``), appended in the order it was found.

In-memory and lock-guarded (like engine/pause.paused_sessions). Durability
without persistence: ``activate_from_history`` re-derives the set from the
conversation itself at turn start: any tool the model already called in
visible history counts as found, in first-seen order. Restarts are
self-healing, the order stays deterministic (cache-friendly), and nothing
touches the database.
"""

import threading

_lock = threading.Lock()
# key -> the names the running turn advertises after the core set (append-only)
_advertised: dict[str, list[str]] = {}
# key -> the names found since that turn began, in the order they were found
_found: dict[str, list[str]] = {}
_MAX_SESSIONS = 512


def _evict_for(session_id: str) -> None:
    """Make room for a new key (caller holds the lock)."""
    if session_id in _advertised or session_id in _found:
        return
    keys = list(dict.fromkeys([*_advertised, *_found]))
    if len(keys) >= _MAX_SESSIONS:
        _advertised.pop(keys[0], None)
        _found.pop(keys[0], None)


def activate(session_id: str, names: list[str]) -> list[str]:
    """Record tools as found for a session; returns the names newly added.

    They are not advertised to the running turn: its tools array is fixed.
    The next turn advertises them (``begin_turn``)."""
    if not session_id or not names:
        return []
    with _lock:
        _evict_for(session_id)
        known = set(_advertised.get(session_id, ()))
        found = _found.setdefault(session_id, [])
        added = []
        for name in names:
            if name and name not in known and name not in found:
                found.append(name)
                added.append(name)
        return added


def begin_turn(session_id: str) -> list[str]:
    """A new turn starts: everything found so far joins the advertised list,
    after what is already there. Returns the names that joined. Called before
    the turn's first request and never again while it runs (an approval
    continuation is the same turn and does not call it)."""
    if not session_id:
        return []
    with _lock:
        joined = _found.pop(session_id, [])
        if joined:
            # Reinsert: the eviction order follows the last use.
            current = _advertised.pop(session_id, [])
            _advertised[session_id] = current + [n for n in joined if n not in current]
        return joined


def get_ordered(session_id: str) -> list[str]:
    """The names the running turn advertises after the core set."""
    with _lock:
        return list(_advertised.get(session_id, ()))


def forget(session_id: str) -> None:
    """Drop a key's activations: an agent run's own set when the run ends."""
    with _lock:
        _advertised.pop(session_id, None)
        _found.pop(session_id, None)


def activate_from_history(
    session_id: str, messages: list[dict], *, new_turn: bool = True
) -> list[str]:
    """The turn-start step: every tool the model already used in this history
    counts as found, and a new turn then advertises what was found.

    Scans assistant tool_use blocks in first-seen order; a dispatcher call
    counts as the tool it named. ``new_turn`` False is a continuation of a
    paused turn (an approval, an answered question): the history is still
    read, and the tools array stays as the paused turn had it.
    """
    if not session_id:
        return []
    from server.tool_dispatch import DISPATCH_TOOL_NAME, resolved_name

    names: list[str] = []
    seen: set[str] = set()
    for msg in messages or []:
        if msg.get("role") != "assistant":
            continue
        # An artifact delivered earlier (persisted as programArtifact on the
        # assistant row; the tool_use itself is not kept) means the model must
        # be able to read and edit it now. Checked before the content-shape
        # filter: persisted assistant rows carry plain-string content.
        if isinstance(msg.get("programArtifact"), dict) and "create_artifact" not in seen:
            seen.add("create_artifact")
            names.append("create_artifact")
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = resolved_name(block)
                if name and name != DISPATCH_TOOL_NAME and name not in seen:
                    seen.add(name)
                    names.append(name)
    # Tool families: using one member advertises the rest.
    from server.artifacts import ARTIFACT_TOOL_FAMILY

    if any(n in ARTIFACT_TOOL_FAMILY for n in names):
        for member in ("read_artifact", "edit_artifact"):
            if member not in seen:
                seen.add(member)
                names.append(member)
    added = activate(session_id, names)
    if new_turn:
        begin_turn(session_id)
    return added
