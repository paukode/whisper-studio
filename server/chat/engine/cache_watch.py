"""The prompt-cache watch: names what ended the provider's cache.

A provider caches a request by its exact prefix: the settings, the system
text, the tools, then the conversation. One changed byte ends the cache from
that byte on, and the rest of the prompt is billed in full. The token counts
show that it happened, never why. This module records what each model call
sent, and when the cached part of the next call falls, it compares the two
requests and names the first thing that differs.

Each adapter calls ``sent`` with the request as it goes on the wire and
``received`` with the usage of the answer. ``sent`` keeps a fingerprint: a
hash per cache-key setting, per system section, per tool, and per input item
with a running chain over the items, so two requests can be compared item by
item. ``received`` applies the break rule (BREAK_DROP_FRACTION,
BREAK_MIN_TOKENS) and attributes the cause in a fixed order: a setting, the
system text, the tools, an earlier input item, else the time since the last
call.

State is kept per (turn scope, model, cost source) in memory, at most
MAX_KEYS keys. A break writes one ``[cache break]`` warning, one diff file
under ``<data root>/cache-breaks/`` (the newest KEEP_DIFF_FILES are kept) and
a ``cache_break`` entry in the call's cost row (session_costs.count_detail,
read by server.costs.tracker.get_session_cache_breaks).

Resets that are meant to happen are not breaks: the first call of a key, a
summary compaction, an idle clearing of old tool results, the start of a new
user turn (``expect_reset``). What changed there is still logged, one level
lower, because a turn that starts on a cold cache is a cost too.

Nothing here reads tool output for a decision, and nothing here can fail a
turn: every entry point logs and swallows its own errors.
"""

import contextvars
import dataclasses
import difflib
import hashlib
import itertools
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

log = logging.getLogger("whisper-studio")

# ── The break rule ───────────────────────────────────────────────────────────
# A break: the cached tokens fell by more than BREAK_DROP_FRACTION of the
# previous call's AND by at least BREAK_MIN_TOKENS, or a call that is not the
# first of its key reports no cached token for a prompt of BREAK_MIN_TOKENS or
# more.
BREAK_DROP_FRACTION = 0.05
BREAK_MIN_TOKENS = 2_000
# Time since the previous call of the key, for a prompt that did not change.
GAP_SHORT_S = 5 * 60
GAP_LONG_S = 60 * 60

# Keys tracked at once; the least recently used one goes first.
MAX_KEYS = 32
# Diff files kept in the cache-breaks folder.
KEEP_DIFF_FILES = 50
DIFF_FOLDER = "cache-breaks"
# Characters of one item, section or tool kept for a later diff (head and tail).
PART_TEXT_CAP = 2_000
# A string longer than this inside an item is shown by its head and tail only.
_LONG_STRING = 600
_TOOL_TEXTS_MAX = 1_500

LOG_BREAK = "[cache break]"
LOG_RESET = "[cache reset]"
LOG_DRIFT = "[cache drift]"

_REMINDER_HEADS = ("<system-reminder>", "<user_message_mid_turn>", "[completion gate]", "[Hook ")


# ── Fingerprints ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Item:
    """One input item as sent: a content block, a Responses item, a chat row."""

    digest: str
    chars: int
    role: str
    kind: str
    tool: str
    text: str


@dataclass(frozen=True)
class Section:
    name: str
    digest: str
    text: str


@dataclass(frozen=True)
class Fingerprint:
    """What one request sent, reduced to hashes and short texts."""

    settings: dict
    sections: tuple
    system_digest: str
    system_chars: int
    tools: dict  # name -> digest, in wire order
    tools_digest: str
    tools_chars: int
    items: tuple
    chain: tuple  # chain[i] covers items[0..i]

    def describe(self) -> str:
        lines = [f"settings: {json.dumps(self.settings, sort_keys=True)}"]
        lines.append(f"system: {self.system_digest} ({self.system_chars} chars)")
        lines += [f"  section {s.name}: {s.digest} ({len(s.text)} chars)" for s in self.sections]
        lines.append(
            f"tools: {self.tools_digest} ({len(self.tools)} tools, {self.tools_chars} chars)"
        )
        lines.append(
            f"items: {len(self.items)}, {sum(i.chars for i in self.items)} chars, "
            f"chain {self.chain[-1] if self.chain else '-'}"
        )
        return "\n".join(lines)


@dataclass(frozen=True)
class Change:
    """The first difference between two requests, in cache order.

    ``kind`` is "settings", "system", "tools", "item", "removed" or "none"
    (the earlier request is a byte-identical prefix of the later one)."""

    kind: str = "none"
    summary: str = ""
    before: str = ""
    after: str = ""
    index: int = -1


def _feed(h, obj, size: list) -> None:
    """Hash ``obj`` in wire order without building its JSON text. A large
    string (a base64 picture) is encoded once and never copied again.
    ``cache_control`` is left out: the checkpoint moves every round and is
    not part of the cached content."""
    if isinstance(obj, str):
        size[0] += len(obj)
        h.update(b"s")
        h.update(obj.encode("utf-8", "surrogatepass"))
        h.update(b"\0")
    elif isinstance(obj, dict):
        h.update(b"{")
        for key, value in obj.items():
            if key == "cache_control":
                continue
            h.update(str(key).encode("utf-8", "surrogatepass"))
            h.update(b":")
            _feed(h, value, size)
        h.update(b"}")
    elif isinstance(obj, (list, tuple)):
        h.update(b"[")
        for value in obj:
            _feed(h, value, size)
            h.update(b",")
        h.update(b"]")
    else:
        h.update(repr(obj).encode())


def _digest(obj, salt: str = "") -> tuple[str, int]:
    """(hash, characters of text) of ``obj``. ``salt`` is hashed with it and
    not counted: the place of a block in its message."""
    h = hashlib.blake2b(digest_size=8)
    h.update(salt.encode())
    size = [0]
    _feed(h, obj, size)
    return h.hexdigest(), size[0]


def _clip(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    half = cap // 2
    return f"{text[:half]}\n... [{len(text) - 2 * half} chars not shown] ...\n{text[-half:]}"


def _chars(obj) -> int:
    if isinstance(obj, str):
        return len(obj)
    if isinstance(obj, dict):
        return sum(_chars(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return sum(_chars(v) for v in obj)
    return 0


def _shown(obj):
    """``obj`` for a diff: pictures as their size, long strings by head and tail."""
    if isinstance(obj, str):
        if len(obj) <= _LONG_STRING:
            return obj
        if obj.startswith("data:") or " " not in obj[:200]:
            return f"[picture or encoded data, {len(obj)} chars]"
        return _clip(obj, _LONG_STRING)
    if isinstance(obj, dict):
        if obj.get("type") == "image" or "image_url" in obj:
            return {"type": obj.get("type", "image"), "picture": f"[{_chars(obj)} chars]"}
        return {k: _shown(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, (list, tuple)):
        return [_shown(v) for v in obj]
    return obj


def _render(obj) -> str:
    try:
        text = json.dumps(_shown(obj), ensure_ascii=False, indent=1, default=str)
    except (TypeError, ValueError):
        text = repr(_shown(obj))
    return _clip(text, PART_TEXT_CAP)


def _text_kind(text) -> str:
    if isinstance(text, str) and text.lstrip().startswith(_REMINDER_HEADS):
        return "reminder"
    return "text"


def _has_picture(obj) -> bool:
    if isinstance(obj, dict):
        if obj.get("type") in ("image", "input_image") or "image_url" in obj:
            return True
        return any(_has_picture(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_picture(v) for v in obj)
    return False


def _claude_rows(messages):
    """(role, kind, tool, hashed object, salt) per content block of an
    Anthropic messages array. The salt is the role and the block's place in
    its message, so a block that moves to another message counts as changed."""
    names: dict[str, str] = {}
    for message in messages or []:
        role = str(message.get("role", "user")) if isinstance(message, dict) else "user"
        content = message.get("content") if isinstance(message, dict) else message
        if not isinstance(content, list):
            # A string is the API's short form of one text block. The moving
            # cache checkpoint turns the last message's string into that
            # block (server/chat/caching.py), so both forms hash the same.
            yield role, _text_kind(content), "", {"type": "text", "text": content}, f"{role}/0"
            continue
        for at, block in enumerate(content):
            kind, tool = "text", ""
            if isinstance(block, dict):
                kind = str(block.get("type") or "text")
                if kind == "text":
                    kind = _text_kind(block.get("text"))
                elif kind == "tool_use":
                    tool = str(block.get("name") or "")
                    names[str(block.get("id") or "")] = tool
                elif kind == "tool_result":
                    tool = names.get(str(block.get("tool_use_id") or ""), "")
                    if _has_picture(block.get("content")):
                        kind = "tool_result with image"
            yield role, kind, tool, block, f"{role}/{at}"


def _responses_rows(items):
    """(role, kind, tool, hashed object) per Responses input item."""
    names: dict[str, str] = {}
    for item in items or []:
        if not isinstance(item, dict):
            yield "user", "text", "", item
            continue
        kind = item.get("type")
        if kind == "function_call":
            tool = str(item.get("name") or "")
            names[str(item.get("call_id") or "")] = tool
            yield "assistant", "tool_call", tool, item
        elif kind == "function_call_output":
            yield "user", "tool_result", names.get(str(item.get("call_id") or ""), ""), item
        else:
            role = str(item.get("role") or kind or "user")
            content = item.get("content")
            if _has_picture(content):
                kind = "image"
            elif isinstance(content, list) and content:
                last = content[-1]
                kind = _text_kind(last.get("text") if isinstance(last, dict) else last)
            else:
                kind = _text_kind(content)
            yield role, kind, "", item


def _chat_rows(messages):
    """(role, kind, tool, hashed object) per chat-completions message."""
    names: dict[str, str] = {}
    for message in messages or []:
        if not isinstance(message, dict):
            yield "user", "text", "", message
            continue
        role = str(message.get("role") or "user")
        calls = message.get("tool_calls")
        if role == "tool":
            yield (
                role,
                "tool_result",
                names.get(str(message.get("tool_call_id") or ""), ""),
                message,
            )
        elif calls:
            called = []
            for call in calls:
                name = str(((call or {}).get("function") or {}).get("name") or "")
                names[str((call or {}).get("id") or "")] = name
                called.append(name)
            yield role, "tool_call", ",".join(called), message
        else:
            yield role, _text_kind(message.get("content")), "", message


def _items(rows, known: tuple) -> tuple[tuple, tuple]:
    """The items and their chain. ``known`` holds the previous request's
    items: an item with the same hash at the same place reuses its text, so
    only what is new is rendered."""
    items, chain = [], []
    running = hashlib.blake2b(digest_size=8)
    for at, (role, kind, tool, obj, *salt) in enumerate(rows):
        digest, chars = _digest(obj, *salt)
        old = known[at] if at < len(known) else None
        text = old.text if old is not None and old.digest == digest else _render(obj)
        items.append(Item(digest, chars, role, kind, tool, text))
        running.update(digest.encode())
        chain.append(running.hexdigest())
    return tuple(items), tuple(chain)


def _sections(system) -> tuple:
    """Named parts of the system text. A list of blocks (Claude with caching
    on) is the static block, then the dynamic one. One string is split at its
    Markdown headings, so a change can be placed; with no heading it is one
    section."""
    if isinstance(system, list):
        names = ("static", "dynamic")
        parts = []
        for at, block in enumerate(system):
            text = block.get("text", "") if isinstance(block, dict) else str(block)
            parts.append((names[at] if at < len(names) else f"block {at}", text))
    else:
        text = system if isinstance(system, str) else ""
        parts, name, start, offset = [], "start", 0, 0
        for line in text.splitlines(keepends=True):
            if line.startswith("#") and line.lstrip("#").startswith(" "):
                if offset > start:
                    parts.append((name, text[start:offset]))
                name, start = line.strip()[:60], offset
            offset += len(line)
        parts.append((name, text[start:]))
    seen: dict[str, int] = {}
    unique = []
    for name, text in parts:
        seen[name] = seen.get(name, 0) + 1
        unique.append((name if seen[name] == 1 else f"{name} ({seen[name]})", text))
    parts = unique
    return tuple(Section(name, _digest(text)[0], text) for name, text in parts)


_tool_texts: OrderedDict = OrderedDict()


def _tools(tools) -> tuple[dict, str, int]:
    """name -> digest in wire order, one digest of the whole array, and its
    characters. The text of each schema is kept once per digest, shared by
    every key."""
    out: dict[str, str] = {}
    total = 0
    whole = hashlib.blake2b(digest_size=8)
    for tool in tools or []:
        fn = tool.get("function") if isinstance(tool, dict) else None
        name = str((fn or tool or {}).get("name") or "?") if isinstance(tool, dict) else "?"
        digest, chars = _digest(tool)
        total += chars
        out[name] = digest
        whole.update(f"{name}={digest};".encode())
        if digest not in _tool_texts:
            _tool_texts[digest] = _render(tool)
            while len(_tool_texts) > _TOOL_TEXTS_MAX:
                _tool_texts.popitem(last=False)
    return out, whole.hexdigest(), total


def _settings(values: dict) -> dict:
    return {
        str(k): json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)
        for k, v in values.items()
        if v is not None
    }


def fingerprint(*, settings: dict, system, tools, rows, known: tuple = ()) -> Fingerprint:
    sections = _sections(system)
    tool_map, tools_digest, tools_chars = _tools(tools)
    items, chain = _items(rows, known)
    return Fingerprint(
        settings=_settings(settings),
        sections=sections,
        system_digest=_digest([s.digest for s in sections])[0],
        system_chars=sum(len(s.text) for s in sections),
        tools=tool_map,
        tools_digest=tools_digest,
        tools_chars=tools_chars,
        items=items,
        chain=chain,
    )


_WIRE_PARTS = ("system", "messages", "tools", "input", "stream")


def claude_fingerprint(body: dict, known: tuple = (), **extra) -> Fingerprint:
    """An Anthropic Messages body as posted to Bedrock. ``extra`` holds the
    cache-key settings that travel outside the body (the model id)."""
    return fingerprint(
        settings={**{k: v for k, v in body.items() if k not in _WIRE_PARTS}, **extra},
        system=body.get("system"),
        # A deferred tool is not part of the cached prefix: the provider
        # takes it out of the prompt and shows it where a reference names it.
        tools=[
            t
            for t in body.get("tools") or []
            if not (isinstance(t, dict) and t.get("defer_loading"))
        ],
        rows=_claude_rows(body.get("messages")),
        known=known,
    )


def responses_fingerprint(request: dict, known: tuple = (), **extra) -> Fingerprint:
    """An OpenAI Responses request as posted to bedrock-mantle. The system
    prompt is its first input item there."""
    from server.openai_bedrock.runtime import split_system

    system, items = split_system(request.get("input"))
    return fingerprint(
        settings={**{k: v for k, v in request.items() if k not in _WIRE_PARTS}, **extra},
        system=system,
        tools=request.get("tools"),
        rows=_responses_rows(items),
        known=known,
    )


def chat_fingerprint(payload: dict, known: tuple = (), **extra) -> Fingerprint:
    """A chat-completions body as posted to the on-device server. The system
    prompt is its first message there."""
    messages = list(payload.get("messages") or [])
    system = ""
    if messages and isinstance(messages[0], dict) and messages[0].get("role") == "system":
        system = messages.pop(0).get("content") or ""
    return fingerprint(
        settings={**{k: v for k, v in payload.items() if k not in _WIRE_PARTS}, **extra},
        system=system,
        tools=payload.get("tools"),
        rows=_chat_rows(messages),
        known=known,
    )


# ── Comparison ───────────────────────────────────────────────────────────────


def _item_name(item: Item) -> str:
    tool = f" of {item.tool}" if item.tool else ""
    return f"{item.role} {item.kind}{tool}"


def compare(before: Fingerprint, after: Fingerprint) -> Change:
    """The first difference in cache order, or kind "none" when everything
    ``before`` sent is a byte-identical prefix of ``after``."""
    if before.settings != after.settings:
        names = sorted(
            k
            for k in {*before.settings, *after.settings}
            if before.settings.get(k) != after.settings.get(k)
        )
        told = "; ".join(
            f"{k}: {before.settings.get(k, 'not sent')} -> {after.settings.get(k, 'not sent')}"
            for k in names
        )
        return Change("settings", f"settings changed ({told})")
    if before.system_digest != after.system_digest:
        old = {s.name: s for s in before.sections}
        new = {s.name: s for s in after.sections}
        changed = [
            n for n in dict.fromkeys([*old, *new]) if (n in old) != (n in new) or old[n] != new[n]
        ]
        first = changed[0] if changed else "system"
        delta = after.system_chars - before.system_chars
        return Change(
            "system",
            f"system text changed (section {', '.join(repr(n) for n in changed[:4])}"
            f"{' and more' if len(changed) > 4 else ''}, {delta:+d} chars)",
            before=old[first].text if first in old else "",
            after=new[first].text if first in new else "",
        )
    if before.tools_digest != after.tools_digest:
        added = [n for n in after.tools if n not in before.tools]
        removed = [n for n in before.tools if n not in after.tools]
        changed = [
            n for n in after.tools if n in before.tools and before.tools[n] != after.tools[n]
        ]
        parts = []
        if added:
            parts.append(f"added {', '.join(added[:8])}")
        if removed:
            parts.append(f"removed {', '.join(removed[:8])}")
        if changed:
            parts.append(f"schema changed for {', '.join(changed[:8])}")
        if not parts:
            parts.append("same tools in another order")
        one = changed[0] if changed else None
        return Change(
            "tools",
            f"tools changed ({'; '.join(parts)}; {len(before.tools)} -> {len(after.tools)} tools)",
            before=_tool_texts.get(before.tools[one], "") if one else "",
            after=_tool_texts.get(after.tools[one], "") if one else "",
        )
    shared = min(len(before.items), len(after.items))
    for at in range(shared):
        old, new = before.items[at], after.items[at]
        if old.digest != new.digest:
            behind = sum(i.chars for i in before.items[at:])
            return Change(
                "item",
                f"input item {at} of {len(before.items)} changed ({_item_name(old)}, "
                f"{old.chars} chars -> {_item_name(new)}, {new.chars} chars; "
                f"{behind} chars of the earlier request came after it)",
                before=old.text,
                after=new.text,
                index=at,
            )
    if len(after.items) < len(before.items):
        gone = before.items[shared]
        return Change(
            "removed",
            f"the last {len(before.items) - shared} input items were removed "
            f"(from item {shared}, {_item_name(gone)}, {gone.chars} chars)",
            before=gone.text,
            index=shared,
        )
    return Change()


def _gap_cause(seconds: float) -> str:
    if seconds > GAP_LONG_S:
        return f"prompt unchanged, {seconds / 60:.0f} min since the last call (over 60 minutes)"
    if seconds > GAP_SHORT_S:
        return f"prompt unchanged, {seconds / 60:.0f} min since the last call (over 5 minutes)"
    return "prompt unchanged and gap short: provider side"


# ── State ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Scope:
    """Who a model call belongs to. ``scope_id`` separates runs that share a
    session id (an agent inside a chat turn)."""

    session_id: str
    scope_id: str
    source: str


@dataclass
class _Call:
    print: Fingerprint
    cached: int | None  # None: the provider reported no count
    prompt: int
    at: float
    round_num: int


@dataclass
class _State:
    session_id: str
    last: _Call | None = None
    expected: str = ""  # why the next call may start cold
    calls: int = 0


_lock = threading.Lock()
_states: OrderedDict = OrderedDict()
_current: contextvars.ContextVar = contextvars.ContextVar("cache_watch_key", default=None)


def _key(scope: Scope, model: str, source: str) -> tuple:
    return (scope.scope_id or scope.session_id, model, source)


def _source(scope: Scope, round_num: int) -> str:
    """The cost source of a call. The learning review replays the turn's
    request on the turn's own adapter, with its rounds numbered from
    REVIEW_TURN_BASE (server/memory/review_fork.py), and bills to "memory"."""
    from server.memory.review_fork import REVIEW_TURN_BASE

    return "memory" if round_num >= REVIEW_TURN_BASE else scope.source


def _state(key: tuple, session_id: str) -> _State:
    """The key's state, most recently used last. Call with the lock held."""
    state = _states.pop(key, None) or _State(session_id=session_id)
    _states[key] = state
    while len(_states) > MAX_KEYS:
        _states.popitem(last=False)
    return state


def latch_key(*, model_key, effort_label, plan_mode, mode, ws_path) -> tuple:
    """What must be the same for a turn that continues after an approval or
    a question to reuse the adapter it paused with: then the model id, the
    effort, the output limit and the system text of its earlier rounds go
    out again byte for byte, and the cache those rounds wrote is read."""
    return (model_key, effort_label, bool(plan_mode), mode, ws_path)


def reset_state() -> None:
    """Forget every key (tests)."""
    with _lock:
        _states.clear()
        _tool_texts.clear()


def bind(adapter, *, session_id: str, source: str, scope_id: str = "", new_turn: bool) -> None:
    """Tell the watch whose calls this adapter makes, at the start of a turn.
    A new user turn rebuilds the history from the saved conversation, so its
    first call may start cold (``expect_reset``)."""
    try:
        scope = Scope(session_id=session_id, scope_id=scope_id or session_id, source=source)
        adapter.cache_scope = scope
        key = _key(scope, getattr(adapter, "model_key", ""), source)
        _current.set(key)
        if new_turn:
            with _lock:
                if key in _states:
                    _states[key].expected = "turn start"
    except Exception:  # noqa: BLE001 - the watch never costs a turn
        log.exception("cache watch: bind failed")


def expect_reset(session_id: str, reason: str) -> None:
    """The next call may start on a cold cache for a known reason (a summary
    compaction, an idle clearing of old tool results). Marks the run that
    called (the key bound in this context) when it belongs to the session,
    else every key of the session."""
    try:
        with _lock:
            key = _current.get()
            mine = _states.get(key) if key is not None else None
            if mine is not None and mine.session_id == session_id:
                mine.expected = reason
                return
            for state in _states.values():
                if state.session_id == session_id:
                    state.expected = reason
    except Exception:  # noqa: BLE001 - the watch never costs a turn
        log.exception("cache watch: expect_reset failed")


def sent(adapter, round_num: int, build) -> None:
    """A request is going out. ``build(known)`` returns its Fingerprint
    (one of the *_fingerprint functions over the wire request); ``known`` is
    the previous request's items. No-op for an adapter no turn bound."""
    try:
        scope = getattr(adapter, "cache_scope", None)
        if scope is None:
            return
        source = _source(scope, round_num)
        key = _key(scope, getattr(adapter, "model_key", ""), source)
        with _lock:
            known = ()
            for state in (_states.get(key), _states.get(_key(scope, key[1], scope.source))):
                if state is not None and state.last is not None:
                    if not known or len(state.last.print.items) > len(known):
                        known = state.last.print.items
        adapter._cache_sent = (key, build(known), time.monotonic())
    except Exception:  # noqa: BLE001 - the watch never costs a turn
        log.exception("cache watch: could not fingerprint the request")


def received(adapter, usage, round_num: int):
    """The answer's usage is in. Returns ``usage``, with a ``cache_break`` or
    ``cache_reset`` entry in its detail when the cache fell."""
    try:
        return _received(adapter, usage, round_num)
    except Exception:  # noqa: BLE001 - the watch never costs a turn
        log.exception("cache watch: could not compare the call")
        return usage


def _received(adapter, usage, round_num: int):
    from server.costs.tracker import prompt_token_total

    pending = getattr(adapter, "_cache_sent", None)
    scope = getattr(adapter, "cache_scope", None)
    if pending is None or scope is None:
        return usage
    adapter._cache_sent = None
    key, now_print, sent_at = pending
    counted = "input" not in usage.estimated
    cached = usage.cache_read_tokens if counted else None
    prompt = prompt_token_total(
        usage.input_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
        cached_in_input=getattr(adapter, "cached_in_input", False),
    )
    call = _Call(now_print, cached, prompt, sent_at, round_num)
    with _lock:
        state = _state(key, scope.session_id)
        before = state.last
        base = _states.get(_key(scope, key[1], scope.source))
        if base is not None and base is not state and base.last is not None:
            # The learning review continues the chat turn's own request, so
            # it is compared with the turn's last call when that is newer.
            if before is None or base.last.at > before.at:
                before = base.last
        expected, state.expected = state.expected, ""
        state.last = call
        state.calls += 1
    if before is None or cached is None:
        return usage

    change = compare(before.print, now_print)
    cause = change.summary or _gap_cause(sent_at - before.at)
    lost = max(0, min(before.prompt, prompt) - cached)
    fell = False
    if before.cached is not None:
        drop = before.cached - cached
        fell = drop > BREAK_DROP_FRACTION * before.cached and drop >= BREAK_MIN_TOKENS
    fell = fell or (cached == 0 and prompt >= BREAK_MIN_TOKENS)
    told = (
        f"session={scope.session_id} model={key[1]} source={key[2]} round={round_num} "
        f"cached {before.cached if before.cached is not None else 'unknown'} -> {cached} "
        f"of prompt {before.prompt} -> {prompt} tokens, {lost} not read from the cache "
        # The sizes place a steady loss: one that matches the tools or the
        # system text says which block the provider did not read back.
        f"(sent: system {now_print.system_chars}, tools {now_print.tools_chars}, "
        f"input {sum(i.chars for i in now_print.items)} chars)"
    )
    if expected:
        # Meant to happen, and still a cost: what changed is on record.
        log.info("%s %s reason=%s cause: %s", LOG_RESET, told, expected, cause)
        if not fell:
            return usage
        entry = "cache_reset"
    elif fell:
        log.warning("%s %s cause: %s", LOG_BREAK, told, cause)
        entry = "cache_break"
    else:
        if change.kind != "none" or lost >= BREAK_MIN_TOKENS:
            # Under the break rule, but the prefix moved or the cache trails
            # the prompt: the steady losses are named here.
            log.info("%s %s cause: %s", LOG_DRIFT, told, cause)
        return usage

    path = _write_diff(entry, told, expected, cause, change, before, call)
    note = {
        "lost": lost,
        "before": before.cached,
        "after": cached,
        "kind": change.kind if change.kind != "none" else "time",
        "cause": cause[:300],
    }
    if expected:
        note["reason"] = expected
    if path:
        note["file"] = os.path.basename(path)
    return dataclasses.replace(usage, detail={**(usage.detail or {}), entry: note})


# ── Diff files ───────────────────────────────────────────────────────────────


_file_count = itertools.count()


def diff_folder() -> str:
    from server.infrastructure.paths import data_root

    return os.path.join(data_root(), DIFF_FOLDER)


def _write_diff(entry, told, expected, cause, change: Change, before: _Call, after: _Call) -> str:
    """One text file per break: both fingerprints and a diff of the part that
    changed. Texts are clipped and pictures are sizes, never data."""
    try:
        folder = diff_folder()
        os.makedirs(folder, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
        # The time, then a count, so the names sort in the order written.
        name = f"{stamp}-{next(_file_count):06d}-{entry.replace('_', '-')}.txt"
        lines = [
            f"{entry.replace('_', ' ')}: {told}",
            f"cause: {cause}",
        ]
        if expected:
            lines.append(f"expected reset: {expected}")
        lines += [
            "",
            f"== previous call (round {before.round_num}) ==",
            before.print.describe(),
            "",
            f"== this call (round {after.round_num}) ==",
            after.print.describe(),
        ]
        if change.before or change.after:
            lines += ["", "== what changed (clipped) =="]
            lines += difflib.unified_diff(
                change.before.splitlines(),
                change.after.splitlines(),
                "previous",
                "this",
                lineterm="",
                n=2,
            )
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        kept = sorted(n for n in os.listdir(folder) if n.endswith(".txt"))
        for old in kept[:-KEEP_DIFF_FILES]:
            try:
                os.remove(os.path.join(folder, old))
            except OSError:
                pass
        return path
    except Exception as e:  # noqa: BLE001 - the log line already names the break
        log.warning("cache watch: could not write the diff file: %s", e)
        return ""
