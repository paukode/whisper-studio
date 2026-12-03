"""The save_to_path approval: a staged file moves to the place the user
approved, and the outcome tells the model where the next revision goes."""

import asyncio

from server.approval.bootstrap import _do_save_to_path
from server.workspace.paths import stage_file_bytes
from server.workspace.state import REVISION_HINT


def test_a_staged_file_moves_into_place_on_approval(tmp_path):
    data = b"bytes of a file made in the scratch folder"
    staged = stage_file_bytes(data, "notes.docx")
    dest = str(tmp_path / "notes.docx")
    outcome = asyncio.run(
        _do_save_to_path({"path": dest, "filename": "notes.docx", "staged_path": staged})
    )
    assert outcome.ok, outcome.error
    assert (tmp_path / "notes.docx").read_bytes() == data
    assert REVISION_HINT in outcome.output
