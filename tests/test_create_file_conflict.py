"""A create never replaces a file (server/approval/executors.py _do_create).

The create tool checks that its path is free when it prepares the request.
The request can then wait: on an approval card, or behind the other calls of
its batch. A file that is saved at that path in the meantime is not the
assistant's to replace: the approved create makes the file only if nothing is
there (one system call, so there is no moment between a check and the write),
reports a conflict otherwise, and leaves the file byte for byte.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from server import file_state
from server.approval import registry
from server.approval.bootstrap import register_defaults
from server.approval.markers import APPROVAL
from server.workspace import executors, paths, rewind

SID = "create-conflict"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setattr(executors, "get_workspace_path", lambda: str(root))
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: str(root))
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(root))
    register_defaults()
    yield root
    file_state.clear_session(SID)


def _prepare(path: str, content: str) -> dict:
    """The request the create tool hands to the approval gate."""
    out = executors._exec_create_file(
        {"path": path, "content": content, "__session_id__": SID}, [], []
    )
    assert out.startswith(APPROVAL), out
    return json.loads(out[len(APPROVAL) :])


def _approve(request: dict, tool_use_id: str = "toolu_create"):
    """Run the request as the gate and the card's Yes run it: through the
    executor registered for its action."""
    spec = registry.get(request["action"])
    payload = spec.build_payload(request)
    payload["__tool_use_id__"] = tool_use_id
    return asyncio.run(spec.executor(payload))


def test_an_approved_create_makes_the_file(ws):
    outcome = _approve(_prepare("notes/plan.md", "first line\n"))
    assert outcome.ok, outcome.error
    assert (ws / "notes" / "plan.md").read_bytes() == b"first line\n"


def test_a_file_saved_while_the_request_waited_is_kept_byte_for_byte(ws):
    request = _prepare("report.txt", "the assistant's draft\n")
    # Another program saves the file while the card is open. Its bytes are
    # not UTF-8 text with LF line ends, so any rewrite would change them.
    theirs = b"the user's own report\r\n\xff\xfe second line\r\n"
    (ws / "report.txt").write_bytes(theirs)

    outcome = _approve(request)

    assert not outcome.ok
    assert "report.txt" in outcome.error
    assert (ws / "report.txt").read_bytes() == theirs
    # Nothing was written, so there is no write to undo.
    assert rewind.find(SID, "toolu_create") is None


def test_the_conflict_tells_the_model_the_file_is_unchanged(ws):
    request = _prepare("config.yaml", "a: 1\n")
    (ws / "config.yaml").write_text("b: 2\n")

    outcome = _approve(request)

    assert not outcome.ok
    assert "already exists" in outcome.error and "not changed" in outcome.error


def test_a_create_after_a_conflict_still_works_at_a_free_path(ws):
    request = _prepare("a.txt", "mine\n")
    (ws / "a.txt").write_text("theirs\n")
    assert not _approve(request).ok

    outcome = _approve(_prepare("b.txt", "mine\n"), "toolu_second")

    assert outcome.ok, outcome.error
    assert (ws / "b.txt").read_text() == "mine\n"
    assert (ws / "a.txt").read_text() == "theirs\n"


def test_a_replace_still_overwrites_a_file(ws):
    """The whole-file write of an existing file is a different action: it
    replaces, as before."""
    (ws / "old.txt").write_text("old\n")
    spec = registry.get("Write.replace")
    outcome = asyncio.run(spec.executor({"path": "old.txt", "content": "new\n", "session_id": SID}))
    assert outcome.ok, outcome.error
    assert (ws / "old.txt").read_text() == "new\n"


# --- the primitive ----------------------------------------------------------


def test_create_new_text_refuses_whatever_is_at_the_path(tmp_path):
    existing = tmp_path / "file.txt"
    existing.write_bytes(b"keep\r\n")
    folder = tmp_path / "folder"
    folder.mkdir()
    dangling = tmp_path / "link"
    os.symlink(tmp_path / "nowhere", dangling)

    for target in (existing, folder, dangling):
        with pytest.raises(FileExistsError):
            paths._create_new_text(str(target), "replacement\n")

    assert existing.read_bytes() == b"keep\r\n"
    assert folder.is_dir()
    # The link was not followed: no file appeared at its target.
    assert not (tmp_path / "nowhere").exists()


def test_create_new_text_gives_the_mode_of_a_plain_new_file(tmp_path):
    plain = tmp_path / "plain.txt"
    plain.write_text("x")
    made = tmp_path / "deep" / "made.txt"

    paths._create_new_text(str(made), "héllo\n")

    assert made.read_bytes() == "héllo\n".encode()
    assert (made.stat().st_mode & 0o777) == (plain.stat().st_mode & 0o777)


def test_create_new_text_leaves_no_file_when_the_write_fails(tmp_path, monkeypatch):
    target = tmp_path / "half.txt"

    def failing_fsync(_fd):
        raise OSError("disk full")

    monkeypatch.setattr(paths.os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="disk full"):
        paths._create_new_text(str(target), "content\n")

    assert not target.exists()
    assert os.listdir(tmp_path) == []


def test_create_new_text_cleanup_keeps_a_replacement_another_save_installed(tmp_path, monkeypatch):
    """The write fails after another program saved its own file at the
    path. The cleanup removes only this call's private file: the other
    program's file stays, byte for byte, and no temporary file is left."""
    target = tmp_path / "shared.txt"
    theirs = b"another save's file\r\n"
    real_replace = os.replace

    def fsync_after_another_save(_fd):
        other = tmp_path / "other.tmp"
        other.write_bytes(theirs)
        real_replace(other, target)
        raise OSError("disk full")

    monkeypatch.setattr(paths.os, "fsync", fsync_after_another_save)
    with pytest.raises(OSError, match="disk full"):
        paths._create_new_text(str(target), "mine\n")

    assert target.read_bytes() == theirs
    assert sorted(os.listdir(tmp_path)) == ["shared.txt"]


def test_create_new_text_never_shows_a_partial_file(tmp_path, monkeypatch):
    """Until the content is complete and on disk, nothing is at the path:
    another program that looks during the write finds the path free."""
    target = tmp_path / "late.txt"
    seen: list[bool] = []
    real_fsync = os.fsync

    def watching_fsync(fd):
        seen.append(os.path.lexists(target))
        real_fsync(fd)

    monkeypatch.setattr(paths.os, "fsync", watching_fsync)
    paths._create_new_text(str(target), "complete\n")

    assert seen == [False]
    assert target.read_bytes() == b"complete\n"
    assert sorted(os.listdir(tmp_path)) == ["late.txt"]


# --- the staged create (a destination outside the workspace) ----------------


def _prepare_outside(dest: str, content: str) -> dict:
    out = executors._exec_create_file(
        {
            "path": os.path.basename(dest),
            "content": content,
            "destination_path": dest,
            "__session_id__": SID,
        },
        [],
        [],
    )
    assert out.startswith(APPROVAL), out
    request = json.loads(out[len(APPROVAL) :])
    assert request["action"] == "save_to_path"
    return request


def test_an_approved_staged_create_makes_the_file(ws, tmp_path):
    dest = tmp_path / "outside" / "notes.txt"
    outcome = _approve(_prepare_outside(str(dest), "outside line\n"))
    assert outcome.ok, outcome.error
    assert dest.read_bytes() == b"outside line\n"
    assert os.listdir(dest.parent) == ["notes.txt"]


def test_a_file_saved_while_the_staged_card_waited_is_kept_byte_for_byte(ws, tmp_path):
    out_dir = tmp_path / "outside"
    out_dir.mkdir()
    dest = out_dir / "report.txt"
    request = _prepare_outside(str(dest), "the assistant's draft\n")
    # Another program saves the file while the card is open.
    theirs = b"the user's own report\r\n\xff\xfe second line\r\n"
    dest.write_bytes(theirs)

    outcome = _approve(request, "toolu_staged")

    assert not outcome.ok
    assert "already exists" in outcome.error and "not changed" in outcome.error
    assert dest.read_bytes() == theirs
    assert os.listdir(out_dir) == ["report.txt"]
    assert rewind.find(SID, "toolu_staged") is None


def test_a_staged_create_refuses_a_path_that_is_taken_when_called(ws, tmp_path):
    dest = tmp_path / "taken.txt"
    dest.write_text("theirs\n")
    out = executors._exec_create_file(
        {
            "path": "taken.txt",
            "content": "mine\n",
            "destination_path": str(dest),
            "__session_id__": SID,
        },
        [],
        [],
    )
    assert not out.startswith(APPROVAL)
    assert "already exists" in out
    assert dest.read_text() == "theirs\n"


def test_save_file_still_replaces_its_own_deliverable(ws, tmp_path):
    """SaveFile writes one deliverable at one path: saving it again replaces
    the file (no second copy under another name). Only a create refuses."""
    dest = tmp_path / "report.txt"
    dest.write_text("first version\n")
    out = executors._exec_save_file(
        {"filename": "report.txt", "content": "second version\n", "destination_path": str(dest)},
        [],
        [],
    )
    assert out.startswith(APPROVAL), out
    outcome = _approve(json.loads(out[len(APPROVAL) :]))
    assert outcome.ok, outcome.error
    assert dest.read_text() == "second version\n"


def test_a_failed_staged_create_keeps_the_file_another_save_installed(ws, tmp_path, monkeypatch):
    out_dir = tmp_path / "outside"
    out_dir.mkdir()
    dest = out_dir / "data.bin"
    request = _prepare_outside(str(dest), "mine\n")
    theirs = b"\x00their bytes\r\n"
    real_replace = os.replace

    def fsync_after_another_save(_fd):
        other = tmp_path / "other.tmp"
        other.write_bytes(theirs)
        real_replace(other, dest)
        raise OSError("disk full")

    monkeypatch.setattr(paths.os, "fsync", fsync_after_another_save)
    outcome = _approve(request, "toolu_failed")

    assert not outcome.ok and "disk full" in outcome.error
    assert dest.read_bytes() == theirs
    assert os.listdir(out_dir) == ["data.bin"]
