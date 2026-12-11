"""All `@register_executor` handlers for workspace tools.

Imports from sibling modules (paths/state/filesystem/commands), no FastAPI
or route deps. The decorators fire at import time, so the package `__init__.py`
must import this module for tool registration to take effect.

Also home to:
- execute_open_folder: the bridge tool_router.py calls
- _normalize_quotes + _replace_with_normalization: quote-tolerant matching
  used by Edit

Bash asks read_only._is_read_only_command whether a command may skip
the approval card.
"""

import base64
import json
import logging
import os
import subprocess
from dataclasses import dataclass

from server import file_state
from server.approval.markers import approval_request
from server.executors import register_executor
from server.security import outside_content
from server.security import secret_reads as secret_reads_policy
from server.security.permissions import bypass_call

from .commands import (
    _apply_stdin_redirect,
    _interpret_exit_code,
    _is_silent_command,
    _needs_stdin_redirect,
    _validate_command,
)
from .filesystem import _list_dir
from .paths import (
    _WS_BINARY_EXTS,
    _is_system_path,
    _normalize_lf,
    _ws_path_allowed,
    in_other_scratch,
    own_scratch_dir,
    stage_file_bytes,
    ws_path_changeable,
)
from .read_only import _is_read_only_command
from .state import (
    _workspace_prompt_payload,
    connect_workspace,
    get_workspace_path,
    inside_workspace,
    resolve_write_destination,
    scratch_work_root,
    workspace_lost_message,
)
from .worktree_lookup import find_worktree, worktree_names

log = logging.getLogger("whisper-studio")


def outside_roots_error(path: str, ws: str, session_id: str) -> str:
    """The refusal for a ws_* file tool aimed at changing a file outside both
    places it may change.

    A plain tool result, never the folder picker: the workspace the user
    connected is not in question, only the path is, and the model can act on
    this on its own (a path inside the workspace or its own scratch folder, a
    save the user approves, or Terminal.run's escalation) without pausing the
    turn. Reading is a different matter: Read and LS
    read anywhere but other sessions' scratch folders (see resolve_read_path)."""
    if in_other_scratch(os.path.join(ws, path), session_id):
        return other_scratch_error(path, session_id)
    scratch = own_scratch_dir(session_id)
    places = f"this session's scratch folder ({scratch})" if scratch else "a scratch folder"
    return (
        f"Error: {path} is outside the connected workspace ({ws}) and outside "
        f"{places}. The ws_* file tools "
        "change files only in those two places (reading works anywhere). To write "
        "elsewhere, pass the absolute path to Write or SaveFile, which asks "
        "the user to approve the save."
    )


def other_scratch_error(path: str, session_id: str) -> str:
    """The refusal for a ws_* file tool aimed at another session's scratch
    folder: a session works only in its own (the user's rule)."""
    return (
        f"Error: {path} is in another session's scratch folder. This session reads "
        f"and changes files only in its own scratch folder ({own_scratch_dir(session_id)})."
    )


# resolve_read_path's refusal for a secret path the call may not read without
# a person's yes: the read tool turns it into a secret_read card.
SECRET_READ_NEEDED = "secret read needs approval"


def resolve_read_path(
    path: str, ws: str | None, session_id: str, secret_reads: bool = False, listing: bool = False
) -> tuple[str | None, str | None]:
    """Where a ws_* read tool reads from: ``(full path, refusal)``.

    Reading never asks and is allowed anywhere on this machine (the user's
    rule), so an absolute path may point outside the connected workspace and
    the scratch folder, with or without a workspace connected; a relative
    path needs the workspace to resolve against. The exceptions are other
    sessions' scratch folders (a session works only in its own) and the kernel
    pseudo-filesystems, refused with a plain error, and the credential stores
    (server/security/sensitive_paths.py): their content is read only with
    ``secret_reads`` (a person's yes), else refused with SECRET_READ_NEEDED so
    the tool asks (server/security/secret_reads.py). ``listing`` (names only,
    no content) needs no yes."""
    raw = os.path.expanduser((path or "").strip())
    if os.path.isabs(raw):
        full = raw
    elif ws:
        full = os.path.join(ws, raw) if raw and raw != "." else ws
    else:
        return None, "No workspace connected."
    if in_other_scratch(full, session_id):
        return None, other_scratch_error(path, session_id)
    if ws and _ws_path_allowed(full, ws, session_id):
        return full, None
    if _is_system_path(full):
        return None, f"Error: {path} is not a readable location."
    from server.security.sensitive_paths import is_sensitive_path

    if is_sensitive_path(full) and not (secret_reads or listing):
        return None, SECRET_READ_NEEDED
    return full, None


def open_folder_now(path: str) -> str:
    """Create the folder if needed, connect it, and return connection info.

    The part of OpenFolder that actually DOES the thing, split out so the
    approval executor (server/approval/executors.py::_do_folder_access) runs
    the very action the user approved. ``path`` must already be expanded and
    realpath'd.

    Refused in a turn whose workspace the user let go of (see
    connect_workspace): reconnecting that folder would undo their disconnect.
    """
    lost = workspace_lost_message()
    if lost:
        return json.dumps({"error": lost})
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return json.dumps({"error": f"Could not create folder: {e}"})
    # The same connect as the UI's (config, recents, backups, the git and
    # workspace watchers, and on a switch the old workspace's cwds and
    # worktrees), as a tool: a turn that lost its workspace is refused.
    try:
        path = connect_workspace(path)
    except ValueError as e:
        return json.dumps({"error": str(e)})
    # The turn goes on in the folder it opened, and its session moves into
    # that folder when the turn ends (server/chat/routes.py).
    from server.workspace.state import session_folder_binding

    bound = session_folder_binding()
    if bound is not None:
        bound.path = path
    entries = _list_dir(path)
    return json.dumps(
        {
            "opened": True,
            "path": path,
            "files": len(entries),
            "__ws_switch__": path,  # Signal frontend to switch workspace view
        }
    )


def execute_open_folder(tool_input: dict) -> str:
    """Resolve the folder the user named, connect it as the workspace (creating
    it only when asked), and return connection info.

    Resolution (server/workspace/folder_lookup.py): an existing path wins; a
    bare or misspelled name is matched against its parent, the usual roots and
    recent workspaces. One confident match proceeds; several come back as
    ``candidates`` for the model to confirm with the user; none comes back with
    the folders that DO exist there (``available``) so the model asks with real
    names instead of inventing some. Nothing is ever created unless
    ``create=true`` was passed: a misheard or mistyped name must not turn into
    an approval card for a folder nobody asked for.
    """
    raw = str(tool_input.get("path", "")).strip()
    if not raw:
        return json.dumps({"error": "path is required"})
    # The user disconnected (or switched away from) this turn's workspace
    # mid-turn. Opening a folder now would undo that, so the turn tells the
    # user instead.
    lost = workspace_lost_message()
    if lost:
        return json.dumps({"error": lost})
    switch = _flag(tool_input.get("switch"))
    create = _flag(tool_input.get("create"))

    from server.workspace.folder_lookup import browse_names, resolve_folder
    from server.workspace.state import load_recent_workspaces

    recents = load_recent_workspaces()
    resolved, candidates = resolve_folder(raw, recents=recents)
    if resolved is None:
        if candidates:
            return json.dumps(
                {
                    "error": f"No folder is named exactly {raw!r}, but these are close.",
                    "candidates": candidates,
                    "hint": (
                        "Ask the user which one they meant (AskUser, options = these "
                        "exact names; for a single name, ask whether they meant it, with the "
                        "options Yes and No), then call OpenFolder again with that path. Never "
                        "offer names that are not in this list. Pass create=true only if the "
                        "user asks for a new folder."
                    ),
                }
            )
        if not create:
            return json.dumps(
                {
                    "error": f"No folder matching {raw!r} exists in the usual places.",
                    "available": browse_names(raw, recents=recents),
                    "hint": (
                        "The name was probably misheard or mistyped. Ask the user which of the "
                        "available folders they meant (AskUser with two or more of "
                        "those exact names, the closest ones), or for the full path. Never invent folder "
                        "names, and never create a folder unless the user asked for a new one "
                        "(then pass create=true with the full path)."
                    ),
                }
            )
        path = os.path.realpath(os.path.expanduser(raw))
    else:
        path = resolved

    existing = get_workspace_path()
    if existing and os.path.realpath(existing) != path and not switch:
        return json.dumps(
            {
                "error": (
                    f"A workspace is already connected at '{existing}'. Use Read, "
                    "Write, and Write to work with it. If the user explicitly "
                    "asked to open or switch to this other folder, call OpenFolder again "
                    "with switch=true."
                ),
                "resolved_path": path,
            }
        )
    # A folder outside the connected workspace goes through the folder_access
    # card, which follows the permission mode every time (Bypass opens it with
    # no card). Approving the card opens the folder. Nothing is remembered.
    if not inside_workspace(path, existing):
        payload = json.dumps(
            {
                "action": "folder_access",
                "path": path,
                "reason": "open this folder as the workspace",
                # The approval executor creates the folder if it does not
                # exist yet (OpenFolder has always been allowed to), then
                # connects it.
                "create": True,
            }
        )
        return approval_request(payload)
    return open_folder_now(path)


def _flag(value) -> bool:
    """Tool inputs arrive as JSON booleans, but models also send "true"."""
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("true", "yes", "1")


# --- Workspace Tool Executors ---


# result_cap=0 (result_store.UNCAPPED): the read keeps its own limit below,
# and its result is never saved to a file in its place.
@register_executor("Read", read_only=True, concurrent_safe=True, result_cap=0)
def _exec_read_file(tool_input, transcript, current_attachments):
    session_id = tool_input.pop("__session_id__", "")
    ws = get_workspace_path() or scratch_work_root(session_id)
    path = tool_input.get("path", "")
    full, refusal = resolve_read_path(
        path, ws, session_id, secret_reads=secret_reads_policy.stamped(tool_input)
    )
    if refusal == SECRET_READ_NEEDED:
        return secret_reads_policy.read_request("Read", tool_input, session_id)
    if refusal:
        return refusal
    if not os.path.isfile(full):
        return f"File not found: {path}"
    ext = os.path.splitext(path)[1].lower()
    if ext in _WS_BINARY_EXTS:
        return f"Binary file: {path} ({os.path.getsize(full)} bytes)"
    offset = tool_input.get("offset", 1)
    limit = tool_input.get("limit")
    ranged = bool(limit) or bool(offset and offset > 1)
    # The same range of the same unchanged file, with the earlier result
    # still in the conversation: one sentence, not the content again.
    repeat = file_state.check_repeat_read(session_id, full, tool_input)
    if repeat:
        return repeat
    # A large file is never returned whole, and never cut either: the model
    # is told the size and reads the part it needs.
    if not ranged:
        size = os.path.getsize(full)
        if size > READ_WHOLE_MAX_BYTES:
            return _too_large_to_read(path, f"{size:,} bytes")
    try:
        with open(full, errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return f"Error reading: {e}"
    total_lines = len(lines)
    if offset and offset > 1:
        lines = lines[offset - 1 :]
    if limit:
        lines = lines[:limit]
    start = max(offset or 1, 1)
    numbered = [f"{start + i:>5}\t{line.rstrip()}" for i, line in enumerate(lines)]
    result = "\n".join(numbered)
    if len(result) > READ_MAX_CHARS:
        tokens = f"about {len(result) // 4:,} tokens"
        if not ranged:
            return _too_large_to_read(path, f"{total_lines:,} lines, {tokens}")
        return (
            f"Error: lines {start} to {start + len(numbered) - 1} of {path} are {tokens}, "
            f"over the limit of {READ_MAX_CHARS // 4:,} for one read. Read a smaller range."
        )

    file_state.record_read(session_id, full, offset, limit, len(numbered), total_lines)
    return result


# What one Read call may return: about 25,000 tokens at 4 characters
# a token. A read with no range also refuses a file over READ_WHOLE_MAX_BYTES
# before it opens it.
READ_MAX_CHARS = 100_000
READ_WHOLE_MAX_BYTES = 256 * 1024


def _too_large_to_read(path: str, size: str) -> str:
    return (
        f"Error: {path} is too large to read whole ({size}; the limit for one read is "
        f"about {READ_MAX_CHARS // 4:,} tokens or {READ_WHOLE_MAX_BYTES // 1024} KB). "
        "Read a range with offset and limit, or search the file with Grep for "
        "the part you need."
    )


@register_executor("LS", read_only=True, concurrent_safe=True)
def _exec_list_dir(tool_input, transcript, current_attachments):
    session_id = tool_input.pop("__session_id__", "")
    ws = get_workspace_path() or scratch_work_root(session_id)
    path = tool_input.get("path", "").strip() or "."
    full, refusal = resolve_read_path(path, ws, session_id, listing=True)
    if refusal:
        return refusal
    if not os.path.isdir(full):
        return f"Not a directory: {path}"
    entries = []
    try:
        from .paths import _WS_IGNORED_DIRS

        for name in sorted(os.listdir(full)):
            if name.startswith(".") or name in _WS_IGNORED_DIRS:
                continue
            fp = os.path.join(full, name)
            if os.path.isdir(fp):
                entries.append(f"  {name}/")
            elif os.path.islink(fp) and not os.path.exists(fp):
                # A dangling symlink has no size; one used to fail the whole
                # listing with "No such file or directory".
                entries.append(f"  {name}  (broken link to {os.readlink(fp)})")
            else:
                sz = os.path.getsize(fp)
                entries.append(f"  {name}  ({sz} bytes)")
    except Exception as e:
        return f"Error: {e}"
    return "\n".join(entries) if entries else "(empty directory)"


# Grep and Glob executors have been moved to server/search/ package.
# They are registered via import in server/search/__init__.py.


@register_executor("Write.replace", read_only=False, concurrent_safe=False)
def _exec_write_file(tool_input, transcript, current_attachments):
    # With no folder connected the session's scratch folder is the working
    # folder (scratch_work_root); the picker is left for a call with no session.
    ws = get_workspace_path() or scratch_work_root(tool_input.get("__session_id__", ""))
    if not ws:
        return _workspace_prompt_payload("Write.replace", tool_input)
    session_id = tool_input.pop("__session_id__", "")
    path = tool_input.get("path", "")
    content = _normalize_lf(tool_input.get("content", ""))
    full = os.path.join(ws, path)
    if not ws_path_changeable(full, ws, session_id, bypass_call(tool_input)):
        return outside_roots_error(path, ws, session_id)
    if not os.path.isfile(full):
        return f"File not found: {path}. Use Write for new files."
    # Write gate: must have a full prior read, file must not have changed
    allowed, reason = file_state.check_write_allowed(session_id, full)
    if not allowed:
        return f"Error: {reason}"
    try:
        with open(full, errors="replace") as f:
            original = f.read()
    except Exception as e:
        return f"Error reading original: {e}"
    payload = json.dumps(
        {
            "action": "Write.replace",
            "path": path,
            "content": content,
            "original": original,
            "session_id": session_id,
        }
    )
    return approval_request(payload)


# ── Quote normalization for Edit ──────────────────────────────
# Maps typographic/smart quotes to their ASCII equivalents for matching.
# When old_string contains typographic quotes, we normalize them for the
# search but preserve the original quoting style in the replacement.

_TYPOGRAPHIC_QUOTES = {
    "“": '"',  # left double quotation mark
    "”": '"',  # right double quotation mark
    "‘": "'",  # left single quotation mark
    "’": "'",  # right single quotation mark
    "«": '"',  # left-pointing double angle quotation mark
    "»": '"',  # right-pointing double angle quotation mark
    "‹": "'",  # single left-pointing angle quotation mark
    "›": "'",  # single right-pointing angle quotation mark
}


def _normalize_quotes(text: str) -> str:
    """Replace typographic/smart quotes with ASCII equivalents."""
    for typo, ascii_char in _TYPOGRAPHIC_QUOTES.items():
        text = text.replace(typo, ascii_char)
    return text


class EditMismatch(ValueError):
    """An Edit's old_string does not fit the text: the message is for the model."""


def apply_edit(
    text: str, path: str, old_string: str, new_string: str, replace_all: bool
) -> tuple[str, int, bool]:
    """``text`` with ``old_string`` replaced by ``new_string``: the new text,
    how many places changed, and whether the match needed quote
    normalization. Raises EditMismatch when the old text is missing, or
    found more than once without ``replace_all``. The Edit handler uses it on
    the file it read, and the approved write uses it again on the file as it
    is when the write runs."""
    count = text.count(old_string)
    used_normalization = False
    if count == 0:
        count = _normalize_quotes(text).count(_normalize_quotes(old_string))
        if count == 0:
            raise EditMismatch(
                f"Error: old_string not found in {path}. "
                "Ensure the text matches exactly, including whitespace and indentation."
            )
        used_normalization = True
    if not replace_all and count > 1:
        raise EditMismatch(
            f"Error: old_string found {count} times in {path}. "
            "Provide more surrounding context to make the match unique, "
            "or set replace_all=true to replace all occurrences."
        )
    if used_normalization:
        new_text = _replace_with_normalization(text, old_string, new_string, replace_all)
    elif replace_all:
        new_text = text.replace(old_string, new_string)
    else:
        new_text = text.replace(old_string, new_string, 1)
    return new_text, (count if replace_all else 1), used_normalization


@register_executor("Edit", read_only=False, concurrent_safe=False)
def _exec_edit_file(tool_input, transcript, current_attachments):
    """Edit a file by exact string replacement with quote normalization."""
    ws = get_workspace_path() or scratch_work_root(tool_input.get("__session_id__", ""))
    if not ws:
        return _workspace_prompt_payload("Edit", tool_input)
    session_id = tool_input.pop("__session_id__", "")
    path = tool_input.get("path", "")
    old_string = tool_input.get("old_string", "")
    new_string = tool_input.get("new_string", "")
    replace_all = tool_input.get("replace_all", False)

    if not old_string:
        return "Error: old_string is required."
    if old_string == new_string:
        return "Error: old_string and new_string are identical."

    full = os.path.join(ws, path)
    if not ws_path_changeable(full, ws, session_id, bypass_call(tool_input)):
        return outside_roots_error(path, ws, session_id)
    if not os.path.isfile(full):
        return f"File not found: {path}"

    # No read gate here, unlike Write.replace: the edit replaces text that
    # must match the file on disk exactly (server/file_state.py).
    try:
        with open(full, errors="replace") as f:
            original = f.read()
    except Exception as e:
        return f"Error reading file: {e}"

    try:
        new_content, count, used_normalization = apply_edit(
            original, path, old_string, new_string, replace_all
        )
    except EditMismatch as e:
        return str(e)

    new_content = _normalize_lf(new_content)

    payload_data = {
        "action": "Edit",
        "path": path,
        "content": new_content,
        "original": original,
        "session_id": session_id,
        # An edit, not a whole-file write: what the session knows of the file
        # after it is what it knew before (file_state.record_write).
        "edit": True,
        # How many places changed: the result says so in place of a diff.
        "replacements": count,
        # The edit itself, so the write can apply it again to the file as it
        # is when it runs: another edit of this file in the same reply, or a
        # card answered later, may have changed it (approval/executors.py).
        "old_string": old_string,
        "new_string": new_string,
        "replace_all": bool(replace_all),
    }
    # Flag a fuzzy match so the approval banner can tell the user the edit
    # only matched after quote normalization, the model's old_string did not
    # match the file byte-for-byte (typographic vs. ASCII quotes). Omitted on
    # exact matches so the hint only shows when it is actually relevant.
    if used_normalization:
        payload_data["matched_via_normalization"] = True
    payload = json.dumps(payload_data)
    return approval_request(payload)


def _replace_with_normalization(
    original: str, old_string: str, new_string: str, replace_all: bool
) -> str:
    """Replace text in original using quote-normalized matching.

    Finds positions where the normalized old_string matches in the
    normalized original, then replaces those spans in the actual original.
    """
    normalized_original = _normalize_quotes(original)
    normalized_old = _normalize_quotes(old_string)

    # Find all match positions in the normalized text
    positions = []
    start = 0
    while True:
        idx = normalized_original.find(normalized_old, start)
        if idx == -1:
            break
        positions.append(idx)
        if not replace_all:
            break
        start = idx + len(normalized_old)

    if not positions:
        return original

    # Build result by replacing spans in the original text
    # Since normalization is char-for-char (same length), positions map directly
    result = []
    prev_end = 0
    for pos in positions:
        result.append(original[prev_end:pos])
        result.append(new_string)
        prev_end = pos + len(normalized_old)
    result.append(original[prev_end:])
    return "".join(result)


def _stage_and_request_save(
    dest: str, filename: str, data: bytes, *, create_only: bool = False
) -> str:
    """Shared tail of every direct-to-destination save: validate the
    destination against the sensitive-path denylist, write the FINISHED
    bytes to the app-sandbox staging area, and return the [WS_APPROVAL]
    payload whose approval simply MOVES the ready file into place
    (server/approval/executors.py's _do_save_to_path). By the time the user
    sees the card the file already exists, approving cannot fail on
    content problems, and declining leaves nothing outside the sandbox.

    ``create_only`` (Write.create) makes a new file and never replaces one:
    a taken path is refused here, and the payload carries the intent so the
    approval refuses a file saved there while the card was open. SaveFile
    replaces its own deliverable at the same path."""
    from server.security.sensitive_paths import is_sensitive_path

    if is_sensitive_path(dest):
        return f"Error: refusing to save to a sensitive path: {dest}"
    if create_only and os.path.lexists(dest):
        from server.tool_surface import mention

        return f"File already exists: {dest}. Read it, then use {mention('Edit')} to change it."
    staged = stage_file_bytes(data, filename)
    request = {
        "action": "save_to_path",
        "path": dest,
        "filename": filename,
        "staged_path": staged,
        "size": len(data),
    }
    if create_only:
        request["create_only"] = True
    return approval_request(json.dumps(request))


@register_executor("Write.create", read_only=False, concurrent_safe=False)
def _exec_create_file(tool_input, transcript, current_attachments):
    resolved = resolve_write_destination("Write.create", tool_input)
    if isinstance(resolved, str):
        return resolved
    kind, target = resolved
    content = tool_input.get("content", "")

    if kind == "absolute":
        # No workspace connected (or the user named an explicit location):
        # stage the finished content and request the move, never connects
        # a persistent workspace.
        return _stage_and_request_save(
            target, os.path.basename(target), content.encode("utf-8"), create_only=True
        )

    full = target
    path = tool_input.get("path", "")
    if os.path.isdir(full):
        return f"Directory already exists: {path}. You don't need to create directories: they are created automatically when you create files inside them. Proceed to create the files directly."
    if os.path.isfile(full):
        return f"File already exists: {path}. Use Write to modify it."
    payload = json.dumps(
        {
            "action": "Write.create",
            "path": path,
            "content": content,
            "session_id": tool_input.get("__session_id__", ""),
        }
    )
    return approval_request(payload)


@register_executor("SaveFile", read_only=False, concurrent_safe=False)
def _exec_save_file(tool_input, transcript, current_attachments):
    """One-shot 'save this file somewhere', never connects a persistent
    workspace (get_workspace_path() is not even consulted here) and never
    asks the user where to save.

    Destination comes from destination_path when the model resolved one
    from the user's own words, or from suggested_location (Documents or
    Downloads) when they named only that folder. With neither, the file is
    made in the session's own scratch folder (the user's rule: a file with no
    named place stays in the scratch folder, and the reply offers to open it
    or to save it where the user wants). Only a call with no session falls
    back to Documents. Content is decoded and staged immediately; the
    approval then just moves the ready file into place, and a save into the
    scratch folder asks nothing (it is the app's own storage).
    """
    filename = os.path.basename((tool_input.get("filename") or "").strip())
    if not filename:
        return "Error: filename is required."

    destination_path = tool_input.get("destination_path")
    if destination_path:
        raw_dest = os.path.expanduser(str(destination_path))
        if not os.path.isabs(raw_dest):
            return f"Error: destination_path must be an absolute path (got {destination_path!r})."
        dest = os.path.realpath(raw_dest)
    else:
        folder = tool_input.get("suggested_location")
        if folder and folder not in ("Documents", "Downloads"):
            return f"Error: suggested_location must be Documents or Downloads (got {folder!r})."
        scratch = None if folder else scratch_work_root(tool_input.get("__session_id__", ""))
        dest = os.path.join(scratch or os.path.expanduser(f"~/{folder or 'Documents'}"), filename)

    content = tool_input.get("content", "")
    encoding = tool_input.get("content_encoding") or "utf-8"
    if encoding not in ("utf-8", "base64"):
        return f"Error: content_encoding must be 'utf-8' or 'base64' (got {encoding!r})."
    if encoding == "base64":
        try:
            data = base64.b64decode(content, validate=True)
        except Exception as e:
            return f"Error: content is not valid base64: {e}"
    else:
        data = content.encode("utf-8")

    return _stage_and_request_save(dest, filename, data)


@register_executor("DeleteFile", read_only=False, concurrent_safe=False)
def _exec_delete_file(tool_input, transcript, current_attachments):
    ws = get_workspace_path() or scratch_work_root(tool_input.get("__session_id__", ""))
    if not ws:
        return _workspace_prompt_payload("DeleteFile", tool_input)
    session_id = tool_input.pop("__session_id__", "")
    path = tool_input.get("path", "")
    full = os.path.join(ws, path)
    if not ws_path_changeable(full, ws, session_id, bypass_call(tool_input)):
        return outside_roots_error(path, ws, session_id)
    if not os.path.exists(full):
        return f"File not found: {path}"
    try:
        with open(full, errors="replace") as f:
            original = f.read()
    except Exception:
        original = "(binary or unreadable)"
    payload = json.dumps(
        {"action": "DeleteFile", "path": path, "original": original, "session_id": session_id}
    )
    return approval_request(payload)


@register_executor("Bash", read_only=False, concurrent_safe=False)
def _exec_run_command(tool_input, transcript, current_attachments):
    # With no folder connected the command runs in the session's scratch
    # folder, which is then also the only tree a confined run may write.
    ws = get_workspace_path() or scratch_work_root(tool_input.get("__session_id__", ""))
    if not ws:
        return "No workspace connected."
    command = tool_input.get("command", "").strip()
    if not command:
        return "No command provided."
    session_id = tool_input.pop("__session_id__", "")
    run_in_background = bool(tool_input.get("run_in_background", False))
    # A command that reads the content of a credential store goes to the
    # approval gate in every mode, asked for or found by the command check
    # (server/security/secret_reads.py).
    from server.security.command_validator import reads_secret_content

    approved = secret_reads_policy.stamped(tool_input)
    asked = secret_reads_policy.requested(tool_input) or reads_secret_content(command)

    # Read-only commands execute directly, no approval needed.
    if _is_read_only_command(command) and (approved or not asked):
        warning = _validate_command(command, secret_reads=approved)
        if warning:
            return f"Error: {warning}"
        try:
            return run_workspace_command(
                command,
                ws,
                session_id=session_id,
                run_in_background=run_in_background,
                secret_reads=approved,
                wake_on_finish=not tool_input.get("__agent__"),
            ).text
        except Exception as e:
            return f"Error: {e}"

    # Everything else runs through the same path once approved: the session
    # keeps its cwd and owns the task, and run_in_background plus the 30s
    # handoff apply exactly as they do to read-only commands. The payload names
    # the folder the command will run in (the session's tracked cwd, which an
    # earlier `cd` may have moved), so the card shows it and the rm floor
    # resolves a relative delete where it lands.
    from server.cwd_tracker import get_cwd

    request = {
        "action": "Bash",
        "command": command,
        "cwd": get_cwd(session_id, ws) if session_id else ws,
        "session_id": session_id,
        "run_in_background": run_in_background,
    }
    if asked:
        request[secret_reads_policy.SECRET_ACCESS_KEY] = True
    return approval_request(json.dumps(request))


_AUTO_BACKGROUND_SECONDS = 30


@dataclass
class CommandRun:
    """What one Bash execution produced for the model."""

    text: str
    background: bool = False
    returncode: int | None = None
    # A session Stop killed the command before it finished.
    stopped: bool = False


def run_workspace_command(
    command: str,
    ws: str,
    *,
    session_id: str = "",
    run_in_background: bool = False,
    secret_reads: bool = False,
    wake_on_finish: bool = False,
) -> CommandRun:
    """The one execution path for Bash, read-only and approved alike.

    The caller has already validated ``command``. Starts it at once as a
    background task when asked to; otherwise waits up to
    _AUTO_BACKGROUND_SECONDS and, if it is still running then, hands the SAME
    process to a background task (no restart, no kill) and returns its handle
    so the model polls instead of blocking. Blocking: call it off the event
    loop. It runs with no OS sandbox, except in a read-only scope
    (server/sandbox.py), where ``secret_reads`` (a read a person approved)
    lets it read the credential stores. ``wake_on_finish``: a chat turn runs it (not an agent
    or a cron job), so a command that ends up in the background reports back
    to that chat when it finishes (server/tasks/wake.py).
    """
    from server.cwd_tracker import (
        extract_cwd_from_output,
        get_cwd,
        update_cwd,
        wrap_command_for_cwd,
    )
    from server.tasks.handoff import run_with_handoff

    effective_cwd = get_cwd(session_id, ws) if session_id else ws
    redirected = _apply_stdin_redirect(command) if _needs_stdin_redirect(command) else command
    exec_command = wrap_command_for_cwd(redirected)

    if run_in_background:
        text = _start_background_command(
            command,
            exec_command,
            effective_cwd,
            session_id,
            secret_reads=secret_reads,
            wake_on_finish=wake_on_finish,
        )
        return CommandRun(text=text, background=True)

    result = run_with_handoff(
        command,
        exec_command,
        cwd=effective_cwd,
        session_id=session_id,
        timeout=_AUTO_BACKGROUND_SECONDS,
        secret_reads=secret_reads,
        wake_on_finish=wake_on_finish,
    )
    if result.background:
        text = _background_started_message(
            command, result.task_id, result.output_path, reports_back=wake_on_finish
        )
        return CommandRun(text=text, background=True)
    clean_output, new_cwd = extract_cwd_from_output(result.output.strip())
    if session_id and new_cwd and os.path.isdir(new_cwd):
        update_cwd(session_id, new_cwd)
    if clean_output:
        # What curl or wget brought in is outside content; the app's own lines
        # below stay outside the frame.
        output = outside_content.frame_command(command, clean_output, session_id)
    elif result.returncode == 0 and _is_silent_command(command):
        output = "Done."
    else:
        output = "(no output)"
    meaning = _interpret_exit_code(command, result.returncode)
    if meaning:
        output += f"\n(exit code {result.returncode}: {meaning})"
    elif result.returncode not in (0, None):
        # Said for every failure, so the model does not read a failed command
        # as done.
        output += f"\n(exit code {result.returncode})"
    if result.returncode not in (0, None):
        # A read-only scope's run that failed on a write the OS refused.
        from server.sandbox import classify_denial

        hint = classify_denial(output)
        if hint:
            output += "\n" + hint
    if result.returncode not in (0, None):
        note = _moved_cwd_note(effective_cwd, ws)
        if note:
            output += "\n" + note
    if result.task_id:
        output += "\n" + _left_running_message(result.task_id, result.output_path)
    return CommandRun(text=output, returncode=result.returncode, stopped=result.stopped)


def _moved_cwd_note(cwd: str, ws: str) -> str:
    """For a failed run that started away from the workspace folder: where it
    ran. An earlier `cd` moves the session's shell for later commands, while
    the ws_* file tools keep resolving from the workspace folder; a field
    session lost a dozen runs to `cd sub && ...` from inside sub already."""
    try:
        if os.path.realpath(cwd) == os.path.realpath(ws):
            return ""
    except OSError:
        return ""
    return (
        f"[cwd] This ran in {cwd}, where an earlier `cd` left this session's shell, "
        f"not in the workspace folder {ws}. Relative paths in the command resolved "
        "from there."
    )


def _left_running_message(task_id: str, output_path: str | None) -> str:
    return (
        f"[Left running] The command returned, but processes it started in the "
        f"background are still running, tracked as task_id={task_id}. Their output "
        f"keeps going to {output_path}; check them with Job (action status) or Job (action output) "
        f"{{'task_id': '{task_id}'}} and stop them with Job (action stop)."
    )


def _start_background_command(
    command: str,
    exec_command: str,
    cwd: str,
    session_id: str = "",
    *,
    secret_reads: bool = False,
    wake_on_finish: bool = False,
) -> str:
    """Start a command in the background and return a status message.
    Raises RuntimeError when it could not start (a spawn error), so the caller reports an error, not a started task."""
    from server.tasks.shell import start_shell_task

    task_info = start_shell_task(
        command,
        cwd=cwd,
        session_id=session_id,
        exec_command=exec_command,
        secret_reads=secret_reads,
        wake_on_finish=wake_on_finish,
    )
    if task_info.get("status") == "failed":
        raise RuntimeError(task_info.get("error") or "the background command did not start")
    return _background_started_message(
        command, task_info["task_id"], task_info["output_path"], reports_back=wake_on_finish
    )


def _background_started_message(
    command: str, task_id: str, output_path: str, *, reports_back: bool = False
) -> str:
    """What the model is told when a command moves to the background.
    ``reports_back``: its result comes back to this chat on its own
    (server/tasks/wake.py), so there is nothing to poll."""
    head = f"[Background Task Started] task_id={task_id}\nCommand: {command[:200]}\n"
    if reports_back:
        return head + (
            "The command is running in the background. When it finishes, its result "
            "comes back to you in this conversation on its own (a new turn starts if "
            "none is running), so do not poll it or wait for it with sleep: go on with "
            "other work, or end your turn and say what is running. Job (action status) and "
            f"Job (action output) {{'task_id': '{task_id}'}} read it earlier if you need to. "
            f"Raw output file: {output_path}"
        )
    return head + (
        "The command is running in the background. Do other work in the meantime. "
        f"To wait for it, call Job (action wait) {{'task_ids': ['{task_id}']}}: it blocks in "
        "one call until the command ends, so do not poll with sleep or Job (action status). "
        f"Read its output with Job (action output) {{'task_id': '{task_id}'}}. "
        f"Raw output file: {output_path}"
    )


# =============================================================================
# Feature 8: Git Worktree Isolation
# =============================================================================


@register_executor("Worktree.create", read_only=False, concurrent_safe=False)
def _exec_create_worktree(tool_input, transcript, current_attachments):
    ws = get_workspace_path()
    if not ws:
        return "No workspace connected."
    name = tool_input.get("name", "").strip()
    if not name:
        import time

        name = f"worktree-{int(time.time())}"
    # Validate the name before it becomes a filesystem path segment and a git
    # branch component. Without this, values like "../evil" or "a;b" flow into
    # os.path.join(ws, '.worktrees', name) and f'whisper/{name}' (path traversal
    # / branch-name injection). Reuse the same guard enter_worktree uses.
    from server.git.worktree_session import validate_worktree_slug

    try:
        validate_worktree_slug(name)
    except ValueError as e:
        return f"Invalid worktree name: {e}"
    # git decides: a linked worktree (.git is a file) or a folder inside a
    # repository is a repository too.
    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
        cwd=ws,
        timeout=15,
    )
    if probe.returncode != 0 or probe.stdout.strip() != "true":
        reason = probe.stderr.strip()
        return "Workspace is not a git repository" + (f": {reason}" if reason else ".")
    branch = f"whisper/{name}"
    worktree_path = os.path.join(ws, ".worktrees", name)
    try:
        result = subprocess.run(
            ["git", "worktree", "add", "-b", branch, worktree_path],
            capture_output=True,
            text=True,
            cwd=ws,
            timeout=15,
        )
        if result.returncode != 0:
            return f"Failed to create worktree: {result.stderr.strip()}"
        return json.dumps({"created": True, "name": name, "branch": branch, "path": worktree_path})
    except Exception as e:
        return f"Worktree error: {e}"


def _no_such_worktree(name: str) -> str:
    """The error for a name that is no worktree of the tool. It opens with an
    error marker (server/tool_executor.py tool_outcome), so the call does not
    count as one that worked, and it says what the tool can read: a model
    with no shell took the tool for git and gave it branch names."""
    from server.tool_surface import mention

    made = ", ".join(f"'{n}'" for n in worktree_names(get_workspace_path() or "")) or "none"
    return (
        f"Error: no worktree named '{name}'. This tool reads only the worktrees that "
        f"{mention('Worktree.create')} made for this repository ({made}). It is not a git "
        f"command for a branch or a commit: git runs in {mention('Bash')}."
    )


@register_executor("Worktree.diff", read_only=True, concurrent_safe=True)
def _exec_diff_worktree(tool_input, transcript, current_attachments):
    ws = get_workspace_path()
    if not ws:
        return "No workspace connected."
    name = tool_input.get("name", "")
    info = find_worktree(ws, name)
    if not info:
        return _no_such_worktree(name)
    try:
        result = subprocess.run(
            ["git", "diff", f"HEAD...{info['branch']}"],
            capture_output=True,
            text=True,
            cwd=ws,
            timeout=15,
        )
        if result.returncode != 0:
            return f"Diff error: {result.stderr.strip()}"
        diff = result.stdout.strip()
        return diff if diff else "(no changes in worktree)"
    except Exception as e:
        return f"Diff error: {e}"


def _merge_argv(name: str, branch: str) -> list[str]:
    """The merge, as argv, never a shell string. Git ref names permit
    shell-active characters (brace expansion `{a,b}`, `;`, `(`) and quotes, so
    the branch and the name go to git as literal argv elements, the same way
    the sibling worktree ops do. The `-m` message keeps a
    descriptive merge commit."""
    return ["git", "merge", "--no-ff", branch, "-m", f"Merge worktree {name}"]


def _current_branch(ws: str) -> tuple[str | None, str | None]:
    """(branch checked out in ``ws``, error). A detached HEAD reads "HEAD"."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        cwd=ws,
        timeout=15,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return None, f"Cannot read the current branch: {detail}"
    return result.stdout.strip(), None


@register_executor("Worktree.merge", read_only=False, concurrent_safe=False)
def _exec_merge_worktree(tool_input, transcript, current_attachments):
    """Ask to merge a worktree branch into the current branch. The merge runs
    in do_merge_worktree once the permission mode or a person allows it."""
    session_id = tool_input.pop("__session_id__", "")
    ws = get_workspace_path()
    if not ws:
        return "No workspace connected."
    name = tool_input.get("name", "")
    info = find_worktree(ws, name)
    if not info:
        return _no_such_worktree(name)
    target, err = _current_branch(ws)
    if err:
        return f"Error: {err}"
    return approval_request(
        {
            "action": "Worktree.merge",
            "name": name,
            "branch": info["branch"],
            "target": target,
            "session_id": session_id,
        }
    )


def do_merge_worktree(payload: dict) -> tuple[bool, str]:
    """Run an allowed worktree merge. The branch comes from git, not the
    payload, and the merge runs only into the branch the card named."""
    from server.approval.spec import refuse_if_agent

    refusal = refuse_if_agent(payload, what="A worktree merge")
    if refusal:
        return False, refusal.error
    ws = get_workspace_path()
    if not ws:
        return False, "No workspace connected."
    name = payload.get("name", "")
    info = find_worktree(ws, name)
    if not info:
        return False, _no_such_worktree(name)
    branch = info["branch"]
    if branch != payload.get("branch"):
        return False, f"Worktree '{name}' is now on {branch}, not the branch that was approved."
    target, err = _current_branch(ws)
    if err:
        return False, err
    if target != payload.get("target"):
        return (
            False,
            f"The current branch is now {target}, not {payload.get('target')}. Nothing was merged.",
        )
    try:
        result = subprocess.run(
            _merge_argv(name, branch),
            capture_output=True,
            text=True,
            cwd=ws,
            timeout=30,
        )
    except Exception as e:  # noqa: BLE001 (surface any spawn failure)
        return False, f"Merge error: {e}"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        return False, f"Failed to merge worktree: {detail}"
    output = (result.stdout + result.stderr).strip()
    return True, json.dumps(
        {"merged": True, "name": name, "branch": branch, "target": target, "output": output}
    )
