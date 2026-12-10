"""Durable per-round request snapshots: "model-visible means logged".

Every model round's assembled request (system prompt, tool schemas, message
history, generation params) is written as one gzip JSON file, so any past
request can be reconstructed exactly, long after the turn ran: which passages
were injected, which tool schemas were advertised, which system prompt variant
was active. Without this the assembled envelope existed only in memory and the
server log's one Turn-setup line; debugging "what did the model actually see
on turn N" meant reproducing the turn.

Layout: <session folder>/requests/<ts>-r<round>.json.gz
(server/infrastructure/session_paths.py)
Retention: files older than RETENTION_DAYS are pruned opportunistically on
write, in the session that wrote and, at
most once per SWEEP_INTERVAL_S, in every other session too: a session that
ended never writes again, so its snapshots stayed on disk for good. A
per-session cap bounds pathological turn counts. Writes are best-effort and never fail the turn.

Read-back:
  GET /api/sessions/{session_id}/requests          -> newest-first listing
  GET /api/sessions/{session_id}/requests/{name}   -> the full snapshot JSON
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import time
from datetime import UTC, datetime

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from server.infrastructure import session_paths

log = logging.getLogger("whisper-studio")

router = APIRouter(tags=["request-snapshots"])

RETENTION_DAYS = 7
# How often a write also sweeps the expired snapshots of every other session.
SWEEP_INTERVAL_S = 3600
_last_sweep = 0.0
MAX_PER_SESSION = 500
# One snapshot's JSON is capped before compression; a 1M-token context can
# serialize to tens of MB and the point is debuggability, not an archive.
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-.]{1,128}$")
_SNAPSHOT_NAME_RE = re.compile(r"^[0-9TZ.\-:]{1,64}-r\d+\.json\.gz$")


def _session_dir(session_id: str, *, create: bool = False) -> str | None:
    """The requests folder of a session
    (server/infrastructure/session_paths.py). A reader gets None for a
    session that has none; a writer passes ``create``."""
    if not _SESSION_ID_RE.match(session_id or ""):
        return None
    if create:
        return session_paths.requests_dir(session_id)
    return session_paths.existing(session_id, session_paths.REQUESTS)


def _prune(session_dir: str) -> None:
    """Drop expired snapshots (all sessions share the age rule) and enforce the
    per-session count cap. Called on write; failures are logged and ignored."""
    cutoff = time.time() - RETENTION_DAYS * 86400
    try:
        names = sorted(os.listdir(session_dir))
    except OSError:
        return
    paths = [os.path.join(session_dir, n) for n in names]
    for p in paths:
        try:
            if os.path.getmtime(p) < cutoff:
                os.unlink(p)
        except OSError:
            pass
    try:
        remaining = sorted(
            (p for p in paths if os.path.exists(p)), key=lambda p: os.path.getmtime(p)
        )
        for p in remaining[: max(0, len(remaining) - MAX_PER_SESSION)]:
            os.unlink(p)
    except OSError:
        pass


def _sweep_other_sessions() -> None:
    """Drop the expired snapshots of every session, and a session folder left
    empty, at most once per SWEEP_INTERVAL_S. Called on write; failures are
    ignored."""
    global _last_sweep
    now = time.time()
    if now - _last_sweep < SWEEP_INTERVAL_S:
        return
    _last_sweep = now
    cutoff = now - RETENTION_DAYS * 86400
    for session_dir in list(session_paths.session_folders(session_paths.REQUESTS)):
        try:
            for entry in os.scandir(session_dir):
                if entry.is_file(follow_symlinks=False) and entry.stat().st_mtime < cutoff:
                    os.unlink(entry.path)
            if not os.listdir(session_dir):
                os.rmdir(session_dir)
        except OSError:
            pass


def record_request_snapshot(
    *,
    session_id: str,
    round_num: int,
    adapter,
    tools: list[dict],
    messages: list,
    effort_label: str | None = None,
    ultracode: bool = False,
    is_last_round: bool = False,
    wire=None,
    attempt: int = 0,
) -> None:
    """Write one round's assembled request to disk. Best-effort: every failure
    is swallowed after a log line, because a snapshot must never cost a turn.

    ``wire`` is the exact body posted to the model server, for an adapter that
    reshapes the request (a dict, or a zero-argument callable run here, off
    the loop). ``attempt`` numbers extra requests within one round, such as
    the local adapter's empty-completion retry.

    Called synchronously-safe (pure CPU + one file write); the runner schedules
    it on the default executor to keep gzip off the event loop.
    """
    # The time of the request, taken before the folder is looked up: two
    # snapshots of one round (a retry) keep the order they were made in.
    now = datetime.now(UTC)
    try:
        sdir = _session_dir(session_id, create=True)
        if not sdir:
            return
        snapshot = {
            "ts": now.isoformat(),
            "session_id": session_id,
            "round": round_num,
            "is_last_round": is_last_round,
            "provider": getattr(adapter, "provider", "unknown"),
            "model_key": getattr(adapter, "model_key", ""),
            "model_id": getattr(adapter, "model_id", ""),
            "effort_label": effort_label,
            # The turn's Ultracode switch: which prompt and catalog variant
            # this round was built with.
            "ultracode": bool(ultracode),
            "tool_names": [t.get("name", "?") for t in tools],
            "tools": tools,
            "messages": messages,
            "attempt": attempt,
        }
        if wire is not None:
            try:
                snapshot["wire_request"] = wire() if callable(wire) else wire
            except Exception as e:  # noqa: BLE001 - the failure is the finding
                snapshot["wire_request"] = {"error": str(e) or e.__class__.__name__}
        describe = getattr(adapter, "describe_request", None)
        if callable(describe):
            try:
                snapshot["request_env"] = describe()
            except Exception as e:  # noqa: BLE001 - adapter-specific, non-fatal
                snapshot["request_env"] = {"error": str(e)}
        raw = json.dumps(snapshot, ensure_ascii=False, default=str)
        if len(raw) > MAX_SNAPSHOT_BYTES:
            snapshot["messages"] = (
                f"(omitted: serialized request was {len(raw)} bytes, "
                f"over the {MAX_SNAPSHOT_BYTES} byte snapshot cap)"
            )
            if isinstance(snapshot.get("wire_request"), dict):
                snapshot["wire_request"] = {
                    **snapshot["wire_request"],
                    "messages": snapshot["messages"],
                }
            raw = json.dumps(snapshot, ensure_ascii=False, default=str)
        os.makedirs(sdir, exist_ok=True)
        ts_name = now.strftime("%Y%m%dT%H%M%S.%f")
        path = os.path.join(sdir, f"{ts_name}-r{round_num}.json.gz")
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            f.write(raw)
        os.replace(tmp, path)
        _prune(sdir)
        _sweep_other_sessions()
    except Exception as e:  # noqa: BLE001 - never let a snapshot cost a turn
        log.warning("request snapshot failed for %s round %s: %s", session_id, round_num, e)


# ── Read-back API ────────────────────────────────────────────────────────────


@router.get("/api/sessions/{session_id}/requests")
async def list_request_snapshots(session_id: str):
    sdir = _session_dir(session_id)
    if not sdir or not os.path.isdir(sdir):
        return {"snapshots": []}
    entries = []
    for name in sorted(os.listdir(sdir), reverse=True):
        if not name.endswith(".json.gz"):
            continue
        p = os.path.join(sdir, name)
        try:
            entries.append(
                {
                    "name": name,
                    "bytes": os.path.getsize(p),
                    "modified": datetime.fromtimestamp(os.path.getmtime(p), tz=UTC).isoformat(),
                }
            )
        except OSError:
            continue
    return {"snapshots": entries}


@router.get("/api/sessions/{session_id}/requests/{name}")
async def read_request_snapshot(session_id: str, name: str):
    sdir = _session_dir(session_id)
    if not sdir or not _SNAPSHOT_NAME_RE.match(name or ""):
        return JSONResponse({"error": "not found"}, status_code=404)
    path = os.path.join(sdir, name)
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001 - corrupt file is data, not a crash
        return JSONResponse({"error": f"unreadable snapshot: {e}"}, status_code=500)
