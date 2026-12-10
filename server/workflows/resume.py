"""The run that a resume continues (server/workflows/tools.py, routes.py).

A resume runs the script snapshot of an earlier run again, so it is a launch
of that script. It passes the same gate as a new script:

- Only the chat that started the run can resume it.
- A run that still runs cannot be resumed (two runs would replay one journal).
- The card shows as for a new script (launch_policy.launch_decision), unless
  the user approved these exact bytes in this session, or the bytes are a
  trusted saved workflow.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from server.workflows import manager, store
from server.workflows.journal import run_dir
from server.workflows.launch_policy import is_session_granted

# Why a resume was refused, as an HTTP status for the approval route.
NOT_FOUND, NOT_OWNER, STILL_RUNNING = 404, 403, 409


@dataclass(frozen=True)
class ResumeSource:
    run: dict
    script: str


@dataclass(frozen=True)
class ResumeRefused:
    message: str
    status: int


def resume_source(run_id: str, session_id: str) -> ResumeSource | ResumeRefused:
    """The earlier run and its script snapshot, or why the resume is refused."""
    run = manager.get_run(run_id)
    if not run:
        return ResumeRefused(f"No workflow run '{run_id}' to resume.", NOT_FOUND)
    if not session_id or run.get("session_id") != session_id:
        return ResumeRefused(
            f"Run '{run_id}' belongs to another chat. Only the chat that started a run "
            "can resume it.",
            NOT_OWNER,
        )
    if run_id in manager._live:
        return ResumeRefused(
            f"Run '{run_id}' is still running. Stop it before you resume it.", STILL_RUNNING
        )
    try:
        with open(os.path.join(run_dir(run_id), "workflow.mjs"), encoding="utf-8") as f:
            script = f.read()
    except OSError:
        return ResumeRefused(f"Run '{run_id}' has no script snapshot to resume.", NOT_FOUND)
    return ResumeSource(run, script)


def trusted_saved(run: dict, script: str) -> bool:
    """True when the snapshot is byte for byte a trusted saved workflow."""
    slug = store.slugify(str(run.get("name") or ""))
    saved = store.load_script(slug) if slug else None
    return bool(saved and saved["trusted"] and saved["script"].strip() == script.strip())


def needs_no_card(session_id: str, source: ResumeSource) -> bool:
    return is_session_granted(session_id, source.script) or trusted_saved(source.run, source.script)
