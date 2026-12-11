"""Memory REST API: browse, edit, delete, and promote memory files.

Backs the Memory viewer UI. Mounted at /api/memory in main.py. A
path-traversal check on every filename, a secret scan on every write, and
after every change the index of the folder is made to agree with its fact
files (server/memory/memdir.py sync_index). The viewer does not edit
MEMORY.md itself.
"""

import logging
import os
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request

from server.infrastructure.session_paths import folder_from_client
from server.memory.memdir import (
    ENTRYPOINT_NAME,
    SCOPE_GLOBAL,
    SCOPE_PROJECT,
    get_global_memory_dir,
    get_memory_dir,
    is_path_within_memory_dir,
    load_memory_index,
    normalize_memory_filename,
    sync_index,
)
from server.memory.memdir import WRITE_LOCK as _WRITE_LOCK
from server.memory.memdir import atomic_write as _atomic_write
from server.memory.scan import scan_memory_files
from server.memory.secret_scanner import check_and_block

log = logging.getLogger("whisper-studio")

memory_router = APIRouter(prefix="/api/memory", tags=["memory"])


def _tier_dir(scope: str, folder: str = "") -> str:
    """Resolve a scope to its directory or raise a client error. The project
    tier is the memory of the session's own folder, which the client names
    (the folder the workspace panel shows can differ)."""
    if scope == SCOPE_GLOBAL:
        return get_global_memory_dir()
    if scope == SCOPE_PROJECT:
        ws = folder_from_client(folder)
        if not ws:
            raise HTTPException(status_code=400, detail="This session has no project folder")
        return get_memory_dir(ws)
    raise HTTPException(status_code=400, detail=f"Unknown scope: {scope}")


def _safe_path(memory_dir: str, filename: str) -> str:
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    abs_path = os.path.normpath(os.path.join(memory_dir, filename))
    if not is_path_within_memory_dir(abs_path, memory_dir):
        raise HTTPException(status_code=400, detail="Path escapes memory directory")
    return abs_path


def _guard_index_file(filename: str) -> None:
    if os.path.basename(os.path.normpath(filename)).lower() == ENTRYPOINT_NAME.lower():
        raise HTTPException(
            status_code=400, detail="MEMORY.md is the index: it follows the fact files"
        )


def _list_tier(scope: str, memory_dir: str) -> dict:
    files = [
        {
            "filename": m.filename,
            "name": m.name,
            "description": m.description,
            "type": m.type,
            "scope": scope,
            "mtime": datetime.fromtimestamp(m.mtime, tz=UTC).isoformat(),
            "size": m.size,
        }
        for m in scan_memory_files(memory_dir)
    ]
    return {"scope": scope, "files": files, "index": load_memory_index(memory_dir)}


@memory_router.get("")
async def list_memory(folder: str = ""):
    """Both tiers: file manifests + index content. The project tier only for
    a session in a project folder."""
    tiers = [_list_tier(SCOPE_GLOBAL, get_global_memory_dir())]
    ws = folder_from_client(folder)
    if ws:
        tiers.append(_list_tier(SCOPE_PROJECT, get_memory_dir(ws)))
    return {"tiers": tiers, "has_project": bool(ws)}


@memory_router.get("/file")
async def read_memory_file(scope: str, filename: str, folder: str = ""):
    memory_dir = _tier_dir(scope, folder)
    abs_path = _safe_path(memory_dir, filename)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail=f"Not found: {filename}")
    try:
        with open(abs_path, encoding="utf-8", errors="replace") as f:
            return {"scope": scope, "filename": filename, "content": f.read()}
    except OSError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


def _rebuild_after_change(change: str, *memory_dirs: str) -> None:
    """Bring each tier index in line after a file change that already happened.
    Tries every tier; a failure is a 500 whose detail says the change was
    made and which index is stale."""
    errors = []
    for memory_dir in memory_dirs:
        try:
            sync_index(memory_dir)
        except OSError as e:
            errors.append(str(e))
    if errors:
        raise HTTPException(
            status_code=500,
            detail=f"{change}, but the index is stale: {'; '.join(errors)}",
        )


@memory_router.put("/file")
async def save_memory_file(request: Request):
    """Save raw file content (the header included). Secret-scanned like every
    other memory write; the tier index then gets a line for a new file."""
    body = await request.json()
    scope = body.get("scope", "")
    filename = body.get("filename", "")
    content = body.get("content", "")

    # Force a .md suffix and refuse dotfiles, so the file is listed. Runs before the index guard so a bare "memory" normalizes to
    # "MEMORY.md" and is still caught below.
    filename, err = normalize_memory_filename(filename)
    if err:
        raise HTTPException(status_code=400, detail=err)

    _guard_index_file(filename)
    memory_dir = _tier_dir(scope, body.get("folder", ""))
    abs_path = _safe_path(memory_dir, filename)

    is_clean, findings = check_and_block(content)
    if not is_clean:
        rules = ", ".join(f["label"] for f in findings)
        raise HTTPException(status_code=400, detail=f"Content contains potential secrets ({rules})")

    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with _WRITE_LOCK:
        try:
            _atomic_write(abs_path, content)
        except OSError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        log.info("Memory file saved via API: %s (scope=%s)", filename, scope)
        _rebuild_after_change(f"{filename} was saved", memory_dir)
    return {"saved": True, "scope": scope, "filename": filename}


@memory_router.delete("/file")
async def delete_memory_file(scope: str, filename: str, folder: str = ""):
    _guard_index_file(filename)
    memory_dir = _tier_dir(scope, folder)
    abs_path = _safe_path(memory_dir, filename)
    if not os.path.isfile(abs_path):
        raise HTTPException(status_code=404, detail=f"Not found: {filename}")
    with _WRITE_LOCK:
        try:
            os.remove(abs_path)
        except OSError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        log.info("Memory file deleted via API: %s (scope=%s)", filename, scope)
        _rebuild_after_change(f"{filename} was deleted", memory_dir)
    return {"deleted": True, "scope": scope, "filename": filename}


@memory_router.post("/promote")
async def promote_memory_file(request: Request):
    """Move a file from the project tier to global (make a fact cross-project).

    Refuses to overwrite an existing global file with the same name; delete
    or rename it first. Both tier indexes follow.
    """
    body = await request.json()
    filename = body.get("filename", "")

    _guard_index_file(filename)
    project_dir = _tier_dir(SCOPE_PROJECT, body.get("folder", ""))
    global_dir = get_global_memory_dir()
    src = _safe_path(project_dir, filename)
    dst = _safe_path(global_dir, filename)

    if not os.path.isfile(src):
        raise HTTPException(status_code=404, detail=f"Not found in project memory: {filename}")
    if os.path.exists(dst):
        raise HTTPException(
            status_code=409,
            detail=f"{filename} already exists in global memory; delete or rename it first",
        )

    with _WRITE_LOCK:
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(src, dst)
        except OSError as e:
            raise HTTPException(status_code=500, detail=str(e)) from e
        log.info("Memory file promoted to global: %s", filename)
        _rebuild_after_change(f"{filename} was moved to global memory", project_dir, global_dir)
    return {"promoted": True, "filename": filename}
