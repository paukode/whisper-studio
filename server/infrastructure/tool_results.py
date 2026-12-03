"""The whole text of each long tool result, kept per session for the export.

The chat shows, and the session row saves, a preview of each tool result
(server/tool_executor.py PREVIEW_CHARS). That keeps a long session light in
the window and in every save, but an export made from the saved row then held
only the previews, which was too little to diagnose a session from. So the
text the model received for a call is kept here whenever the preview cut it,
and the export puts it back (server/infrastructure/sessions_routes.py).

One file per session, ``<data root>/tool_results/<session_id>.jsonl``, one
``{"id": tool_use_id, "text": ...}`` line per call. A result over its size
cap arrives here as the short block that stands for it; its full output is
in its own file (server/chat/result_store.py). Deleting a session deletes
its file. Never raises: a record that cannot be written costs the export that
one full text, never the turn.
"""

from __future__ import annotations

import json
import logging
import os
import threading

from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")

_lock = threading.Lock()

# The kept results of a session, in its tool-results folder.
KEPT_FILE = "kept.jsonl"


def _file(session_id: str | None, *, create: bool = False) -> str | None:
    """The session's file, or None when the id cannot name one (it arrives in
    request bodies, so it must be one plain file name). A reader gets None
    for a session that has no tool-results folder; a writer passes
    ``create``."""
    safe = (session_id or "").strip()
    if not safe or any(c in safe for c in ("/", "\\", "\0")) or safe[0] in "._":
        return None
    if create:
        folder = session_paths.tool_results_dir(safe)
    else:
        folder = session_paths.existing(safe, session_paths.TOOL_RESULTS)
    return os.path.join(folder, KEPT_FILE) if folder else None


def record(session_id: str | None, tool_use_id: str, text: str) -> None:
    """Keep ``text``, the result the model received for ``tool_use_id``."""
    path = _file(session_id, create=True) if tool_use_id else None
    if not path:
        return
    try:
        line = json.dumps({"id": tool_use_id, "text": text}, ensure_ascii=False)
        with _lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except (OSError, TypeError, ValueError) as e:
        log.warning("tool result of %s not kept for the export (%s)", tool_use_id, e)


def load(session_id: str | None) -> dict[str, str]:
    """Every kept text of the session by tool_use_id; the last one wins for a
    call that was answered twice (an approval, then its real result)."""
    path = _file(session_id)
    kept: dict[str, str] = {}
    if not path:
        return kept
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue  # a line cut by a crash mid-write
                if isinstance(row, dict) and isinstance(row.get("text"), str):
                    kept[str(row.get("id") or "")] = row["text"]
    except OSError:
        return kept
    kept.pop("", None)
    return kept
