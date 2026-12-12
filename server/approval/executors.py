"""Approval executor bodies, the thin async wrappers each ApprovalSpec runs.

Split out of bootstrap.py (which keeps register_defaults and the spec
declarations) so both stay under the repo's per-file line budget. Each function
delegates to the sibling executor/endpoint logic; the frontend never knows which
one runs, it POSTs the card's id to /api/approval/execute.

Bodies that can block for long (commands, git, gh, python, aws, worktrees,
a tree delete, a cross-volume move) run in a worker thread (asyncio.to_thread), so
one session's approved action never freezes the others. Stop reaches only the approved
Bash (_do_command), which runs through the per-session foreground
tracking in server/tasks/handoff.py. The git, gh, Python and AwsCli
actions are deliberately left to finish once approved, bounded by their own
timeouts (a clone 300 s, Python 90 s): killing a commit, merge, checkout,
stash or push midway can leave an index.lock or a half-applied tree behind, so
a Stop pressed while one runs ends the turn and the action reports its outcome.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shlex
import shutil

from .spec import ApprovalOutcome, refuse_if_agent, refuse_if_agent_rm

log = logging.getLogger("whisper-studio")


def _changeable(full: str, ws: str, payload: dict) -> bool:
    """Whether the write or delete this payload carries may change ``full``:
    the workspace and the session's scratch folder, and in bypassPermissions
    anywhere (server.workspace.paths.ws_path_changeable). The action runs
    now, so the app's mode right now decides."""
    from server import workspace
    from server.security.permissions import bypass_now

    return workspace.ws_path_changeable(full, ws, payload.get("session_id"), bypass_now())


def _read_as_handlers_do(full: str) -> str | None:
    """The file as the write handlers read it (text mode, bad bytes
    replaced), or None when it cannot be read."""
    try:
        with open(full, errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _fresh_content(
    payload: dict, full: str, path: str, content: str
) -> tuple[str, dict] | ApprovalOutcome:
    """The content to write and the payload to report from, checked against
    the file as it is right now.

    ``original`` is the text the handler built ``content`` from. When the
    file still holds it, nothing changes. When it changed, an Edit is
    applied again to the current text (two Edits of one file in one reply
    both land); a write that cannot be applied again, or an edit whose old
    text is gone, is refused as a conflict so the model reads the file
    again. A payload with no ``original`` (a write prepared without one)
    is written as it is."""
    from server import workspace
    from server.workspace.executors import EditMismatch, apply_edit

    prepared = payload.get("original")
    if not isinstance(prepared, str):
        return content, payload
    current = _read_as_handlers_do(full) if os.path.isfile(full) else None
    if current == prepared:
        return content, payload
    conflict = (
        f"Error: {path} changed after this write was prepared, so it was not written. "
        "Read the file again and redo the change on its current text."
    )
    if current is None or not payload.get("edit") or not payload.get("old_string"):
        return ApprovalOutcome(ok=False, error=conflict)
    try:
        redone, count, _ = apply_edit(
            current,
            path,
            payload["old_string"],
            payload.get("new_string", ""),
            bool(payload.get("replace_all")),
        )
    except EditMismatch as e:
        return ApprovalOutcome(ok=False, error=f"{conflict} ({str(e).removeprefix('Error: ')})")
    return workspace._normalize_lf(redone), {**payload, "replacements": count}


async def _do_create(payload: dict) -> ApprovalOutcome:
    """Write.create: make the file only if nothing is at its path. The tool
    saw the path free when it prepared the request, but the request can wait
    (on a card, behind other calls), and a file saved there in the meantime
    is not replaced."""
    return await _do_write(payload, create=True)


async def _do_write(payload: dict, *, create: bool = False) -> ApprovalOutcome:
    from server import workspace

    ws = workspace.get_workspace_path() or workspace.scratch_work_root(payload.get("session_id"))
    if not ws:
        return ApprovalOutcome(ok=False, error="No workspace connected")
    path = payload.get("path", "")
    content = workspace._normalize_lf(payload.get("content", ""))
    full = os.path.join(ws, path)
    if not _changeable(full, ws, payload):
        return ApprovalOutcome(ok=False, error="Invalid path")
    # A fact file must hold no secret: memory is read into later sessions.
    from server.memory.memdir import in_any_memory_dir

    if in_any_memory_dir(full):
        from server.memory.secret_scanner import check_and_block

        clean, findings = check_and_block(content)
        if not clean:
            rules = ", ".join(f"{f['label']} (line {f['line']})" for f in findings)
            return ApprovalOutcome(
                ok=False,
                error=(
                    f"The file was not written: its content looks like a secret ({rules}). "
                    "Memory holds no passwords, keys or tokens. Save the fact without the "
                    "secret value."
                ),
            )
    # The write was prepared from the file as the handler read it. Another
    # write in the same reply, a card answered later or an outside program
    # may have changed it since: an edit is applied again to the file as it
    # is now, and a whole-file write is refused, never written over the
    # change (_fresh_content).
    fresh = _fresh_content(payload, full, path, content)
    if isinstance(fresh, ApprovalOutcome):
        return fresh
    content, payload = fresh
    # The file before the write: the undo copy (its exact bytes), and the
    # old side of the diff stats and the stored edit below. Empty for a
    # created file; None for a file that exists but could not be read, whose
    # change is unknown (a read failure must not make an overwrite look like
    # a create) and which gets no undo. Decoded with its line ends as they
    # are on disk, so the write's own move to LF counts in the stats and
    # shows in the diff, as git counts it.
    original: str | None = ""
    before: bytes | None = None
    created = create or not os.path.isfile(full)
    if not created:
        try:
            with open(full, "rb") as f:
                before = f.read()
            original = before.decode("utf-8", errors="replace")
        except Exception:
            original = None
    try:
        if create:
            # Create if absent, as one step: no test of the path comes first.
            workspace._create_new_text(full, content)
        else:
            workspace._atomic_write_text(full, content)
    except Exception as e:
        if create and isinstance(e, FileExistsError) and os.path.lexists(full):
            from server.tool_surface import mention

            return ApprovalOutcome(
                ok=False,
                error=(
                    f"{path} was not created: a file with this path already exists (it "
                    "appeared after this create was prepared). The file was not changed. "
                    f"Read it, then use {mention('Write.replace')} or "
                    f"{mention('Edit')} if you must change it."
                ),
            )
        return ApprovalOutcome(ok=False, error=f"Write failed: {e}")
    from server.workspace.file_links import created_file_link

    link = created_file_link(path, full)
    # What the model reads back: the path and the size of the change, never
    # the content or a diff (the diff dialog reads the stored edit below).
    if payload.get("edit"):
        count = int(payload.get("replacements") or 1)
        done = f"Edited {path}: {count} replacement{'' if count == 1 else 's'}."
    else:
        done = f"Wrote {path} ({len(content)} bytes)."
    output = f"{done} To reference this file for the user, copy this link verbatim: {link}"
    # The undo and redo copies of this one write, in the session's rewind
    # store (server/workspace/rewind.py), and the project's own fix and
    # format of a Python or JS/TS file (server/code_tools/after_write.py),
    # which an assistant write, create or edit lands here for on every
    # approval path (inline, the card's Yes, an unattended agent); one saved
    # to an absolute path lands in _do_save_to_path, which runs the same
    # step. A file in the scratch folder is in no project, so nothing runs
    # on it. What the formatter did goes to the model only.
    #
    # Both run off the event loop, as one step that a cancel of this call (a
    # stopped turn) does not cut in two: the file is already written, so its
    # entry must be recorded, and then match the file the formatter leaves.
    model_note = await asyncio.shield(
        asyncio.to_thread(
            _record_and_format,
            payload,
            workspace.get_workspace_path() or None,
            full,
            path,
            before,
            created,
            original,
        )
    )
    # After a write or a create the session knows the whole file, so its next
    # write of it needs no re-read. Recorded after the formatter, which the app ran itself: the
    # note above shows the model what it changed.
    if payload.get("session_id"):
        from server import file_state

        file_state.record_write(payload["session_id"], full, whole=not payload.get("edit"))
    # The stats are computed once, here, after ruff: against the file as it
    # is on disk now, so a fix or a reformat counts. They ride on the
    # outcome to the inline path's skill_result meta and the card's JSON.
    # The gate and the card stamp the call's tool_use id after
    # build_payload, and the edit is kept under it for the diff dialog; a
    # write with no id (a direct call) records nothing. The write already
    # happened, so a failure here costs the numbers, never the outcome.
    try:
        stats = await asyncio.to_thread(
            _write_stats, original, full, payload.get("__tool_use_id__"), path, created
        )
    except Exception as e:  # noqa: BLE001
        log.warning("write stats for %s failed: %s", path, e)
        stats = None
    return ApprovalOutcome(ok=True, output=output, stats=stats, model_note=model_note)


def _record_and_format(
    payload: dict,
    folder: str | None,
    full: str,
    path: str,
    before: bytes | None,
    created: bool,
    original: str | None,
) -> str | None:
    """Record the rewind entry of a write right after it, run the formatter,
    then take the file as the formatter left it into the entry. Returns the
    formatter's note for the model, or None. A write with no session or no
    tool_use id (a direct call) records nothing. An old file that could not
    be read gets an entry with no copies, so it shows as a change that
    cannot be undone."""
    from server.code_tools import after_write
    from server.workspace import rewind

    entry = None
    tool_use_id = payload.get("__tool_use_id__")
    if tool_use_id:
        try:
            entry = rewind.record_write(
                payload.get("session_id"),
                str(tool_use_id),
                full,
                path,
                before,
                created=created,
                reason=None if original is not None else rewind.NOT_READ,
            )
        except OSError as e:
            log.warning("write %s: no undo copy kept: %s", path, e)
    try:
        if not after_write.handles(path):
            return None
        return after_write.after_write(folder, full) or None
    finally:
        if entry is not None:
            try:
                rewind.update_after(payload["session_id"], entry)
            except OSError as e:
                log.warning(
                    "write %s: the undo copy does not match the formatted file: %s", path, e
                )


def _write_stats(
    original: str | None, full: str, tool_use_id, path: str, created: bool = False
) -> dict | None:
    """The diff stats of the write to ``full`` (server/workspace/edits.py),
    and its stored edit when the call has an id. None when the file cannot
    be read back. ``original`` None means the file before the write could
    not be read: added and removed are unknown and no edit is stored.
    ``created`` says the write made the file (an existing empty file has the
    same empty original)."""
    from server.workspace import edits

    try:
        with open(full, errors="replace", newline="") as f:
            modified = f.read()
    except OSError:
        return None
    stats = edits.diff_stats(original, modified)
    try:
        stats["bytes"] = os.path.getsize(full)
    except OSError:
        pass
    if tool_use_id and original is not None:
        edits.record_edit(
            str(tool_use_id),
            path,
            original,
            modified,
            stats,
            created=created,
            full_path=os.path.normpath(full),
        )
    return stats


async def _do_folder_access(payload: dict) -> ApprovalOutcome:
    """Open a folder OUTSIDE the connected workspace as the workspace.

    The card follows the permission mode every time: nothing is remembered, so
    the next folder outside the workspace asks (or not) by the mode again.
    Refused outright for credential stores and for any folder that holds one,
    no matter what the prompt said: opening ``~`` would expose ``~/.ssh``.

    Never auto-approvable by an unattended agent: giving the app a new
    workspace is exactly the decision that needs a human.
    """
    refusal = refuse_if_agent(payload, what="Opening a new folder")
    if refusal:
        return refusal
    from server.security.sensitive_paths import holds_sensitive_path

    raw = (payload.get("path") or "").strip()
    if not raw:
        return ApprovalOutcome(ok=False, error="No folder path given, nothing to open.")
    real = os.path.realpath(os.path.expanduser(raw))
    if real == "/":
        return ApprovalOutcome(ok=False, error="Refusing to open the filesystem root.")

    # Refuse protected paths BEFORE creating anything, so no directory is ever
    # made inside a credential store.
    if holds_sensitive_path(real):
        return ApprovalOutcome(ok=False, error=f"{real} is protected and can never be opened.")

    # OpenFolder has always been allowed to create the folder it opens, and
    # that is what the user just approved.
    if payload.get("create") and not os.path.isdir(real):
        try:
            os.makedirs(real, exist_ok=True)
        except Exception as e:  # noqa: BLE001
            return ApprovalOutcome(ok=False, error=f"Could not create folder: {e}")
    if not os.path.isdir(real):
        return ApprovalOutcome(ok=False, error=f"'{raw}' does not exist or is not a directory.")

    # Connecting here makes /api/approval/execute's before/after diff fire
    # ws_folder_opened, so the panel switches to the new root.
    from server.workspace.executors import open_folder_now

    return ApprovalOutcome(ok=True, output=open_folder_now(real))


async def _do_delete(payload: dict) -> ApprovalOutcome:
    from server import workspace

    ws = workspace.get_workspace_path() or workspace.scratch_work_root(payload.get("session_id"))
    if not ws:
        return ApprovalOutcome(ok=False, error="No workspace connected")
    path = payload.get("path", "")
    full = os.path.join(ws, path)
    allowed = _changeable(full, ws, payload)
    if not allowed or not os.path.exists(full):
        return ApprovalOutcome(ok=False, error="Path not found")
    try:
        # A large tree (node_modules) takes seconds to remove.
        await asyncio.to_thread(_delete_path, full)
    except Exception as e:
        return ApprovalOutcome(ok=False, error=f"Delete failed: {e}")
    return ApprovalOutcome(ok=True, output=f"Deleted {path}")


def _delete_path(full: str) -> None:
    """Remove the file or the whole tree."""
    if os.path.isfile(full):
        os.remove(full)
    elif os.path.isdir(full):
        shutil.rmtree(full)


async def _do_save_to_path(payload: dict) -> ApprovalOutcome:
    """Move a STAGED, already-built file to a caller-given absolute path.

    The file-saving tools (SaveFile, Write.create without a workspace) build their full content at tool-call time
    and stage it in the app sandbox (server/workspace/paths.py's
    stage_file_bytes); approving here just moves the ready file into place.
    Unlike _do_write above, this does NOT require a connected
    workspace, get_workspace_path() is never consulted.

    Re-validates everything here (not just in the tool executors), this is
    the single hub every approval executes through, and the payload could
    in principle reach it directly via POST /api/approval/execute. In
    particular, staged_path MUST be inside the staging root: without that
    gate a forged payload could 'move' any readable file on disk into a
    user-visible folder."""
    from server.security.sensitive_paths import is_sensitive_path
    from server.workspace.paths import is_staged_path
    from server.workspace.state import record_save_location

    dest = payload.get("path", "")
    if not dest or not os.path.isabs(dest):
        return ApprovalOutcome(ok=False, error="destination path must be an absolute path")
    real_dest = os.path.realpath(dest)
    if is_sensitive_path(real_dest):
        return ApprovalOutcome(ok=False, error="Refusing to write to a sensitive path")

    staged = payload.get("staged_path", "")
    if not staged or not is_staged_path(staged):
        return ApprovalOutcome(ok=False, error="staged_path is not a staged file")
    real_staged = os.path.realpath(staged)
    if not os.path.isfile(real_staged):
        return ApprovalOutcome(
            ok=False,
            error="The staged file no longer exists (staging entries expire after 24h), re-run the tool.",
        )

    size = os.path.getsize(real_staged)
    if payload.get("create_only"):
        # Write.create: the file is made only if nothing is at the path. The
        # path was free when the tool ran, but the card can wait, and a file
        # saved there in the meantime is not replaced (_create_new_file).
        try:
            await asyncio.to_thread(_create_new_from, real_staged, dest)
        except FileExistsError:
            from server.tool_surface import mention

            return ApprovalOutcome(
                ok=False,
                error=(
                    f"{dest} was not created: a file with this path already exists (it "
                    "appeared after this create was prepared). The file was not changed. "
                    f"Read it, then use {mention('Edit')} if you must change it."
                ),
            )
        except Exception as e:
            return ApprovalOutcome(ok=False, error=f"Write failed: {e}")
    else:
        try:
            os.makedirs(os.path.dirname(real_dest), exist_ok=True)
            # A move to another volume copies the bytes.
            await asyncio.to_thread(shutil.move, real_staged, real_dest)
        except Exception as e:
            return ApprovalOutcome(ok=False, error=f"Move failed: {e}")
    # Best-effort cleanup of the now-empty per-file staging subdirectory.
    try:
        os.rmdir(os.path.dirname(real_staged))
    except OSError:
        pass
    record_save_location(os.path.dirname(real_dest))
    from server.workspace.file_links import created_file_link
    from server.workspace.state import REVISION_HINT

    link = created_file_link(os.path.basename(real_dest), real_dest)
    output = (
        f"Saved {os.path.basename(real_dest)} to {real_dest} ({size} bytes). "
        f"To reference this file for the user, copy this link verbatim: {link} "
        f"{REVISION_HINT}"
    )
    # A code file saved here (SaveFile, Write.create with a destination
    # or with no workspace) is the assistant's code like any other: when it
    # lands in a project, the project's tools check it, and fix and format it
    # when the project sets them up. What they did goes to the model only.
    from server.code_tools import after_write

    model_note = None
    if after_write.handles(real_dest):
        from server import workspace

        ws = workspace.get_workspace_path() or None
        model_note = await asyncio.to_thread(after_write.after_write, ws, real_dest) or None
    return ApprovalOutcome(ok=True, output=output, model_note=model_note)


def _create_new_from(staged: str, dest: str) -> None:
    """Copy the staged file to ``dest`` as a create that never replaces
    (server/workspace/paths.py's _create_new_file), then drop the staged
    copy: it is moved, not duplicated."""
    from server.workspace.paths import _create_new_file

    with open(staged, "rb") as src:
        _create_new_file(dest, lambda f: shutil.copyfileobj(src, f))
    try:
        os.remove(staged)
    except OSError as e:
        log.warning("save %s: staged copy %s not removed: %s", dest, staged, e)


async def _do_enter_worktree(payload: dict) -> ApprovalOutcome:
    """Create / resume a worktree for the current chat session and switch in."""
    from server import workspace
    from server.git.worktree_session import enter_worktree, validate_worktree_slug

    ws = workspace.get_workspace_path()
    if not ws:
        return ApprovalOutcome(ok=False, error="No workspace connected")
    slug = (payload.get("name") or "").strip()
    session_id = (payload.get("session_id") or "").strip()
    if not session_id:
        return ApprovalOutcome(ok=False, error="session_id is required")
    try:
        validate_worktree_slug(slug)
    except ValueError as e:
        return ApprovalOutcome(ok=False, error=str(e))
    try:
        # `git worktree add` (up to 30 s, retried once) runs off the loop.
        session = await asyncio.to_thread(enter_worktree, ws, slug, session_id)
    except Exception as e:
        return ApprovalOutcome(ok=False, error=str(e))
    return ApprovalOutcome(
        ok=True,
        output=f"Entered worktree {session.worktree_name} at {session.worktree_path} (branch {session.worktree_branch})",
    )


async def _do_exit_worktree(payload: dict) -> ApprovalOutcome:
    from server.git.worktree_session import exit_worktree

    session_id = (payload.get("session_id") or "").strip()
    if not session_id:
        return ApprovalOutcome(ok=False, error="session_id is required")
    force = bool(payload.get("force"))
    try:
        session = await asyncio.to_thread(exit_worktree, session_id, force=force)
    except Exception as e:
        return ApprovalOutcome(ok=False, error=str(e))
    return ApprovalOutcome(
        ok=True,
        output=f"Exited worktree {session.worktree_name}; cwd restored to {session.original_cwd}",
    )


async def _do_run_tool_script(payload: dict) -> ApprovalOutcome:
    from server.executors.tool_script import do_run_tool_script

    ok, output = await do_run_tool_script(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_terminal_send(payload: dict) -> ApprovalOutcome:
    from server.executors.terminal import do_terminal_send

    ok, output = await do_terminal_send(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_terminal_close(payload: dict) -> ApprovalOutcome:
    from server.executors.terminal import do_terminal_close

    ok, output = await do_terminal_close(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_terminal_run(payload: dict) -> ApprovalOutcome:
    refusal = refuse_if_agent_rm(payload)
    if refusal:
        return refusal
    from server.executors.terminal import do_terminal_run

    ok, output = await do_terminal_run(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_start(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import start_preview_session

    ok, output = await start_preview_session(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_stop(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import stop_preview_session

    ok, output = await stop_preview_session(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_navigate(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import navigate_in_preview

    ok, output = await navigate_in_preview(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_click(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import click_in_preview

    ok, output = await click_in_preview(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_fill(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import fill_in_preview

    ok, output = await fill_in_preview(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_eval(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import eval_in_preview

    ok, output = await eval_in_preview(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_preview_resize(payload: dict) -> ApprovalOutcome:
    from server.preview.manager import resize_preview

    ok, output = await resize_preview(payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


async def _do_merge_worktree(payload: dict) -> ApprovalOutcome:
    from server.workspace.executors import do_merge_worktree

    ok, output = await asyncio.to_thread(do_merge_worktree, payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


def _ws_merge_render(p: dict) -> str:
    from server.workspace.executors import _merge_argv

    return shlex.join(_merge_argv(str(p.get("name", "?")), str(p.get("branch", "?"))))


async def _do_run_python(payload: dict) -> ApprovalOutcome:
    from server.executors.code import do_run_python

    ok, output = await asyncio.to_thread(do_run_python, payload)
    return ApprovalOutcome(ok=ok, output=output if ok else None, error=None if ok else output)


_AWS_EXIT_RE = re.compile(r"\(exit code (-?\d+)\)")


async def _do_aws_cli(payload: dict) -> ApprovalOutcome:
    from server.executors.code import do_aws_cli

    ok, output = await asyncio.to_thread(do_aws_cli, payload)
    # do_aws_cli opens a failed run with its exit status; a refusal before
    # the run (no command, a validator warning, a timeout) has none.
    ran = _AWS_EXIT_RE.match(output) if not ok else None
    return ApprovalOutcome(
        ok=ok,
        output=output if ok else None,
        error=None if ok else output,
        exit_code=0 if ok else (int(ran.group(1)) if ran else None),
    )


async def _do_command(payload: dict) -> ApprovalOutcome:
    """Run an approved workspace command. user_approved is implicit: the user
    (or the session's standing approval) just said yes.

    Executes through the same path as a read-only Bash
    (server.workspace.executors.run_workspace_command): run_in_background
    starts a session-owned background task, and a command still running at the
    foreground budget (a dev server, a long build) is handed off as one instead
    of being killed at a hard timeout. Runs off the event loop so a long command
    never freezes other sessions."""
    refusal = refuse_if_agent_rm(payload)
    if refusal:
        return refusal
    from server import workspace
    from server.workspace.executors import run_workspace_command

    ws = workspace.get_workspace_path() or workspace.scratch_work_root(payload.get("session_id"))
    if not ws:
        return ApprovalOutcome(ok=False, error="No workspace connected")
    command = (payload.get("command") or "").strip()
    if not command:
        return ApprovalOutcome(ok=False, error="No command")
    # Same validation gate as Bash. The gate settled
    # secret_access: it is set only on a card a person approved (server/security/secret_reads.py).
    secret = payload.get("secret_access") is True
    warning = workspace._validate_command(command, secret_reads=secret)
    if warning:
        return ApprovalOutcome(ok=False, error=warning)
    try:
        run = await asyncio.to_thread(
            run_workspace_command,
            command,
            ws,
            session_id=str(payload.get("session_id") or ""),
            run_in_background=bool(payload.get("run_in_background")),
            secret_reads=secret,
            wake_on_finish=not payload.get("__agent__"),
        )
    except Exception as e:
        return ApprovalOutcome(ok=False, error=str(e))
    if run.background:
        return ApprovalOutcome(ok=True, output=run.text)
    if run.stopped:
        return ApprovalOutcome(
            ok=False, output=run.text, error="stopped before it finished", stopped=True
        )
    ok = run.returncode == 0
    return ApprovalOutcome(
        ok=ok,
        output=run.text,
        error=None if ok else f"exit code {run.returncode}",
        exit_code=run.returncode,
    )


# ── MCP executors ──────────────────────────────────────────────────


async def _do_mcp_tool_call(payload: dict) -> ApprovalOutcome:
    """Run an MCP tool call the user just approved. Registered under the
    "mcp" category so server.security.permissions.resolve_static_decision's
    dedicated tier (and the per-server approval_mode/tool_overrides config
    in mcp_servers.json) governs it like any other approval-gated tool."""
    # Only a tool whose tier is not "auto" reaches here (call_tool runs an
    # auto tool directly). The user marked that server/tool as one needing
    # approval, so it is never run unattended with no person to ask.
    refusal = refuse_if_agent(payload, what="Running an MCP tool that needs approval")
    if refusal:
        return refusal
    from server.mcp import mcp_manager

    tool_key = payload.get("tool_key", "")
    arguments = payload.get("arguments") or {}
    if not tool_key:
        return ApprovalOutcome(ok=False, error="tool_key is required")
    session_id = payload.get("session_id")
    output = await mcp_manager.execute_approved_tool_call(
        tool_key,
        arguments,
        session_id=str(session_id) if session_id else None,
        agent=bool(payload.get("__agent__")),
    )
    from server.security.outside_content import unframe

    if isinstance(output, str) and unframe(output).startswith("[MCP Error]"):
        return ApprovalOutcome(ok=False, error=output)
    return ApprovalOutcome(ok=True, output=output)


def _mcp_tool_call_summary(p: dict) -> str:
    return f"MCP: {p.get('server', '?')} → {p.get('tool_name', '?')}"


async def _do_mcp_elicit_respond(payload: dict) -> ApprovalOutcome:
    """Deliver a human's answer to a pending MCP elicitation (an MCP server
    asking for input mid tool-call, see server/mcp.py's
    _build_elicitation_callback). refuse_if_agent is defense in depth here:
    the PRIMARY guard against an unattended subagent auto-answering lives in
    the elicitation callback itself (it declines immediately for a call
    flagged `__agent__`, before any pending record, or approval action,
    ever exists), but this executor is the same generic hub every other
    approval flows through, so it gets the same stamp check as the rest."""
    refusal = refuse_if_agent(payload, what="Answering an MCP elicitation")
    if refusal:
        return refusal
    from server.mcp import mcp_manager

    elicitation_id = (payload.get("elicitation_id") or "").strip()
    response_action = payload.get("response_action", "decline")
    content = payload.get("content")
    if not elicitation_id:
        return ApprovalOutcome(ok=False, error="elicitation_id is required")
    ok = mcp_manager.resolve_elicitation(elicitation_id, response_action, content)
    if not ok:
        return ApprovalOutcome(
            ok=False,
            error="No pending elicitation with that id (it may have already "
            "timed out or been answered).",
        )
    return ApprovalOutcome(ok=True, output=f"Elicitation answered: {response_action}")


def _mcp_elicit_summary(p: dict) -> str:
    return (
        f"MCP elicitation ({p.get('response_action', 'decline')}): {p.get('elicitation_id', '?')}"
    )


# ── Summary builders ──────────────────────────────────────────────────


def _summary_write(p: dict) -> str:
    path = p.get("path", "?")
    if p.get("original") is not None and p.get("content") is not None:
        # Rough +/- count using line difference. The real diff renders
        # client-side; this is just the banner's headline.
        old_lines = len(str(p.get("original") or "").splitlines())
        new_lines = len(str(p.get("content") or "").splitlines())
        delta = new_lines - old_lines
        sign = "+" if delta >= 0 else ""
        return f"Update {path} ({sign}{delta} lines)"
    return f"Write {path}"


def _summary_create(p: dict) -> str:
    return f"Create {p.get('path', '?')}"


def _summary_delete(p: dict) -> str:
    return f"Delete {p.get('path', '?')}"


def _summary_save(p: dict) -> str:
    name = p.get("filename") or os.path.basename(p.get("path", "") or "?")
    return f"Save {name} to {p.get('path', '?')}"


def _summary_command(p: dict) -> str:
    cmd = (p.get("command") or "").strip()
    return cmd if len(cmd) <= 120 else cmd[:117] + "…"
