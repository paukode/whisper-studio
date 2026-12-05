"""Read returns a file once and never returns a large file whole.

A field session read one 80 KB file whole many times, and each read was then
resent with every later model call. So: a file over the read limit is not
returned (and not cut) without a range, and a repeat of a read whose result
is still in the conversation returns one sentence. That sentence is only
true while the earlier result is there, so it follows the live message list
(server/file_state.py reads_in_messages): whatever removes the result from
the conversation brings the content back.
"""

from __future__ import annotations

import asyncio
import json
import os

import pytest

from server import file_state
from server.approval.executors import _do_write
from server.chat import compaction
from server.workspace import executors

SID = "read-limits"
SMALL = "".join(f"line {n}\n" for n in range(1, 41))


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr(executors, "get_workspace_path", lambda: str(tmp_path))
    monkeypatch.setattr("server.workspace.get_workspace_path", lambda: str(tmp_path))
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(tmp_path))
    (tmp_path / "notes.txt").write_text(SMALL)
    yield tmp_path
    file_state.clear_session(SID)


def _read(path="notes.txt", **given) -> str:
    return executors._exec_read_file({"path": path, **given, "__session_id__": SID}, [], [])


def _conversation(*reads: tuple[dict, str]) -> list:
    """A turn's messages holding these Read calls and their results."""
    messages = [{"role": "user", "content": "go"}]
    for i, (call, result) in enumerate(reads):
        messages.append(
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": f"r{i}", "name": "Read", "input": call}],
            }
        )
        messages.append(
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": f"r{i}", "content": result}],
            }
        )
    return messages


@pytest.fixture
def in_context():
    """Set which reads the conversation holds, as the turn engine does."""
    tokens = []

    def _set(messages):
        tokens.append(file_state.reads_in_context.set(file_state.reads_in_messages(messages)))

    yield _set
    for token in reversed(tokens):
        file_state.reads_in_context.reset(token)


# ── A large file ────────────────────────────────────────────────────────────


def test_a_file_over_the_token_limit_is_refused_whole_with_a_short_error(ws):
    line = "word " * 30 + "\n"
    (ws / "big.txt").write_text(line * (executors.READ_MAX_CHARS // len(line) + 50))
    assert os.path.getsize(ws / "big.txt") < executors.READ_WHOLE_MAX_BYTES
    out = _read("big.txt")
    assert out.startswith("Error:")
    assert len(out) < 500
    assert "offset" in out and "limit" in out
    assert "word word" not in out  # no part of the file comes with the error


def test_a_file_over_the_byte_limit_is_refused_before_it_is_opened(ws, monkeypatch):
    (ws / "huge.txt").write_text("x" * (executors.READ_WHOLE_MAX_BYTES + 1))

    real_open = open

    def no_open(path, *a, **k):
        if str(path).endswith("huge.txt"):
            raise AssertionError("the file must not be read")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", no_open)
    out = _read("huge.txt")
    assert out.startswith("Error:") and "too large" in out


def test_a_range_of_a_large_file_is_returned(ws):
    (ws / "big.txt").write_text("".join(f"row {n} " + "x" * 200 + "\n" for n in range(3000)))
    out = _read("big.txt", offset=100, limit=5)
    assert [ln.split("\t")[0].strip() for ln in out.splitlines()] == [
        "100",
        "101",
        "102",
        "103",
        "104",
    ]


def test_a_range_over_the_limit_is_refused_too(ws):
    (ws / "big.txt").write_text("".join("y" * 200 + "\n" for _ in range(3000)))
    out = _read("big.txt", offset=2, limit=2900)
    assert out.startswith("Error:") and "smaller range" in out
    assert len(out) < 500


def test_a_file_at_the_limit_is_returned_whole(ws):
    out = _read()
    assert out.splitlines()[0].endswith("line 1")
    assert len(out.splitlines()) == 40


# ── A repeat read ───────────────────────────────────────────────────────────


def test_a_repeat_read_with_its_result_in_the_conversation_gets_one_sentence(ws, in_context):
    first = _read()
    in_context(_conversation(({"path": "notes.txt"}, first)))
    again = _read()
    assert again.startswith(file_state.UNCHANGED_PREFIX)
    assert "\n" not in again and len(again) < 200


def test_a_read_no_conversation_holds_returns_the_content(ws, in_context):
    first = _read()
    assert _read() == first  # no conversation known at all
    in_context([{"role": "user", "content": "a new turn, rebuilt from text"}])
    assert _read() == first


def test_another_range_or_a_changed_file_returns_the_content(ws, in_context):
    first = _read()
    in_context(_conversation(({"path": "notes.txt"}, first)))
    assert _read(offset=5, limit=3).splitlines()[0].endswith("line 5")
    path = ws / "notes.txt"
    path.write_text(SMALL + "one more\n")
    os.utime(path, (1_900_000_000, 1_900_000_000))
    assert _read().splitlines()[-1].endswith("one more")


def test_clearing_old_results_brings_the_content_back(ws, in_context):
    first = _read()
    filler = [({"path": f"other{i}.txt"}, f"    1\tother {i}") for i in range(8)]
    messages = _conversation(({"path": "notes.txt"}, first), *filler)
    cleared = compaction.clear_idle_tool_results(messages, compaction.IDLE_CLEAR_SECONDS)
    assert ("notes.txt", 1, None) in file_state.reads_in_messages(messages)
    assert ("notes.txt", 1, None) not in file_state.reads_in_messages(cleared)
    in_context(cleared)
    assert _read() == first


def test_a_summary_brings_the_content_back(ws, in_context):
    first = _read()
    in_context([{"role": "user", "content": f"{compaction.SUMMARY_HEADER}\nread notes.txt"}])
    assert _read() == first


def test_the_sentence_itself_never_counts_as_a_result_in_the_conversation():
    sentence = f"{file_state.UNCHANGED_PREFIX} of notes.txt in this conversation."
    messages = _conversation(({"path": "notes.txt"}, sentence), ({"path": "gone.txt"}, "Error: x"))
    assert file_state.reads_in_messages(messages) == frozenset()


# ── After an edit or a write ────────────────────────────────────────────────


def _approve(out: str):
    assert out.startswith("[WS_APPROVAL]"), out
    payload = json.loads(out[len("[WS_APPROVAL]") :])
    outcome = asyncio.run(_do_write(payload))
    assert outcome.ok, outcome.error
    return outcome.output, payload


def _edit(old, new, **given):
    return executors._exec_edit_file(
        {"path": "notes.txt", "old_string": old, "new_string": new, **given, "__session_id__": SID},
        [],
        [],
    )


def test_an_edit_answers_with_the_path_and_the_count_and_no_file_text(ws):
    (ws / "notes.txt").write_text("alpha beta\nalpha gamma\nUNTOUCHED_SENTINEL\n")
    output, _ = _approve(_edit("alpha", "omega", replace_all=True))
    assert output.startswith("Edited notes.txt: 2 replacements.")
    assert "UNTOUCHED_SENTINEL" not in output and "omega" not in output
    single, _ = _approve(_edit("omega beta", "delta"))
    assert single.startswith("Edited notes.txt: 1 replacement.")


def test_a_write_answers_with_the_path_and_no_file_text(ws):
    _read()
    out = executors._exec_write_file(
        {"path": "notes.txt", "content": "BODY_SENTINEL\n" * 50, "__session_id__": SID}, [], []
    )
    output, _ = _approve(out)
    assert output.startswith("Wrote notes.txt (")
    assert "BODY_SENTINEL" not in output


def test_after_an_edit_the_session_writes_without_a_new_read_and_reads_get_content(ws, in_context):
    first = _read()
    in_context(_conversation(({"path": "notes.txt"}, first)))
    _approve(_edit("line 3\n", "line three\n"))
    # The write gate is open: the session knew the whole file and made the edit itself.
    assert file_state.check_write_allowed(SID, str(ws / "notes.txt")) == (True, "")
    # A read now returns the file as it is, not a pointer at the old result.
    assert "line three" in _read()
