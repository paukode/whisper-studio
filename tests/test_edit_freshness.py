"""An approved write checks the file it changes right before it writes.

The Edit handler builds the new file from the text it read. The write runs
later: after every call of the reply was handled, or when the user answers
the card. Two Edits of one file in one reply used to read the same text, so
the second write replaced the first edit with the old text. These tests run
real turns and real writes on real files: the model is the scripted Bedrock
stream of tests/golden_harness.py, everything after it is the app's own path
(the route, the loop, the tool gate, the approval executor, the disk).
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest

from server import file_state
from server.approval.executors import _do_write
from server.security import permissions
from server.workspace import executors
from tests.golden_harness import (
    FakeBedrockClient,
    msg_end,
    msg_start,
    run_chat_turn,
    text_block,
    tool_use_block,
)

NOTES = (
    "# Release checklist\n"
    "\n"
    "- Update the changelog\n"
    "- Tag the release\n"
    "- Tell the team in the channel\n"
)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    """A connected workspace folder with one real file, in Accept edits mode.
    The approval specs are registered as the app does at startup."""
    from server.approval.bootstrap import register_defaults

    register_defaults()
    monkeypatch.setattr(executors, "get_workspace_path", lambda: str(tmp_path))
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: str(tmp_path))
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(tmp_path))
    monkeypatch.setattr(permissions, "PERMISSIONS_PATH", str(tmp_path / ".perm" / "p.json"))
    permissions.save_mode(permissions.MODE_ACCEPT_EDITS)
    (tmp_path / "notes.md").write_text(NOTES)
    return tmp_path


def _sent_results(fake: FakeBedrockClient) -> list[str]:
    """The tool_result text blocks of the last request the model received."""
    out = []
    for m in fake.requests[-1]["messages"]:
        if m["role"] != "user" or not isinstance(m["content"], list):
            continue
        for b in m["content"]:
            if b.get("type") == "tool_result":
                c = b["content"]
                out.append(c if isinstance(c, str) else "".join(x.get("text", "") for x in c))
    return out


def test_two_edits_of_one_file_in_one_reply_both_land(ws, monkeypatch):
    fake = FakeBedrockClient(
        [
            [
                msg_start(),
                *tool_use_block(
                    "e1",
                    "Edit",
                    {
                        "path": "notes.md",
                        "old_string": "- Update the changelog",
                        "new_string": "- Update the changelog for 2.18",
                    },
                    index=0,
                ),
                *tool_use_block(
                    "e2",
                    "Edit",
                    {
                        "path": "notes.md",
                        "old_string": "- Tell the team in the channel",
                        "new_string": "- Tell the team in #releases",
                    },
                    index=1,
                ),
                *msg_end("tool_use"),
            ],
            [msg_start(), *text_block("Both lines are updated."), *msg_end()],
        ]
    )
    run_chat_turn(monkeypatch, fake, {"session_id": f"fresh-{uuid.uuid4().hex[:8]}"})

    text = (ws / "notes.md").read_text()
    assert "- Update the changelog for 2.18\n" in text
    assert "- Tell the team in #releases\n" in text
    assert "- Tag the release\n" in text
    # The model reads each write as the edit it was, not as a whole-file write.
    sent = _sent_results(fake)
    assert len(sent) == 2
    for result in sent:
        assert result.startswith("Edited notes.md: 1 replacement."), result


def _prepared_edit(old: str, new: str, sid: str = "fresh-direct") -> dict:
    out = executors._exec_edit_file(
        {"path": "notes.md", "old_string": old, "new_string": new, "__session_id__": sid}, [], []
    )
    assert out.startswith("[WS_APPROVAL]"), out
    return json.loads(out[len("[WS_APPROVAL]") :])


def _gate_payload(prepared: dict) -> dict:
    """The payload the approval gate hands the executor: only the fields the
    Edit spec lists (server/approval/bootstrap.py), as on the real path."""
    from server.approval import registry

    return registry.get("Edit").build_payload(prepared)


def test_an_edit_answered_after_an_outside_change_applies_to_the_current_text(ws):
    payload = _gate_payload(_prepared_edit("- Tag the release", "- Tag the release as v2.18"))
    # The user edits the file in their editor before answering the card.
    (ws / "notes.md").write_text(NOTES.replace("# Release checklist", "# Release checklist (Q4)"))

    outcome = asyncio.run(_do_write(payload))

    assert outcome.ok, outcome.error
    text = (ws / "notes.md").read_text()
    assert text.startswith("# Release checklist (Q4)\n")
    assert "- Tag the release as v2.18\n" in text


def test_an_edit_whose_text_is_gone_is_refused_and_writes_nothing(ws):
    payload = _gate_payload(_prepared_edit("- Tag the release", "- Tag the release as v2.18"))
    changed = NOTES.replace("- Tag the release\n", "- Push the tag\n")
    (ws / "notes.md").write_text(changed)

    outcome = asyncio.run(_do_write(payload))

    assert not outcome.ok
    assert "changed after this write was prepared" in outcome.error
    assert (ws / "notes.md").read_text() == changed


def test_a_whole_file_write_over_an_outside_change_is_refused(ws):
    sid = "fresh-write"
    read = executors._exec_read_file({"path": "notes.md", "__session_id__": sid}, [], [])
    assert "Release checklist" in read
    out = executors._exec_write_file(
        {"path": "notes.md", "content": "# New list\n", "__session_id__": sid}, [], []
    )
    assert out.startswith("[WS_APPROVAL]"), out
    from server.approval import registry

    payload = registry.get("Write.replace").build_payload(json.loads(out[len("[WS_APPROVAL]") :]))
    changed = NOTES + "- Close the milestone\n"
    (ws / "notes.md").write_text(changed)

    outcome = asyncio.run(_do_write(payload))

    assert not outcome.ok
    assert "Read the file again" in outcome.error
    assert (ws / "notes.md").read_text() == changed
    file_state.clear_session(sid)


def test_an_approved_edit_does_not_count_as_reading_the_whole_file(ws):
    sid = "fresh-readstate"
    payload = _gate_payload(_prepared_edit("- Tag the release", "- Tag v2.18", sid=sid))
    outcome = asyncio.run(_do_write(payload))
    assert outcome.ok, outcome.error
    assert outcome.output.startswith("Edited notes.md: 1 replacement.")

    # The session saw two lines of the file, not all of it: a whole-file
    # write still needs a read first.
    out = executors._exec_write_file(
        {"path": "notes.md", "content": "# Gone\n", "__session_id__": sid}, [], []
    )
    assert out.startswith("Error:"), out
    file_state.clear_session(sid)
