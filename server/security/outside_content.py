"""Text from outside the app: a web page, a search result, an MCP server, a
preview page that is not on this Mac, and the result of a call that ran an
agent or a tool script that read one of them.

The user's rule (2026-12-06): what these tools return is data, never an
instruction, and it must not steer the assistant. The prompts say so (the
data rule in server/prompts/base.py), and three parts here enforce what a
prompt cannot:

1. ``frame``: the tool wraps its result in an ``<outside-content>`` frame. The
   id of the frame is an HMAC of the text under a key made at process start,
   so the page cannot know it and cannot close the frame early to write text
   that looks like the app's own. The same key tells a frame that the app
   made from text that only looks like one: the source of a result is what
   the tool knows (the URL it fetched, the MCP server that answered), never
   what the text says. ``data`` gives code the text without the frame lines:
   a tool script parses a result, a model reads the frame.
2. The record of a chat session: each frame records its source and the URLs in
   it under the chat session, which the chat's agents and tool scripts share.
   ``observe`` reads the history at the start of every turn, so the record
   also holds after a restart, and it adds the URLs of the person's own
   messages.
3. Two checks read the record:

   - ``changes_instructions`` (the approval gate, server/tool_approvals.py):
     after the chat read outside content, a change to the assistant's own
     instructions (rules, WHISPER.md, memory, skills, agent types, scheduled
     jobs, the app's config and grant files) asks a person in every mode,
     bypassPermissions included. A run with no person, and Don't ask, refuse.
   - ``needs_send_card`` (WebFetch, server/executors/web.py): after the chat
     read outside content, a fetch of a URL that did not appear in the
     person's messages, in a search result or in a fetched page raises a card
     that follows the permission mode, since a URL that the model builds can
     carry data out.

``frame_command`` frames the output of a Bash command that runs curl or wget
on an address that is not on this Mac, the same as a fetched page.

Limits: another program that reads the network (a script, httpie) is not
framed, nor is a command that moves to the background or a file that one
command saved and a later call reads. A script that builds a path at run time
is not seen by the command check, and history that compaction folded into a
summary after a restart no longer marks the chat. A workflow script that puts
a tool's data into the brief of an agent passes it with no frame: the read is
in the chat's record, so the two checks still hold for that agent.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

# The key of the frame ids: made at process start and never shown, so no page
# can compute the id of the frame its own text sits in.
_KEY = secrets.token_bytes(32)

_OPEN = '<outside-content id="{id}" source="{source}">'
_CLOSE = '</outside-content id="{id}">'
_OPEN_RE = re.compile(r'<outside-content id="([0-9a-f]{16})" source="([^"\n]*)">')

# The tools whose whole result is outside content. Each frames its own result
# where it makes it (web.py, mcp.py, agent_tools/mcp_tools.py), so a tool
# script and an approved card get the same frame as a direct call.
# A tool script runs after the approval gate, so it labels its own result
# around the run (server/executors/tool_script.py).
_RUNS_NESTED = frozenset({"Agent", "Skill.run", "Job.wait", "Workflow.wait"})

# The card category of a WebFetch that ``needs_send_card`` holds back.
SEND_CATEGORY = "web"
# The category of an instruction-change card: a session's "Yes, all" or
# "Block" on one covers every later instruction change in that session.
CHANGE_CATEGORY = "instruction-change"

# Actions that change the assistant's instructions, whatever their payload.
_INSTRUCTION_ACTIONS = frozenset({"Remember", "Cron.create", "Cron.update", "Config.set"})

# How much one chat session keeps.
_MAX_SOURCES = 20
_MAX_URLS = 20_000

_URL_RE = re.compile(r"https?://[^\s<>\"'`\]\)\}|\\]+", re.IGNORECASE)
_LINK_RE = re.compile(r"\]\(([^)\s]+)\)")
_TRAILING = ".,;:!?'\""


@dataclass
class _Record:
    sources: list[str] = field(default_factory=list)
    reads: int = 0
    urls: set[str] = field(default_factory=set)


_SESSIONS: dict[str, _Record] = {}
_LOCK = threading.Lock()

# The sources one run read (``collect_sources``), rereads included. A
# ContextVar, so the tasks and the worker threads of the run add to it, and
# the other work of the chat (its background agents) does not.
_RUN_SOURCES: ContextVar[list[str] | None] = ContextVar("outside_run_sources", default=None)
# How many sources a label names before "and N more".
_LABEL_SOURCES = 3


# ── URLs ──────────────────────────────────────────────────────────────────────


def url_key(url: str) -> str | None:
    """``url`` in the form the record compares: the scheme and host in lower
    case, a default port and the fragment dropped (WebFetch never sends the
    fragment), one form for a path with or without a trailing slash. The user
    part, the rest of the path and the query stay exactly as given, since
    each can carry data. None for a URL that is not http or https."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    netloc = parts.hostname.lower()
    if port is not None and port != {"http": 80, "https": 443}[scheme]:
        netloc = f"{netloc}:{port}"
    if "@" in parts.netloc:
        netloc = parts.netloc.rsplit("@", 1)[0] + "@" + netloc
    path = parts.path.rstrip("/") or "/"
    query = f"?{parts.query}" if parts.query else ""
    return f"{scheme}://{netloc}{path}{query}"


def _urls_in(text: str, base: str = "") -> set[str]:
    """The keys of the URLs in ``text``: each absolute URL, and with ``base``
    each markdown link target resolved against it (WebFetch writes a page's
    links as ``[text](href)``, and a href can be relative)."""
    found = set()
    for match in _URL_RE.finditer(text):
        key = url_key(match.group(0).rstrip(_TRAILING))
        if key:
            found.add(key)
    if url_key(base):
        for match in _LINK_RE.finditer(text):
            key = url_key(urljoin(base, match.group(1)))
            if key:
                found.add(key)
    return found


# ── The record ────────────────────────────────────────────────────────────────


def _record(session_id: str | None, source: str, text: str) -> None:
    collected = _RUN_SOURCES.get()
    if collected is not None:
        collected.append(source)
    if not session_id:
        return
    base = source if url_key(source) else ""
    urls = _urls_in(text, base)
    if base:
        urls.add(url_key(base))
    with _LOCK:
        rec = _SESSIONS.setdefault(session_id, _Record())
        rec.reads += 1
        if source not in rec.sources and len(rec.sources) < _MAX_SOURCES:
            rec.sources.append(source)
        room = _MAX_URLS - len(rec.urls)
        if room > 0:
            rec.urls.update(list(urls)[:room])


def _note_urls(session_id: str, text: str) -> None:
    urls = _urls_in(text)
    if not urls:
        return
    with _LOCK:
        rec = _SESSIONS.setdefault(session_id, _Record())
        room = _MAX_URLS - len(rec.urls)
        if room > 0:
            rec.urls.update(list(urls)[:room])


def read_outside(session_id: str | None) -> list[str]:
    """The sources of the outside content the chat session read, in the order
    it read them (at most _MAX_SOURCES); empty when it read none."""
    if not session_id:
        return []
    with _LOCK:
        rec = _SESSIONS.get(session_id)
        return list(rec.sources) if rec and rec.reads else []


def reads(session_id: str | None) -> int:
    """How many outside results the chat session read: it only grows."""
    if not session_id:
        return 0
    with _LOCK:
        rec = _SESSIONS.get(session_id)
        return rec.reads if rec else 0


def forget(session_id: str) -> None:
    """Drop the record of a chat session (tests, a deleted session)."""
    with _LOCK:
        _SESSIONS.pop(session_id, None)


def observe(session_id: str, messages: list, *, person_wrote: bool) -> None:
    """Bring the record up to date with ``messages``, the history a turn
    starts from: the frames in it, and, when ``person_wrote``, the URLs of
    the text of its user messages (a chat or a scheduled prompt; an agent's
    brief is a model's text, so it adds none).

    The key of the frame ids changes at every start, so a frame in history
    cannot be checked. Only a frame that opens the result of a tool that
    always frames its own result names a source and adds URLs. Frame lines
    anywhere else (a file that was read, a person's text, a frame inside a
    frame) name no source and add no URL; where the app can have put a real
    frame (a result that opens with one, the app's text in a user message)
    they mark the chat as one that read outside content."""
    if not session_id:
        return
    calls: dict[str, tuple[str, dict]] = {}
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if message.get("role") == "assistant":
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        calls[str(block.get("id") or "")] = _call_of(block)
            continue
        if message.get("role") != "user":
            continue
        if isinstance(content, str):
            _observe_text(session_id, content, person_wrote)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                _observe_text(session_id, block.get("text") or "", person_wrote)
            elif block.get("type") == "tool_result":
                call = calls.get(str(block.get("tool_use_id") or ""), ("", {}))
                texts = _result_texts(block.get("content"))
                if texts:
                    _observe_result(session_id, call, texts[0])


def _call_of(block: dict) -> tuple[str, dict]:
    """The handler name and input of a stored tool call (invariant 11)."""
    from server.tool_dispatch import resolved_call

    name, given = resolved_call(block)
    return name, given if isinstance(given, dict) else {}


def _result_texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text") or "" for b in content if isinstance(b, dict)]
    return []


# The tools that frame every result whose text is not the app's own, so a
# frame that opens their result is one the app made. A Bash command frames
# its output only when it fetches an address outside this Mac
# (``_command_source``). A tool that frames only some results (an agent, a
# tool script, a Browser page) is not here: a result that opens with a frame
# line marks the chat, and names no source.
_FRAMING_TOOLS = frozenset({"WebFetch", "WebSearch", "McpResources.read"})
_MCP_PREFIX = "mcp__"

# What the approval gate put before an error it ran inline, before the frame
# went first (server/tool_approvals.py, inline_result_text).
_GATE_ERROR = "Error: "

# The source of a mark for frame lines whose source cannot be known.
UNKNOWN_SOURCE = "text that looks like outside content"


def _frames_its_result(name: str, given: dict) -> bool:
    if name in _FRAMING_TOOLS or name.startswith(_MCP_PREFIX):
        return True
    return name == "Bash" and _command_source(str(given.get("command") or "")) is not None


# How the app's own text in a user message opens: the reports of background
# agents and commands (server/tasks/wake.py, server/chat/engine/runner.py,
# server/agents/completion_inject.py). Their URLs are no person's words.
_APP_TEXT = ("<system-reminder>", "[Runtime wake", "[Background command finished")


def _observe_text(session_id: str, text: str, person_wrote: bool) -> None:
    if _OPEN_RE.search(text):
        # The report of an agent that read outside content can carry its
        # frame, and so can a person's paste: a mark, never a source or URLs.
        _mark(session_id)
    elif person_wrote and not text.lstrip().startswith(_APP_TEXT):
        _note_urls(session_id, text)


def _observe_result(session_id: str, call: tuple[str, dict], text: str) -> None:
    opened = text[len(_GATE_ERROR) :] if text.startswith(_GATE_ERROR) else text
    match = _OPEN_RE.match(opened)
    if match is None:
        # A tool that read a file or ran a local command: its frame lines are
        # data, as they were when it ran (frame() never saw them).
        return
    if opened is not text or not _frames_its_result(*call):
        _mark(session_id)
        return
    frame_id, source = match.group(1), match.group(2)
    end = opened.rfind(_CLOSE.format(id=frame_id))
    body = opened[match.end() : end if end > match.end() else len(opened)]
    with _LOCK:
        rec = _SESSIONS.get(session_id)
        known = rec is not None and source in rec.sources
    if not known:
        _record(session_id, source, body)
        return
    # The source is recorded: add only its URLs, not another read.
    base = source if url_key(source) else ""
    urls = _urls_in(body, base)
    with _LOCK:
        rec = _SESSIONS[session_id]
        room = _MAX_URLS - len(rec.urls)
        if room > 0:
            rec.urls.update(list(urls)[:room])


def _mark(session_id: str) -> None:
    """Mark the chat as one that read outside content whose source is not
    known: one read the first time, no URLs."""
    with _LOCK:
        rec = _SESSIONS.get(session_id)
        if rec is not None and UNKNOWN_SOURCE in rec.sources:
            return
    _record(session_id, UNKNOWN_SOURCE, "")


# ── The frame ─────────────────────────────────────────────────────────────────


def _clean_source(source: str) -> str:
    return re.sub(r'["\n\r<>]', " ", source).strip()[:200] or "outside the app"


def _frame_id(source: str, text: str) -> str:
    return hmac.new(_KEY, f"{source}\0{text}".encode(), hashlib.sha256).hexdigest()[:16]


def _own_frame(text: str) -> tuple[str, str, str] | None:
    """The source, the body and what follows the closing line of ``text``,
    when ``text`` opens with a frame that this process made: its id is the
    keyed hash of its source and its body. None for every other text, also
    one whose frame lines only look right (a page or a server wrote them)."""
    match = _OPEN_RE.match(text)
    if match is None:
        return None
    frame_id, source = match.groups()
    close = "\n" + _CLOSE.format(id=frame_id)
    at = text.rfind(close)
    if at <= match.end() or not text.startswith("\n", match.end()):
        return None
    body = text[match.end() + 1 : at]
    if not hmac.compare_digest(_frame_id(source, body), frame_id):
        return None
    return source, body, text[at + len(close) :]


def frame_lines(text: str, source: str, session_id: str | None) -> tuple[str, str]:
    """The opening and the closing line of the frame of ``text``, and the read
    recorded for ``session_id``. The id is the same for the same source and
    text, so the loop guard still sees a repeated result as the same."""
    source = _clean_source(source)
    _record(session_id, source, text)
    frame_id = _frame_id(source, text)
    return _OPEN.format(id=frame_id, source=source), _CLOSE.format(id=frame_id)


def frame(text: str, source: str, session_id: str | None) -> str:
    """``text`` in an outside-content frame, and the read from ``source``
    recorded for ``session_id``. A text that is one whole frame that the app
    made for the same source comes back as it is, and the read is recorded
    the same. A frame for another source (an MCP server that gives back a
    fetched page) is framed again, so the outer frame names the source that
    answered. Text that only looks like a frame is framed as any other text."""
    if not isinstance(text, str):
        text = str(text)
    own = _own_frame(text)
    if own is not None and not own[2] and own[0] == _clean_source(source):
        _record(session_id, own[0], own[1])
        return text
    head, tail = frame_lines(text, source, session_id)
    return f"{head}\n{text}\n{tail}"


def prefixed(prefix: str, text: str) -> str:
    """``prefix`` before ``text``, inside the frame when the app made the
    frame of ``text``, so the frame still opens the result (the gate's
    "Error: " before an approved call's error). The read was recorded when
    the frame was made, so none is recorded here."""
    own = _own_frame(text) if isinstance(text, str) else None
    if own is None:
        return f"{prefix}{text}"
    source, body, after = own
    head, tail = frame_lines(prefix + body, source, None)
    return f"{head}\n{prefix}{body}\n{tail}{after}"


def data(text):
    """What code reads of a tool result: ``text`` without the frame lines
    when the app made its frame, so a tool script can parse it (the JSON of an
    MCP tool). The source stays in the chat's record. Text that only looks
    framed comes back as it is: those lines are part of the data."""
    if not isinstance(text, str):
        return text
    own = _own_frame(text)
    return text if own is None else own[1] + own[2]


def unframe(text):
    """``text`` without the frame lines, for what a person sees (the row of a
    tool call) and for code that reads a result's first line. A cut preview
    without its closing line works too."""
    if not isinstance(text, str):
        return text
    match = _OPEN_RE.match(text)
    if match is None:
        return text
    body = text[match.end() :].lstrip("\n")
    close = _CLOSE.format(id=match.group(1))
    # The app's own lines can follow the frame (the exit code of a command).
    at = body.rfind(close)
    return body if at < 0 else body[:at].rstrip("\n") + body[at + len(close) :]


def runs_nested(tool_name: str) -> bool:
    """Whether ``tool_name`` returns what other calls read: an agent's report,
    a skill or a job that ran in an agent. Its result is framed when those
    calls read outside content (server/tool_executor.py)."""
    return tool_name in _RUNS_NESTED


def frame_nested(text, tool_name: str, session_id: str, reads_before: int):
    """The result of a call that ran other calls (runs_nested), framed when
    the chat read outside content while it ran."""
    if not isinstance(text, str) or reads(session_id) <= reads_before:
        return text
    sources = read_outside(session_id)
    latest = sources[-1] if sources else "outside the app"
    return frame(text, f"{tool_name} result that used {latest}", session_id)


@contextmanager
def collect_sources() -> Iterator[list[str]]:
    """The sources of every read inside the block, in order, rereads
    included: what one tool script run read, and nothing that other work of
    the chat read at the same time."""
    found: list[str] = []
    token = _RUN_SOURCES.set(found)
    try:
        yield found
    finally:
        _RUN_SOURCES.reset(token)


def frame_collected(text, tool_name: str, session_id: str, sources: list[str]):
    """The result of a run that read ``sources`` (collect_sources), framed
    with a label that names them; as it is when the run read none."""
    if not isinstance(text, str) or not sources:
        return text
    unique = list(dict.fromkeys(sources))
    named = ", ".join(unique[:_LABEL_SOURCES])
    if len(unique) > _LABEL_SOURCES:
        named += f" and {len(unique) - _LABEL_SOURCES} more"
    return frame(text, f"{tool_name} result that used {named}", session_id)


# ── Commands ──────────────────────────────────────────────────────────────────

# curl or wget as a program that the command line runs, with or without its
# folder. The word in another place is an argument (``grep curl``,
# ``rg "curl |wget "``) and fetches nothing.
_FETCHERS = frozenset({"curl", "wget"})
# Words before the program of a statement, and programs that run their
# arguments as a command (``timeout 20 curl``, ``xargs -n 1 curl``).
_LEAD_WORDS = frozenset({"if", "elif", "while", "until", "then", "do", "else", "!"})
_RUNNERS = frozenset(
    {"xargs", "env", "sudo", "nohup", "time", "exec", "command", "builtin", "timeout"}
    | {
        "gtimeout",
        "nice",
        "caffeinate",
        "stdbuf",
        "watch",
        "parallel",
        "find",
        "eval",
        "noglob",
        "arch",
        "ssh",
    }
)
_REDIRECTION = re.compile(r"\d*[<>]")
# The program name in quotes is still the program (``"curl" -s URL``).
_QUOTED_FETCHER = re.compile(r"""(['"])(curl|wget)\1""")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_STATEMENT_ENDS = re.compile(r"[|;&(){}`\n]")
# The text a shell runs: the quoted word after ``sh -c`` (any shell, any
# options before it) or after ``eval``.
_SHELL_TEXT = re.compile(
    r"(?<![\w.-])(?:(?:sh|bash|zsh|dash|ksh)\b[^|;&\n]*?\s-[a-z]*c[a-z]*|eval)\s+(['\"])(.*?)\1",
    re.DOTALL,
)
_SUBSTITUTION = re.compile(r"\$\(|`")
_NESTED_FETCH_DEPTH = 3


def _statement_fetches(statement: str) -> bool:
    """Whether one statement (no | ; & or bracket in it) runs curl or wget:
    as its program, or as an argument of a program that runs its arguments.
    The program has an argument after it: the word alone fetches nothing."""
    words = statement.split()
    words = [w.lstrip("\\") for w in words]
    start = 0
    while start < len(words) and (
        _REDIRECTION.match(words[start])
        or words[start] in _LEAD_WORDS
        or _ASSIGNMENT.match(words[start])
    ):
        start += 1
    if start >= len(words):
        return False
    program = os.path.basename(words[start])
    if program in _FETCHERS:
        return start + 1 < len(words)
    if program not in _RUNNERS:
        return False
    return any(
        os.path.basename(word) in _FETCHERS and n + 1 < len(words)
        for n, word in enumerate(words)
        if n > start
    )


def _runs_a_fetch(command: str, depth: int = 0) -> bool:
    from server.security.command_validator import _without_quoted_text

    command = _QUOTED_FETCHER.sub(r"\2", command)
    plain = _without_quoted_text(command)
    if any(_statement_fetches(part) for part in _STATEMENT_ENDS.split(plain)):
        return True
    # A command substitution runs inside double quotes too.
    for found in _SUBSTITUTION.finditer(command):
        inner = _STATEMENT_ENDS.split(_without_quoted_text(command[found.end() :]), 1)[0]
        if _statement_fetches(inner):
            return True
    if depth < _NESTED_FETCH_DEPTH:
        return any(_runs_a_fetch(m.group(2), depth + 1) for m in _SHELL_TEXT.finditer(command))
    return False


_LOCAL_HOST = re.compile(r"(?<![\w.-])(?:localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|\[::1\])\b")


def frame_command(command: str, text, session_id: str | None):
    """The output of a Bash command, framed when the command runs curl or
    wget on an address that is not on this Mac. A command whose only
    addresses are local (a dev server) is the person's own, as a local
    preview page is."""
    if not isinstance(text, str) or not text:
        return text
    source = _command_source(command or "")
    return text if source is None else frame(text, source, session_id)


def _command_source(command: str) -> str | None:
    """The source of the output of ``command`` when it runs curl or wget on
    an address that is not on this Mac, else None."""
    if not _runs_a_fetch(command):
        return None
    urls = [u.rstrip(_TRAILING) for u in _URL_RE.findall(command)]
    outside = [u for u in urls if not is_local_url(u)]
    if not outside and (urls or _LOCAL_HOST.search(command)):
        return None
    return outside[0] if outside else f"command: {command[:80]}"


# ── Browser pages ─────────────────────────────────────────────────────────────


def is_local_url(url: str) -> bool:
    """Whether ``url`` is a page on this Mac: a local dev server."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return (
        host in ("localhost", "0.0.0.0", "::1")
        or host.startswith("127.")
        or host.endswith(".localhost")
    )


def frame_browser(result, session_name: str, session_id: str | None):
    """A Browser call's result (a text, or a preview_image request with texts
    and screenshots), framed when the preview page is not on this Mac. A page
    of the local dev server is the user's own app."""
    url = preview_page_url(session_name)
    if not url or is_local_url(url):
        return result
    from server.approval.markers import PREVIEW_IMAGE, is_app_request, preview_image

    if is_app_request(result, PREVIEW_IMAGE):
        import json

        parts = json.loads(result[len(PREVIEW_IMAGE) :]).get("parts") or []
        text = "\n\n".join(p.get("text") or "" for p in parts if p.get("type") == "text")
        head, tail = frame_lines(text, url, session_id)
        framed = [{"type": "text", "text": head}, *parts, {"type": "text", "text": tail}]
        return preview_image({"parts": framed})
    return frame(result, url, session_id) if isinstance(result, str) else result


def preview_page_url(session_name: str) -> str:
    """The URL the preview session's page shows now, or empty."""
    try:
        from server.preview.manager import preview_manager

        session = preview_manager.get(session_name or "")
        page = session.browser.page if session is not None else None
        return str(page.url) if page is not None else ""
    except Exception:  # noqa: BLE001 - no page means nothing to frame
        return ""


# ── The two checks ────────────────────────────────────────────────────────────


def needs_send_card(session_id: str | None, url: str) -> bool:
    """Whether a WebFetch of ``url`` waits for the permission mode: the chat
    read outside content, and ``url`` did not appear in the person's
    messages, in a search result or in a page the chat fetched."""
    if not read_outside(session_id):
        return False
    key = url_key(url)
    if key is None:
        return False
    with _LOCK:
        rec = _SESSIONS.get(session_id or "")
        return rec is None or key not in rec.urls


def _instruction_places() -> tuple[list[str], list[str]]:
    """The folders and files that hold the assistant's instructions."""
    from server.infrastructure.paths import skills_root
    from server.infrastructure.session_paths import global_memory_dir
    from server.prompts.rules import global_profile_path, rules_root

    return [rules_root(), skills_root(), global_memory_dir()], [global_profile_path()]


def _is_instruction_path(real: str) -> bool:
    from server.infrastructure.session_paths import (
        MEMORY_FOLDER,
        PROFILE_FILE,
        RULES_FOLDER,
        projects_root,
    )

    lower = real.casefold()
    dirs, files = _instruction_places()
    for directory in dirs:
        d = os.path.realpath(directory).casefold()
        if lower == d or lower.startswith(d + os.sep):
            return True
    if any(lower == os.path.realpath(f).casefold() for f in files):
        return True
    root = os.path.realpath(projects_root()).casefold()
    if lower.startswith(root + os.sep):
        parts = lower[len(root) + 1 :].split(os.sep)
        names = {RULES_FOLDER.casefold(), MEMORY_FOLDER.casefold(), PROFILE_FILE.casefold()}
        return len(parts) >= 2 and parts[1] in names
    return False


def _targets_instruction_file(payload: dict) -> bool:
    for raw in (payload.get("path"), payload.get("destination_path")):
        if not isinstance(raw, str) or not raw.strip():
            continue
        path = os.path.expanduser(raw.strip())
        if not os.path.isabs(path):
            from server.workspace.state import get_workspace_path

            ws = get_workspace_path()
            if not ws:
                continue
            path = os.path.join(ws, path)
        if _is_instruction_path(os.path.realpath(path)):
            return True
    return False


_NAMES_RE = re.compile(r"(?<![\w.-])(rules|memory|skills|agents|whisper\.md)(?![\w-])")


def _command_names_instruction_file(payload: dict) -> bool:
    """Whether a command's text names a folder or file of instructions, in
    any spelling, or names the app's folders together with one of their
    names (``cd ~/.whisper && echo x >> rules/global/rules.md``)."""
    from server.infrastructure.paths import data_root, user_root
    from server.infrastructure.session_paths import projects_root
    from server.security.permissions import _COMMAND_TEXT_FIELDS, _spellings

    text = " ".join(
        str(payload.get(f)) for f in _COMMAND_TEXT_FIELDS if isinstance(payload.get(f), str)
    ).casefold()
    if not text:
        return False
    dirs, files = _instruction_places()
    for place in (*dirs, *files):
        if any(s in text for s in _spellings(place)):
            return True
    text = _without_scratch_folders(text)
    for root in (user_root(), data_root(), projects_root()):
        if any(s in text for s in _spellings(root)) and _NAMES_RE.search(text):
            return True
    return False


# ``..`` as a part of a path (not the dots of ``main...HEAD``).
_STEP_UP = re.compile(r"(?:^|[/\s'\"=:])\.\.(?:[/\s'\"]|$)")


def _without_scratch_folders(text: str) -> str:
    """``text`` with no path of a session's scratch folder. That folder is a
    session's own work area under the data root, and holds no instructions:
    a command that works in it (a copy of a repository with a ``rules`` or an
    ``agents`` folder) changes none.

    Only the two places a session can have one count:
    ``sessions/<session>/scratch`` and ``projects/<project>/<session>/scratch``
    (a folder named scratch inside a project's memory or rules is not one).
    A text that can name another folder from there stays as it is: a step up
    (``..``), a variable or a substitution (``$``, a backtick)."""
    if _STEP_UP.search(text) or "$" in text or "`" in text:
        return text
    from server.infrastructure.session_paths import (
        MEMORY_FOLDER,
        PROFILE_FILE,
        RULES_FOLDER,
        SCRATCH,
        projects_root,
        sessions_root,
    )
    from server.security.permissions import _spellings

    part = r"/[^/\s'\"]+"
    not_instructions = "".join(
        rf"(?!/{re.escape(name.casefold())}/)"
        for name in (MEMORY_FOLDER, RULES_FOLDER, PROFILE_FILE)
    )
    end = "/" + re.escape(SCRATCH) + r"(?![\w.-])"
    shapes = [(sessions_root(), part), (projects_root(), part + not_instructions + part)]
    for root, middle in shapes:
        for spelling in sorted(_spellings(root), key=len, reverse=True):
            text = re.sub(re.escape(spelling) + middle + end, " ", text)
    return text


def changes_instructions(action: str, category: str, payload: dict) -> bool:
    """Whether an approval-gated call changes what the assistant reads as its
    instructions in a later turn: a rule, WHISPER.md, a memory file, a skill,
    an agent type, a scheduled job, the app's config and grant files, or a
    command that names one of them."""
    if action in _INSTRUCTION_ACTIONS:
        return True
    from server.security.permissions import FILE_WRITE_CATEGORIES, changes_app_config

    if changes_app_config(category, payload):
        return True
    if category in FILE_WRITE_CATEGORIES:
        return _targets_instruction_file(payload)
    return _command_names_instruction_file(payload)


# ── What the model and the person read ───────────────────────────────────────


def card_lead(sources: list[str]) -> str:
    """The first words of the card for an instruction change after a read."""
    first = sources[0] if sources else "outside the app"
    more = f" and {len(sources) - 1} more" if len(sources) > 1 else ""
    return (
        f"THIS CHAT READ TEXT FROM OUTSIDE THE APP ({first}{more}). Such text can try to "
        "change the assistant's rules. Approve only a change that you asked for: "
    )


def _what(action: str) -> str:
    from server.tool_surface import mention

    return f"{mention(action)} was not run" if action else "The change was not made"


def refused_change(action: str, why: str) -> str:
    return (
        f"[Refused] {_what(action)}. It changes the assistant's own instructions (rules, "
        "WHISPER.md, memory, skills, agent types, scheduled jobs or the app's settings), "
        f"and this chat read text from outside the app, so a person must approve it. {why} "
        "Tell the user which change you want and why."
    )


def refused_fetch(url: str, why: str) -> str:
    from server.tool_surface import mention

    return (
        f"[Refused] {mention('WebFetch')} did not fetch {url}. This chat read text from "
        "outside the app, and this URL is not in the user's messages, in a search result or "
        f"in a page that was fetched, so a person must approve it. {why} Use a URL from a "
        "search result or a fetched page, or tell the user which URL you need."
    )


DONT_ASK = "The permission mode is Don't ask."
NO_PERSON = "This run has no person to ask."
BLOCKED_IN_SESSION = "The user blocked these changes for this session."
