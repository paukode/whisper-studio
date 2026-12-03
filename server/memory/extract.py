"""Memory extraction pipeline: post-query background agent.

After each chat turn (when stop_reason != tool_use), fires a background
agent to extract memories from the conversation. The agent is restricted
to memory tools + read-only workspace tools.

Runs with or without a workspace: with one, the agent sees both tiers and
routes writes by scope; without one, everything lands in global memory.
Cursor/throttle state is keyed by session id (a cursor is an index into one
session's message list). It is always
persisted in the GLOBAL tier dir: a session can connect or disconnect a
workspace mid-life, so a workspace-dependent anchor would lose the cursor
on every flip.
"""

import json
import logging
import os

from server.memory.memdir import ensure_global_memory_dir, ensure_memory_dir
from server.memory.scan import build_manifest, scan_memory_files
from server.tool_dispatch import resolved_name

log = logging.getLogger("whisper-studio")

# Throttle: extract every N chat turns
DEFAULT_EXTRACT_INTERVAL = 3

# Cursor + throttle state per session id (in-memory, persisted to .cursor.json
# so a server restart does not reset either: a lost cursor would re-extract old
# messages, and a lost turn counter would thin extraction for short sessions)
_cursors: dict[str, int] = {}  # session_id -> last processed message index
_turn_counters: dict[str, int] = {}  # session_id -> turns since last extraction
_inflight: set[str] = set()  # session_ids with an extraction agent running
# The one review that waits behind a running one, per session: the arguments
# of the latest turn end. A later turn end replaces it, so the waiting review
# always reads the latest state and never more than one waits.
_queued: dict[str, dict] = {}

# Cap on persisted per-session cursor entries (oldest dropped first)
_MAX_CURSOR_SESSIONS = 200
# Cap on in-memory per-session state (a long-lived server would otherwise
# accumulate two ints per session ever chatted in)
_MAX_STATE_SESSIONS = 1000


def drop_session(session_id: str) -> None:
    """Forget per-session extraction state. Wired to session deletion."""
    _cursors.pop(session_id, None)
    _turn_counters.pop(session_id, None)
    _inflight.discard(session_id)
    _queued.pop(session_id, None)


def _trim_state() -> None:
    """Bound the in-memory dicts (oldest inserted dropped first)."""
    while len(_cursors) > _MAX_STATE_SESSIONS:
        _cursors.pop(next(iter(_cursors)))
    while len(_turn_counters) > _MAX_STATE_SESSIONS:
        _turn_counters.pop(next(iter(_turn_counters)))


def _cursor_path(memory_dir: str) -> str:
    return os.path.join(memory_dir, ".cursor.json")


def _load_state(memory_dir: str) -> dict:
    """Raw persisted state: {"sessions": {sid: cursor}, "turns": {sid: count}}."""
    try:
        with open(_cursor_path(memory_dir)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _load_cursor(memory_dir: str, session_id: str) -> int:
    """Load this session's cursor from disk. Returns 0 if not found."""
    try:
        return int(_load_state(memory_dir).get("sessions", {}).get(session_id, 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _load_turns(memory_dir: str, session_id: str) -> int:
    """Load this session's turns-since-last-extraction counter (0 if unknown)."""
    try:
        return int(_load_state(memory_dir).get("turns", {}).get(session_id, 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def _save_state(
    memory_dir: str, session_id: str, *, cursor: int | None = None, turns: int | None = None
) -> None:
    """Persist this session's cursor and/or turn counter, keeping at most
    _MAX_CURSOR_SESSIONS entries per map. Maps not being written are carried
    through unchanged, so a cursor save never drops the turn counters."""
    path = _cursor_path(memory_dir)
    data = _load_state(memory_dir)
    out = {}
    for key, value in (("sessions", cursor), ("turns", turns)):
        entries = data.get(key)
        if not isinstance(entries, dict):
            entries = {}
        if value is not None:
            # Re-insert to refresh recency (dicts keep insertion order)
            entries.pop(session_id, None)
            entries[session_id] = value
            while len(entries) > _MAX_CURSOR_SESSIONS:
                entries.pop(next(iter(entries)))
        out[key] = entries
    try:
        with open(path, "w") as f:
            json.dump(out, f)
    except OSError as e:
        log.warning("Failed to save extraction state: %s", e)


# The tools with which a turn changes the memory store, and how a result that
# changed it starts (server/memory/executor.py).
_MEMORY_CHANGE_TOOLS = frozenset({"Memory.write", "Memory.delete"})
_MEMORY_CHANGED_PREFIXES = ("Memory file saved:", "Memory file deleted:")


def _result_text(block: dict) -> str:
    content = block.get("content", "")
    if isinstance(content, list):
        return "".join(
            str(p.get("text", ""))
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return content if isinstance(content, str) else ""


def _has_memory_writes_in_messages(messages: list[dict], since_index: int) -> bool:
    """True when the model itself changed the memory store since the cursor:
    a Memory.write or Memory.delete call whose result says the file was saved
    or deleted. A refused, blocked or failed call changed nothing, so the
    review still runs."""
    call_ids: set[str] = set()
    for msg in messages[since_index:]:
        content = msg.get("content", "")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if msg.get("role") == "assistant" and block.get("type") == "tool_use":
                if resolved_name(block) in _MEMORY_CHANGE_TOOLS:
                    call_ids.add(str(block.get("id") or ""))
            elif (
                block.get("type") == "tool_result"
                and str(block.get("tool_use_id") or "") in call_ids
                and not block.get("is_error")
                and _result_text(block).startswith(_MEMORY_CHANGED_PREFIXES)
            ):
                return True
    return False


async def maybe_extract_memory(
    *,
    messages: list[dict],
    session_id: str,
    ws_path: str | None,
    model_id: str,
    fork=None,
) -> None:
    """Post-query hook. Called as background task (fire-and-forget).

    ``fork`` (a server.memory.review_fork.ReviewFork) lets the review replay
    the turn's own cached request instead of re-sending an excerpt; None (or
    a disabled flag) keeps the excerpt-based extraction agent.

    Guards:
    0. Local mode records nothing: the review and the extraction agent run on
       a cloud model, and a cloud turn that ends after a switch to Local must
       not replay itself to Bedrock. Checked before the throttle, so no slice
       is marked processed without being reviewed. The auto_memory flag's
       local_mode_note tells the user.
    1. Feature flag must be enabled (via ensure_*_memory_dir)
    2. Throttle: only every N turns
    3. In-flight: one review per session at a time. A review that comes due
       while another runs waits in ``_queued``; a later one replaces it, so at
       most one waits and it reads the latest messages.
    4. Mutual exclusion: when the model itself wrote or deleted memory since
       the cursor, no review runs and the cursor moves as if one had
    5. Cursor: only process new messages; claimed BEFORE the agent runs so
       overlapping turns cannot double-extract the same slice
    """
    from server.infrastructure.cloud_guard import cloud_allowed

    if not cloud_allowed():
        log.debug("Skipping auto-memory extraction: Local mode records no memories")
        return
    try:
        # The global dir doubles as the cursor anchor; ensure_* helpers
        # return None when auto_memory is off, gating the whole pipeline.
        global_dir = ensure_global_memory_dir()
        if not global_dir:
            return

        # Throttle. The counter is persisted so short sessions keep
        # accumulating toward the every-N cadence across server restarts
        # instead of restarting from zero each boot.
        turns = _turn_counters.get(session_id)
        if turns is None:
            turns = _load_turns(global_dir, session_id)
        turns += 1
        _turn_counters[session_id] = turns if turns < DEFAULT_EXTRACT_INTERVAL else 0
        _save_state(global_dir, session_id, turns=_turn_counters[session_id])
        if turns < DEFAULT_EXTRACT_INTERVAL:
            _trim_state()
            return

        job = {"messages": messages, "ws_path": ws_path, "model_id": model_id, "fork": fork}
        # One review per session at a time. It takes several model calls; a
        # turn that ends meanwhile leaves its state for one more review.
        if session_id in _inflight:
            _queued[session_id] = job
            log.info("Review still in flight: the latest turn waits for it")
            return
        _inflight.add(session_id)
        try:
            while job is not None:
                try:
                    await _review_slice(session_id=session_id, **job)
                except Exception as e:
                    log.error("Memory extraction failed: %s", e, exc_info=True)
                job = _queued.pop(session_id, None)
        finally:
            _inflight.discard(session_id)
            _queued.pop(session_id, None)

    except Exception as e:
        log.error("Memory extraction failed: %s", e, exc_info=True)


async def _review_slice(
    *, messages: list[dict], session_id: str, ws_path: str | None, model_id: str, fork
) -> None:
    """Review the messages after the session's cursor, once. The caller holds
    the session's in-flight mark."""
    from server.infrastructure.cloud_guard import cloud_allowed

    # Read again here: a review that waited may start after a switch to Local.
    global_dir = ensure_global_memory_dir() if cloud_allowed() else None
    if not global_dir:
        return
    project_dir = ensure_memory_dir(ws_path)

    cursor = _cursors.get(session_id)
    if cursor is None:
        cursor = _load_cursor(global_dir, session_id)
        _cursors[session_id] = cursor
    # A cursor beyond the list means it was persisted by a longer, stale
    # copy of this session (e.g. the session was truncated); reset.
    if cursor > len(messages):
        cursor = 0

    new_messages = messages[cursor:]
    if not new_messages:
        return

    # Claim the slice up front: a failed run skips these messages rather
    # than risking duplicate extraction from a concurrent retry.
    _cursors[session_id] = len(messages)
    _save_state(global_dir, session_id, cursor=len(messages))
    _trim_state()

    # The turn did the review's job itself: the slice counts as reviewed.
    if _has_memory_writes_in_messages(messages, cursor):
        log.info("Skipping extraction, model already wrote memory")
        return

    if fork is not None and _fork_route(fork):
        await _run_review_fork(
            fork,
            since_index=cursor,
            global_dir=global_dir,
            project_dir=project_dir,
            session_id=session_id,
        )
        return
    done = await _run_extraction(
        new_messages,
        global_dir=global_dir,
        project_dir=project_dir,
        model_id=model_id,
        session_id=session_id,
    )
    if not done:
        # A limit stopped the run part way: the slice is not done,
        # so the next trigger extracts it again.
        _cursors[session_id] = cursor
        _save_state(global_dir, session_id, cursor=cursor)


def _fork_route(fork) -> bool:
    """True when the review should run as a fork of the live turn: the flag is
    on, the provider can be forked, and ``auxiliary_models.learning_review``
    is unset, "main", or the turn's own model. A different configured model
    means the user wants the cheaper excerpt-based agent on that model."""
    from server.infrastructure.auxiliary import MAIN, aux_model_key
    from server.infrastructure.feature_flags import is_enabled
    from server.memory.review_fork import supports_fork

    if not is_enabled("learning_review_fork") or not supports_fork(fork.adapter):
        return False
    key = aux_model_key("learning_review", MAIN)
    return key in (MAIN, fork.model_key)


def _review_model_override(model_id: str) -> str | None:
    """Explicit model for the excerpt-based agent when ``learning_review`` names
    a chat_models key other than the session model; None keeps ``model_id``."""
    from server.chat.infra import _get_chat_models
    from server.infrastructure.auxiliary import MAIN, aux_model_key

    key = aux_model_key("learning_review", MAIN)
    if key == MAIN:
        return None
    return _get_chat_models().get(key) or None


async def _run_review_fork(
    fork,
    *,
    since_index: int,
    global_dir: str | None,
    project_dir: str | None,
    session_id: str,
) -> None:
    """Cache-parity review: replay the turn's request plus one review message."""
    from server.infrastructure.feature_flags import is_enabled
    from server.memory.review_fork import run_review

    before = _store_snapshot(global_dir, project_dir)
    skills_before = _skills_snapshot()
    stats = await run_review(
        fork,
        since_index=since_index,
        review_skills=is_enabled("skill_self_improvement"),
        project_scope=bool(project_dir),
        existing_memory=_review_manifest(global_dir, project_dir),
    )
    log.info(
        "Learning review (fork) %s: rounds=%d tools=%s cache_read=%d in=%d out=%d",
        stats.get("ended"),
        stats.get("rounds", 0),
        stats.get("tool_calls"),
        stats.get("cache_read_tokens", 0),
        stats.get("input_tokens", 0),
        stats.get("output_tokens", 0),
    )
    after = _store_snapshot(global_dir, project_dir)
    writes = sum(1 for k, sig in after.items() if before.get(k) != sig)
    deletes = sum(1 for k in before if k not in after)
    skills_after = _skills_snapshot()
    skill_changes = sum(1 for k, sig in skills_after.items() if skills_before.get(k) != sig) + sum(
        1 for k in skills_before if k not in skills_after
    )
    if writes or deletes or skill_changes:
        publish_memory_event(
            session_id, action="extracted", writes=writes, deletes=deletes, skills=skill_changes
        )


def _skills_snapshot() -> dict[str, tuple]:
    """(skill name) -> (mtime, size) of every skill's markdown, for change detection."""
    import server.skills as _sk

    out: dict[str, tuple] = {}
    for name, skill in (_sk.SKILLS or {}).items():
        path = None
        if skill.get("skill_dir"):
            for fn in ("SKILL.md", "skill.md"):
                cand = os.path.join(skill["skill_dir"], fn)
                if os.path.isfile(cand):
                    path = cand
                    break
        if path:
            try:
                st = os.stat(path)
            except FileNotFoundError:
                continue  # deleted since the isfile check
            out[name] = (st.st_mtime, st.st_size)
        else:
            out[name] = (0, len(skill.get("body") or ""))
    return out


def _tier_manifest(global_dir: str | None, project_dir: str | None) -> str:
    """Existing-memory manifest with one section per live tier."""
    sections = []
    if global_dir:
        files = scan_memory_files(global_dir)
        sections.append(f"### Global (cross-workspace)\n{build_manifest(files)}")
    if project_dir:
        files = scan_memory_files(project_dir)
        sections.append(f"### Project (this workspace)\n{build_manifest(files)}")
    return "\n\n".join(sections) if sections else "(no memory files)"


# How much of one description the review's list of existing files carries.
_REVIEW_DESCRIPTION_CHARS = 160


def _review_manifest(global_dir: str | None, project_dir: str | None) -> str:
    """The existing memory files for the review's message: one line per file
    (scope, name, type, description), sorted by name. It carries what
    Memory.list would return, so the review spends no model call on it, and
    no date or size, so the same store always gives the same text."""
    lines = []
    for scope, d in (("global", global_dir), ("project", project_dir)):
        if not d:
            continue
        for m in sorted(scan_memory_files(d), key=lambda m: m.filename):
            tag = f" [{m.type}]" if m.type else ""
            desc = " ".join(str(m.description or "").split())[:_REVIEW_DESCRIPTION_CHARS]
            lines.append(f"- {scope}/{m.filename}{tag}" + (f": {desc}" if desc else ""))
    return "\n".join(lines) if lines else "(no memory files yet)"


async def _run_extraction(
    new_messages: list[dict],
    *,
    global_dir: str | None,
    project_dir: str | None,
    model_id: str,
    session_id: str,
) -> bool:
    """Run extraction agent on new messages. False when a limit stopped it
    before it finished (server.agents.outcome): the caller gives the slice
    back. A failure stays claimed, so a broken run is not repeated."""
    from server.agents.runtime import run_agent

    # Build transcript excerpt from new messages
    excerpt_parts = []
    for msg in new_messages:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        if isinstance(content, list):
            text_parts = []
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        text_parts.append(block.get("text", ""))
                    elif block.get("type") == "tool_result":
                        text_parts.append(f"[tool result: {block.get('content', '')[:200]}]")
                elif isinstance(block, str):
                    text_parts.append(block)
            content = " ".join(text_parts)
        if content:
            excerpt_parts.append(f"{role}: {content[:500]}")

    excerpt = "\n".join(excerpt_parts[-20:])  # Last 20 messages, truncated

    # Pre-scan existing memories for context
    manifest = _tier_manifest(global_dir, project_dir)

    if project_dir:
        scope_note = (
            "Both memory tiers are available. Route each memory with the scope "
            "parameter: scope='global' for cross-project facts (user preferences, "
            "role, general feedback), scope='project' for facts tied to this "
            "workspace (goals, deadlines, repo-specific references)."
        )
    else:
        scope_note = (
            "No workspace is open, so only global memory is available. "
            "Save only cross-project facts (scope='global'); skip anything "
            "that is meaningless outside this conversation's missing project."
        )

    task = (
        f"Review the following conversation excerpt and extract important memories.\n\n"
        f"## Existing Memories\n{manifest}\n\n"
        f"## Recent Conversation\n{excerpt}\n\n"
        f"{scope_note} "
        f"Use Memory (action write) to save new memories or update existing ones. "
        f"Use Memory (action read) to check existing files before overwriting. "
        f"Be selective: only save what would be valuable in future sessions. "
        f"If the user corrected a repeatable workflow, encode it with SkillManage "
        f"(view the relevant skill first) rather than as a memory."
    )

    # Snapshot the stores before the agent runs: the event must report what
    # actually CHANGED on disk. tools_called counts attempted calls, so a
    # write blocked by the secret scanner (or failing on OSError) would
    # otherwise toast "1 memory saved" while the store is unchanged.
    before = _store_snapshot(global_dir, project_dir)

    result = await run_agent(
        task,
        agent_type="memory_extractor",
        session_id=session_id,
        depth=1,  # Prevent recursive extraction
        # auxiliary_models.learning_review may pin a cheaper model for this agent.
        model_id_override=_review_model_override(model_id),
        cost_source="memory",
    )

    if result.status == "completed":
        log.info(
            "Memory extraction completed: %d turns, tools: %s",
            result.turns_used,
            result.tools_called,
        )
        after = _store_snapshot(global_dir, project_dir)
        writes = sum(1 for k, sig in after.items() if before.get(k) != sig)
        deletes = sum(1 for k in before if k not in after)
        if writes or deletes:
            publish_memory_event(session_id, action="extracted", writes=writes, deletes=deletes)
    else:
        log.warning(
            "Memory extraction %s (%s): %s", result.status, result.stop_reason, result.output[:200]
        )
    return not result.stopped_early


def _store_snapshot(global_dir: str | None, project_dir: str | None) -> dict[str, tuple]:
    """(scope, filename) -> (mtime, size) for every topic file in the live tiers."""
    snapshot: dict[str, tuple] = {}
    for scope, d in (("global", global_dir), ("project", project_dir)):
        if not d:
            continue
        for m in scan_memory_files(d):
            snapshot[f"{scope}/{m.filename}"] = (m.mtime, m.size)
    return snapshot


def publish_memory_event(session_id: str, **payload) -> None:
    """Surface memory activity on the session's long-lived event stream.

    Extraction finishes after the chat SSE closed, so the per-turn stream
    cannot carry this; the multiplexed /api/sessions/events stream (also used
    for cron events) outlives the turn. A failure reaches the caller's handler.
    """
    from server.agents.event_bus import event_bus

    event_bus.publish(session_id, {"type": "memory_event", "memoryEvent": payload})
