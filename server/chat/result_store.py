"""The size of a tool result, decided once, when it enters the history.

A tool result is resent with every later model call of its turn, so a large
one is paid for again and again. A result over its cap is therefore written
in full to a file, and the model receives a short block instead: the size,
the absolute path of the file, and a preview of the start. The model reads
the part it needs with the file tools. The block is what the history holds,
so every later request sends the same bytes (the prompt cache stays valid).
Nothing shortens a result a second time while its turn runs.

The caps, in characters:

  DEFAULT_CAP   every tool with no other rule
  SHELL_CAP     command runners (SHELL_TOOLS)
  SEARCH_CAP    search tools (SEARCH_TOOLS)
  ROUND_CAP     all results of one round together: over it, the largest
                results are saved first until the round fits

A tool declares its own cap with ``register_executor(result_cap=...)``;
``UNCAPPED`` exempts it (the file read tool, which has its own limit). A
result that is a model prompt (server.skills.produces_model_prompt) and a
result made of parts (a picture) are never saved.

The files live under ``<data root>/tool-results/<session id>/``, one per tool
call, named by the call id. An existing file is never overwritten. Deleting
the session deletes its folder. The only callers are the safety gate
(server/tool_executor.py process_tool_results), the continuation that takes a
card's answer (server/chat/routes.py), the memory review's own tool loop and
a workflow run, which saves the long tool results of its script here
(server/workflows/runtime.py): provider adapters never see this module.
"""

from __future__ import annotations

import logging
import os
import re
import shutil

from server.infrastructure.paths import data_root
from server.tool_dispatch import resolved_name

log = logging.getLogger("whisper-studio")

DEFAULT_CAP = 50_000
SHELL_CAP = 30_000
SEARCH_CAP = 20_000
ROUND_CAP = 200_000
# How much of a saved result the model still sees.
PREVIEW_CHARS = 2_000
# A tool's declared cap that means "never saved by its own size".
UNCAPPED = 0

SHELL_TOOLS = frozenset(
    {
        "ws_run_command",
        "terminal_run",
        "terminal_send",
        "run_python",
        "run_tool_script",
        "aws_cli",
        "task_output",
    }
)
SEARCH_TOOLS = frozenset(
    {
        "ws_grep",
        "ws_glob",
        "tool_search",
        "session_search",
        "web_search",
        "workspace_semantic_search",
        "workspace_graph_query",
    }
)

# What a saved result opens with: also how a result that was already saved is
# recognized, so it is never saved a second time.
SAVED_PREFIX = "[Output too large: "
_FOLDER = "tool-results"
_NO_SESSION = "_no_session"
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")
# A command runner ends a failed run with its exit status and its one-line
# notes on that run. They stay after the preview: the status is the result.
_STATUS_MARK = "\n(exit code "


def _executor_name(tool_name: str) -> str:
    """The executor behind ``tool_name`` (a skill may wrap one)."""
    try:
        from server.skills import SKILLS

        skill = SKILLS.get(tool_name)
    except Exception:  # noqa: BLE001 - an unreadable skill table changes no cap
        skill = None
    return (skill or {}).get("executor") or tool_name


def cap_for(tool_name: str) -> int:
    """The cap of ``tool_name`` in characters; UNCAPPED when it has none."""
    from server.executors import EXECUTOR_META

    name = _executor_name(tool_name)
    declared = (EXECUTOR_META.get(name) or {}).get("result_cap")
    if declared is not None:
        return declared
    if name in SHELL_TOOLS or tool_name in SHELL_TOOLS:
        return SHELL_CAP
    if name in SEARCH_TOOLS or tool_name in SEARCH_TOOLS:
        return SEARCH_CAP
    return DEFAULT_CAP


def _never_saved(tool_name: str) -> bool:
    from server.skills import produces_model_prompt

    return cap_for(tool_name) == UNCAPPED or produces_model_prompt(tool_name)


def _safe(name: str | None, fallback: str) -> str:
    """One plain file name from an id that arrives in a request."""
    cleaned = _SAFE_NAME_RE.sub("_", (name or "").strip()).lstrip("._")
    return cleaned[:120] or fallback


def session_folder(session_id: str | None) -> str:
    """Where the saved results of ``session_id`` live."""
    return os.path.join(data_root(), _FOLDER, _safe(session_id, _NO_SESSION))


def _save(session_id: str | None, tool_use_id: str, text: str) -> str:
    """Write ``text`` to a new file of the session and return its absolute
    path. A file that already holds this text is used as it is; a file with
    another text is left alone and a numbered name is taken. Raises OSError."""
    folder = session_folder(session_id)
    os.makedirs(folder, exist_ok=True)
    stem = _safe(tool_use_id, "result")
    for n in range(1, 1000):
        path = os.path.join(folder, f"{stem}.txt" if n == 1 else f"{stem}-{n}.txt")
        try:
            with open(path, "x", encoding="utf-8") as f:
                f.write(text)
            return path
        except FileExistsError:
            try:
                with open(path, encoding="utf-8") as f:
                    if f.read() == text:
                        return path
            except (OSError, UnicodeError):
                continue
    raise OSError(f"no free file name for {stem} in {folder}")


def save_text(session_id: str | None, name: str, text: str) -> str:
    """Save ``text`` to a file of the session and return its absolute path,
    for a caller that keeps its own record of the result (the journal of a
    workflow run). ``name`` names the file. Raises OSError."""
    return _save(session_id, name, text)


def _preview(text: str) -> str:
    """The start of ``text``: PREVIEW_CHARS characters, cut at the last line
    end when that line end is in the second half."""
    head = text[:PREVIEW_CHARS]
    cut = head.rfind("\n")
    return head[:cut] if cut >= PREVIEW_CHARS // 2 else head


def _status_tail(tool_name: str, text: str) -> str:
    """The exit status a command runner wrote at the end of ``text`` (with the
    notes after it), or nothing."""
    if tool_name not in SHELL_TOOLS and _executor_name(tool_name) not in SHELL_TOOLS:
        return ""
    mark = text.rfind(_STATUS_MARK)
    if mark == -1 or len(text) - mark > PREVIEW_CHARS:
        return ""
    return text[mark:]


def save_result(
    session_id: str | None, tool_use_id: str, tool_name: str, text: str, reason: str
) -> str:
    """Save ``text`` and return the block the model receives in its place.
    ``reason`` says which limit it passed. Never raises: when the file cannot
    be written the block says so, and the result is still cut to the preview."""
    try:
        where = f"The full output is saved to {_save(session_id, tool_use_id, text)}."
        how = (
            " Read the part you need from that file with ws_read_file (offset and "
            "limit), or search it with ws_grep."
        )
    except OSError as e:
        log.warning("tool result of %s (%s) not saved: %s", tool_use_id, tool_name, e)
        where, how = "The full output could not be saved.", " Run the call again with less output."
    preview = _preview(text)
    return (
        f"{SAVED_PREFIX}{len(text):,} characters, {reason}. {where}{how}]\n\n"
        f"Preview (first {len(preview):,} characters):\n{preview}"
        f"{_status_tail(tool_name, text)}"
    )


def cap_result(session_id: str | None, tool_use_id: str, tool_name: str, text: str) -> str:
    """``text`` as it enters the history: itself when it is within the cap of
    ``tool_name``, else the block of its saved copy."""
    if not isinstance(text, str) or text.startswith(SAVED_PREFIX) or _never_saved(tool_name):
        return text
    cap = cap_for(tool_name)
    if len(text) <= cap:
        return text
    return save_result(
        session_id, tool_use_id, tool_name, text, f"over the limit of {cap:,} for this tool"
    )


def _size(content) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(p.get("text") or "")
            for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return 0


def cap_round(session_id: str | None, tool_results: list[dict], names: dict[str, str]) -> set[str]:
    """Keep the results of one round within ROUND_CAP together: the largest
    are saved first until the round fits. ``names`` maps a tool_use_id to its
    tool. Changes the blocks in place and returns the ids it saved."""
    saved: set[str] = set()
    total = sum(_size(r.get("content")) for r in tool_results)
    while total > ROUND_CAP:
        candidates = [
            r
            for r in tool_results
            if isinstance(r.get("content"), str)
            and len(r["content"]) > 2 * PREVIEW_CHARS
            and not r["content"].startswith(SAVED_PREFIX)
            and not _never_saved(names.get(r.get("tool_use_id"), ""))
        ]
        if not candidates:
            break
        largest = max(candidates, key=lambda r: len(r["content"]))
        tool_use_id = str(largest.get("tool_use_id") or "")
        before = len(largest["content"])
        largest["content"] = save_result(
            session_id,
            tool_use_id,
            names.get(tool_use_id, ""),
            largest["content"],
            f"and the results of this round together passed {ROUND_CAP:,}",
        )
        total -= before - len(largest["content"])
        saved.add(tool_use_id)
    return saved


def cap_answers(session_id: str | None, messages: list) -> None:
    """Cap the results in the last message of ``messages``, the answers a
    continuation just put there (an approved action's output comes back from
    its card and never passed the gate's cap). Changes the blocks in place."""
    if not messages or not isinstance(messages[-1].get("content"), list):
        return
    names: dict[str, str] = {}
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if message.get("role") == "assistant" and isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    # The cap is the real tool's, also for a dispatched call.
                    names[str(block.get("id") or "")] = resolved_name(block)
    results = [
        b for b in messages[-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"
    ]
    for block in results:
        tool_use_id = str(block.get("tool_use_id") or "")
        if isinstance(block.get("content"), str):
            block["content"] = cap_result(
                session_id, tool_use_id, names.get(tool_use_id, ""), block["content"]
            )
    cap_round(session_id, results, names)


def forget(session_id: str | None) -> None:
    """Delete the saved results of a session (the session was deleted)."""
    if not (session_id or "").strip():
        return
    shutil.rmtree(session_folder(session_id), ignore_errors=True)
