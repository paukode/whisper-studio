"""Paths with spaces in their names, and files a command put in place.

A reply that marks both ends of a path (backticks, double quotes, a markdown
link, a label and the end of the line) names the whole path, spaces and all
(server/goals/claim_paths.py). A file a command of the turn moved or copied
into a folder is the turn's work although it kept its old times
(server/goals/acts.py names where it landed, server/goals/evidence.py checks
it). A path that is not on disk never holds.
"""

import os
import time

import pytest

from server.goals import claims as c
from server.goals.acts import writes_of
from server.goals.claims import read_claims
from server.goals.evidence import Evidence, check

FOLDER = "~/Downloads/Demo Folder Name"


def _turn(*calls: tuple[str, dict, str]) -> list:
    rows: list = [{"role": "user", "content": "go"}]
    for i, (name, given, result) in enumerate(calls):
        rows.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"t{i}", "name": name, "input": given}],
            }
        )
        rows.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": result}],
            }
        )
    return rows


def _aged(path) -> None:
    then = time.time() - 3600
    os.utime(path, (then, then))


def _targets(text: str) -> list[str]:
    return [x.target.rstrip("/") for x in read_claims(text)]


# ── reading ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "reply",
    [
        f"I moved both files into `{FOLDER}/`.",
        f'I moved both files into "{FOLDER}".',
        f"I moved both files into [the folder](<{FOLDER}/>).",
        f"I moved both files into [the folder]({FOLDER.replace(' ', '%20')}/).",
        f"Moved to: {FOLDER}/",
        f"**Saved in:** {FOLDER}/.",
    ],
)
def test_a_marked_folder_with_spaces_is_read_whole(reply):
    assert _targets(reply) == [FOLDER]


@pytest.mark.parametrize(
    "reply",
    [
        f"Saved at: {FOLDER}/first deck.html",
        f"**Saved at:** {FOLDER}/first deck.html.",
        f"- Output file: {FOLDER}/first deck.html",
        f"Saved to `{FOLDER}/first deck.html`.",
        f"Saved to [first deck](<{FOLDER}/first deck.html>).",
    ],
)
def test_a_document_with_spaces_is_read_whole(reply):
    assert _targets(reply) == [f"{FOLDER}/first deck.html"]


def test_a_marked_code_file_with_spaces_is_read_whole():
    assert _targets("I updated `~/Projects/Demo App/server/app.py`.") == [
        "~/Projects/Demo App/server/app.py"
    ]


def test_a_comma_or_dash_in_a_marked_folder_name_does_not_split_it():
    assert _targets("Created `~/Downloads/Plans, 2026 - draft/` for the files.") == [
        "~/Downloads/Plans, 2026 - draft"
    ]


def test_a_cut_reading_of_a_bare_spaced_folder_is_never_claimed():
    # Written bare, nothing marks where the name ends: no part of it is read.
    assert _targets(f"I moved both files into {FOLDER}/.") == []


@pytest.mark.parametrize(
    "reply, want",
    [
        # Prose after a path is not part of its name.
        ("I moved the notes to ~/Downloads and updated docs/ too.", ["~/Downloads"]),
        ("Note: ~/Downloads is where I saved summary.pdf", None),
        ("I ran `~/bin/tool --all` and updated `~/bin/tool`.", ["~/bin/tool"]),
        ("Saved to `~/a.md and ~/b.md`.", ["~/a.md", "~/b.md"]),
    ],
)
def test_prose_and_commands_are_not_swallowed_into_a_path(reply, want):
    got = _targets(reply)
    assert all(" " not in t for t in got)
    if want is not None:
        assert got == want


# ── where a command's files land ─────────────────────────────────────────


def test_a_move_into_a_folder_names_each_file_it_lands():
    command = 'mkdir -p "out dir" && mv a.html "sub dir/b.html" "out dir/"'
    writes = [os.path.normpath(p) for p in writes_of("ws_run_command", {"command": command})]
    assert "out dir/a.html" in writes and "out dir/b.html" in writes


def test_a_quoted_or_escaped_redirect_target_keeps_its_spaces():
    for command in ('echo hi > "out dir/a.txt"', "echo hi > out\\ dir/a.txt"):
        assert writes_of("ws_run_command", {"command": command}) == ["out dir/a.txt"]


# ── evidence ─────────────────────────────────────────────────────────────


def _moved(tmp_path, command: str, result: str = "done\n(exit code 0)"):
    """Two old files in a folder with spaces, as a move leaves them, and the
    evidence of a turn that began after their times and ran ``command``."""
    dest = tmp_path / "Demo Folder Name"
    dest.mkdir()
    files = [dest / "first deck.html", dest / "second deck.html"]
    for f in files:
        f.write_text("<p>x</p>")
        _aged(f)
    _aged(dest)
    ev = Evidence.of(
        _turn(("ws_run_command", {"command": command.format(dest=dest)}, result)),
        started_at=time.time() - 5,
    )
    return dest, files, ev


def test_files_a_command_moved_into_a_spaced_folder_are_delivered(tmp_path):
    dest, files, ev = _moved(
        tmp_path, 'mkdir -p "{dest}" && mv "first deck.html" "second deck.html" "{dest}/"'
    )
    reply = (
        f"I moved both files into `{dest}/`:\n- `{files[0]}`\n- `{files[1]}`\n\n"
        f"Saved at: {files[0]}"
    )
    found = read_claims(reply)
    assert {x.target.rstrip("/") for x in found} == {str(dest), *map(str, files)}
    assert all(check(x, ev).ok for x in found)
    # Said outright to be this turn's work, each still holds.
    assert all(check(c.Claim(c.FILE, str(f), made=True), ev).ok for f in files)


@pytest.mark.parametrize(
    "command",
    [
        'cd "{dest}/.." && mv *.html "Demo Folder Name/"',
        'for f in one two; do cp -p "$f" "{dest}/"; done',
        'mv -t "{dest}" "first deck.html" "second deck.html"',
    ],
)
def test_a_pattern_a_loop_or_a_target_flag_credits_the_files_in_that_folder(tmp_path, command):
    _dest, files, ev = _moved(tmp_path, command)
    assert all(check(c.Claim(c.FILE, str(f), made=True), ev).ok for f in files)


def test_a_command_credits_only_what_it_put_there(tmp_path):
    dest, files, ev = _moved(tmp_path, 'mv "first deck.html" "{dest}/"')
    assert check(c.Claim(c.FILE, str(files[0]), made=True), ev).ok
    # The other file was there before and no call named it.
    other = check(c.Claim(c.FILE, str(files[1]), made=True), ev)
    assert not other.ok and "was not written in this turn" in other.note


def test_a_pattern_fits_names_in_its_own_folder_only(tmp_path):
    dest, _files, ev = _moved(tmp_path, 'mv *.html "{dest}/"')
    below = dest / "older"
    below.mkdir()
    deep = below / "third deck.html"
    deep.write_text("<p>x</p>")
    _aged(deep)
    notes = dest / "notes.txt"
    notes.write_text("x")
    _aged(notes)
    for path in (deep, notes):
        verdict = check(c.Claim(c.FILE, str(path), made=True), ev)
        assert not verdict.ok and "was not written in this turn" in verdict.note


def test_a_move_that_failed_or_never_ran_credits_nothing(tmp_path):
    command = 'mv "first deck.html" "second deck.html" "{dest}/"'
    _dest, files, failed = _moved(tmp_path, command, "mv: rename failed\n(exit code 1)")
    assert not any(check(c.Claim(c.FILE, str(f), made=True), failed).ok for f in files)
    none = Evidence.of(_turn(), started_at=time.time() - 5)
    assert not any(check(c.Claim(c.FILE, str(f), made=True), none).ok for f in files)


def test_a_path_that_does_not_exist_never_holds(tmp_path):
    dest, _files, ev = _moved(
        tmp_path, 'mv "first deck.html" "second deck.html" "third deck.html" "{dest}/"'
    )
    missing = check(c.Claim(c.FILE, str(dest / "third deck.html"), made=True), ev)
    assert not missing.ok and "does not exist" in missing.note
    cut = check(c.Claim(c.FOLDER, str(tmp_path / "Demo"), made=True), ev)
    assert not cut.ok and "does not exist" in cut.note
