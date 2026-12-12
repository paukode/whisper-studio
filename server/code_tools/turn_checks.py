"""The code checks a chat turn can end with: ruff on the Python files and
ESLint on the JS/TS files the turn changed in a project.

A chat turn that changed code files in a project (commands.project_root)
ends with a ``code_checks_offer`` frame, and the chat asks the user whether to
run the checks. A yes calls ``POST /api/code-tools/check``: the app runs the
tools itself, outside the model, and answers with the findings. Only when
there are findings does the chat send them to the model, as the user's next
message. A clean run costs no tokens. Runs nobody watches (agents, scheduled
and headless runs) are never asked: the runner sends the frame for a chat
turn only.
"""

import os

from fastapi import APIRouter

from . import eslint, ruff
from .commands import JS_EXTENSIONS, PYTHON_EXTENSIONS, project_root

router = APIRouter(prefix="/api/code-tools", tags=["code-tools"])

# The tools that write a file the assistant names by path.
_WRITE_TOOLS = frozenset({"Write.replace", "Edit", "Write.create", "SaveFile"})


def _checkable(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    return ext in (*PYTHON_EXTENSIONS, *JS_EXTENSIONS) and os.path.isfile(path)


def changed_code_files(messages: list, ws: str | None) -> list[str]:
    """The Python and JS/TS files the current turn wrote in a project, as
    absolute paths in the order it first wrote them. ``ws`` is the session's
    folder (None for no folder). Only files that exist now: one the turn
    wrote and then removed has nothing to check."""
    from server.chat.turn_rows import turn_messages
    from server.tool_dispatch import resolved_call

    found: list[str] = []
    for m in turn_messages(messages):
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            # A write sent through the dispatcher is the same write.
            name, given = resolved_call(block)
            if name not in _WRITE_TOOLS:
                continue
            named = str(given.get("destination") or given.get("path") or "")
            if not named:
                continue
            resolved = os.path.expanduser(named)
            if not os.path.isabs(resolved) and ws:
                resolved = os.path.join(ws, resolved)
            if not os.path.isabs(resolved):
                continue  # a relative path with no workspace names no file
            full = os.path.realpath(resolved)
            if _checkable(full) and full not in found and project_root(full, ws):
                found.append(full)
    return found


def offer(messages: list, ws: str | None) -> dict | None:
    """The ``code_checks_offer`` frame for a turn that changed code files in a
    project, else None."""
    files = changed_code_files(messages, ws)
    return {"code_checks_offer": {"files": files}} if files else None


def _check_one(folder: str | None, full: str) -> dict:
    is_python = os.path.splitext(full)[1].lower() in PYTHON_EXTENSIONS
    tool = "ruff" if is_python else "eslint"
    root = project_root(full, folder)
    if root is None:
        name = os.path.basename(full)
        return {
            "path": full,
            "tool": tool,
            "issues": None,
            "text": f"{name} was not checked: it is in no project.",
        }
    rel = os.path.relpath(full, root)
    issues, text = (ruff if is_python else eslint).check(root, full, rel)
    return {"path": full, "tool": tool, "issues": issues, "text": text}


def run(folder: str | None, files: list[str]) -> dict:
    """Check ``files`` and answer with one result per file, the total number
    of findings, and ``report``: the message that carries the findings to the
    model (empty when there are none). ``issues`` is None for a file that
    could not be checked; its ``text`` says why."""
    results = [_check_one(folder, f) for f in files]
    found = [r for r in results if r["issues"]]
    total = sum(r["issues"] for r in found)
    report = ""
    if found:
        count = "1 issue" if total == 1 else f"{total} issues"
        report = (
            f"I ran the code checks on the files your last turn changed. They found {count}. "
            "Fix them, and change nothing else.\n\n" + "\n\n".join(r["text"] for r in found)
        )
    return {"results": results, "issues": total, "report": report}


@router.post("/check")
def check_files(body: dict):
    """Run the code checks on the files a ``code_checks_offer`` frame named,
    in the folder of the session that wrote them. A plain ``def``: FastAPI
    runs it in the threadpool, so the linters never block the event loop."""
    from server.infrastructure.session_paths import session_folder

    body = body if isinstance(body, dict) else {}
    session_id = body.get("session_id")
    folder = session_folder(session_id) if isinstance(session_id, str) else None
    named = body.get("files")
    files: list[str] = []
    for f in named if isinstance(named, list) else []:
        if isinstance(f, str) and os.path.isabs(f):
            full = os.path.realpath(f)
            if _checkable(full) and full not in files:
                files.append(full)
    return run(folder or None, files)
