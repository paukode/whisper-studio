"""Navigation and discovery endpoints: directory browsing, listing, filename
search, and the native folder picker.
"""

import asyncio
import json
import os

from fastapi import Request
from fastapi.responses import Response

from .. import router
from ..filesystem import _list_dir, _ws_folder_listing, _ws_search_files
from ..paths import _resolve_path, _ws_validate_path
from ..state import get_workspace_path
from .expected_root import refuse_other_root


@router.get("/browse")
async def ws_browse(path: str = ""):
    # The scan runs on a worker thread: a big folder, or one on a slow or
    # network volume, held the event loop (every session's stream and a
    # Disconnect click with it) for as long as the listing took.
    try:
        return await asyncio.to_thread(_browse, path)
    except PermissionError as e:
        return _permission_denied(e)


def _permission_denied(e: PermissionError) -> Response:
    """403 with the OS reason: a folder the app may not read is not empty."""
    return Response(
        content=json.dumps({"error": f"Cannot read {e.filename}: {e.strerror}"}),
        status_code=403,
        media_type="application/json",
    )


def _browse(path: str) -> dict:
    target = os.path.expanduser(path) if path else os.path.expanduser("~")
    target = _resolve_path(target)
    if not os.path.isdir(target):
        target = os.path.dirname(target)
        if not os.path.isdir(target):
            target = os.path.expanduser("~")
    target = os.path.realpath(target)
    entries = []
    # Files in the folder, so the picker can show what's inside the directory
    # you're about to connect (read-only, you connect to the folder, not a
    # single file). Capped so a huge directory can't bloat the response; the
    # full count is returned separately so the UI can say "showing N of M".
    files: list[dict] = []
    FILE_CAP = 250
    for name in sorted(os.listdir(target)):
        if name.startswith("."):
            continue
        full = os.path.join(target, name)
        # Rich shape with mtime so the UI can offer sort-by-modified.
        try:
            mtime = os.path.getmtime(full)
        except OSError:
            mtime = 0.0
        if os.path.isdir(full):
            entries.append({"name": name, "mtime": mtime})
        elif os.path.isfile(full):
            files.append({"name": name, "mtime": mtime})
    # When a folder has more files than the cap, keep the most-recently-modified
    # ones: capping the alphabetical scan order would make the UI's "newest
    # first" sort lie (the genuinely-newest could sit in the unsent tail). The
    # full count is reported separately so the UI can say "showing N of M".
    file_total = len(files)
    if file_total > FILE_CAP:
        files.sort(key=lambda f: f["mtime"], reverse=True)
        files = files[:FILE_CAP]
    return {
        "current": target,
        "parent": os.path.dirname(target),
        "entries": entries,
        "files": files,
        "file_total": file_total,
    }


def _mkdir_roots(ws: str | None) -> list[str]:
    """The folders a new folder may go in: ~/Documents, ~/Downloads, and the
    connected workspace. Real paths, so a symlink cannot stand in for one."""
    roots = [os.path.expanduser("~/Documents"), os.path.expanduser("~/Downloads")]
    if ws:
        roots.append(ws)
    return [os.path.realpath(r) for r in roots]


def _inside(path: str, root: str) -> bool:
    return os.path.commonpath([path, root]) == root


def _mkdir_refused(ws: str | None) -> Response:
    if ws:
        places = f"~/Documents, ~/Downloads, or the connected workspace ({ws})"
    else:
        places = "~/Documents or ~/Downloads (no workspace is connected)"
    return Response(
        content=json.dumps({"error": f"New folders can only be made inside {places}."}),
        status_code=403,
        media_type="application/json",
    )


@router.post("/mkdir")
async def ws_mkdir(request: Request):
    body = await request.json()
    path = body.get("path", "").strip()
    if not path:
        return Response(
            content=json.dumps({"error": "Path required"}),
            status_code=400,
            media_type="application/json",
        )
    # An absolute path (or ~) names the folder outright; a relative path is
    # inside the connected workspace.
    ws = get_workspace_path()
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        if not ws:
            return _mkdir_refused(ws)
        full = os.path.join(ws, path)
        if not _ws_validate_path(full, ws):
            return Response(
                content=json.dumps({"error": "Invalid path"}),
                status_code=403,
                media_type="application/json",
            )
    else:
        full = path
    # realpath resolves symlinks and ".." from left to right, so a link or a
    # ".." cannot carry the new folder out of an allowed place.
    real = os.path.realpath(full)
    if not any(_inside(real, root) for root in _mkdir_roots(ws)):
        return _mkdir_refused(ws)
    if os.path.lexists(full) or os.path.exists(real):
        return Response(
            content=json.dumps({"error": "Already exists"}),
            status_code=409,
            media_type="application/json",
        )
    try:
        os.makedirs(real)
        return {"path": real, "created": True}
    except Exception as e:
        return Response(
            content=json.dumps({"error": str(e)}), status_code=500, media_type="application/json"
        )


@router.get("/list-dir")
async def list_dir_endpoint(path: str = ""):
    """List immediate children of a directory within the workspace (lazy loading)."""
    ws = get_workspace_path()
    if not ws:
        return Response(
            content=json.dumps({"error": "No workspace"}),
            status_code=400,
            media_type="application/json",
        )
    if path:
        full = os.path.join(ws, path)
        if not _ws_validate_path(full, ws) or not os.path.isdir(full):
            return Response(
                content=json.dumps({"error": "Directory not found"}),
                status_code=404,
                media_type="application/json",
            )
    try:
        entries = await asyncio.to_thread(_list_dir, ws, path)
    except PermissionError as e:
        return _permission_denied(e)
    return {"entries": entries}


@router.get("/search-files")
async def ws_search_files_endpoint(
    q: str = "", limit: int = 100, folders: bool = False, root: str = ""
):
    """Search for files matching a query across the entire workspace, and
    for folders too with ``folders=true`` (the composer's @ menu). ``root``
    is the workspace the client searches; another root is refused with no
    results (expected_root.py)."""
    ws = get_workspace_path()
    refused = refuse_other_root(ws, root)
    if refused:
        return refused
    if not q.strip():
        return {"results": []}
    # A walk of the whole workspace, fired per keystroke by the @-mention
    # autocomplete and the panel's file search, often while a turn streams.
    results = await asyncio.to_thread(
        _ws_search_files, ws, q.strip(), max_results=min(limit, 500), folders=folders
    )
    return {"results": results}


@router.post("/attach-folder")
async def ws_attach_folder(request: Request):
    """Store a workspace folder's listing as a document attachment: what a
    folder picked from the composer's @ menu sends. Body: ``{"path": rel}``."""
    from server.attachments import add_text_document

    ws = get_workspace_path()
    if not ws:
        return Response(
            content=json.dumps({"error": "No workspace"}),
            status_code=400,
            media_type="application/json",
        )
    rel = str((await request.json()).get("path") or "").strip("/")
    full = os.path.join(ws, rel)
    if not rel or not _ws_validate_path(full, ws) or not os.path.isdir(full):
        return Response(
            content=json.dumps({"error": "Folder not found"}),
            status_code=404,
            media_type="application/json",
        )
    try:
        text = await asyncio.to_thread(_ws_folder_listing, ws, rel)
    except PermissionError as e:
        return _permission_denied(e)
    filename = f"{os.path.basename(rel)}/"
    return {"id": await add_text_document(filename, text), "filename": filename}


_PICK_FOLDER_TIMEOUT_S = 120


async def _run_folder_dialog() -> tuple[int, str]:
    """Run the native folder dialog without blocking the event loop.

    The dialog stays open for as long as the user takes (up to two minutes).
    Run synchronously it stalled every other request for that whole time:
    other sessions' streams, heartbeats, /status and a Disconnect click.
    """
    proc = await asyncio.create_subprocess_exec(
        "osascript",
        "-e",
        'POSIX path of (choose folder with prompt "Select workspace folder")',
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), _PICK_FOLDER_TIMEOUT_S)
    except (TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


# osascript reports the dialog's Cancel button as error -128 ("User canceled").
_USER_CANCELED = "(-128)"


@router.get("/pick-folder")
async def ws_pick_folder():
    """Open native OS folder picker dialog and return the selected path.

    Cancel (or no choice within two minutes, when the dialog closes itself)
    returns ``cancelled``. Any other osascript failure is an error with its
    message, never a quiet cancel."""
    try:
        returncode, stdout, stderr = await _run_folder_dialog()
    except TimeoutError:
        return {"path": None, "cancelled": True}
    path = stdout.strip().rstrip("/")
    if returncode == 0 and path:
        return {"path": path}
    if returncode != 0 and _USER_CANCELED in stderr:
        return {"path": None, "cancelled": True}
    detail = stderr.strip() or f"osascript exited with code {returncode} and no folder"
    return Response(
        content=json.dumps({"error": f"The folder dialog failed: {detail}"}),
        status_code=500,
        media_type="application/json",
    )
