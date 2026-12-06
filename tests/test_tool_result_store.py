"""The size of a tool result is decided once, where it enters the history
(server/chat/result_store.py): over its cap it is saved to a file of the
session and the model receives the size, the path and a preview.
"""

import asyncio
import json
import os

import pytest

import server.executors.content  # noqa: F401 - registers the prompt executors
import server.skills as skills_mod
import server.workspace  # noqa: F401 - registers the workspace executors
from server.chat import result_store
from server.skills import ModelPrompt
from server.tool_executor import process_tool_results

SID = "session-demo"


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path))


def _saved_path(block: str) -> str:
    """The file a saved result's block names."""
    start = block.index("saved to ") + len("saved to ")
    return block[start : block.index(".txt", start) + len(".txt")]


# ── One result ──────────────────────────────────────────────────────────────


def test_a_result_within_its_cap_is_not_changed(tmp_path):
    text = "x" * result_store.cap_for("some_tool")
    assert result_store.cap_result(SID, "t1", "some_tool", text) is text
    assert os.listdir(result_store.session_folder(SID)) == []


def test_a_result_over_its_cap_is_saved_whole_and_replaced_by_a_short_block():
    text = "line of output\n" * 5000
    assert len(text) > result_store.cap_for("some_tool")
    block = result_store.cap_result(SID, "t2", "some_tool", text)
    assert block.startswith(result_store.SAVED_PREFIX)
    assert f"{len(text):,} characters" in block
    assert len(block) < result_store.PREVIEW_CHARS + 1000
    path = _saved_path(block)
    assert os.path.isabs(path)
    assert os.path.dirname(path) == result_store.session_folder(SID)
    with open(path, encoding="utf-8") as f:
        assert f.read() == text


def test_the_block_is_the_same_on_every_call_and_never_saved_again():
    text = "y" * (result_store.DEFAULT_CAP + 1)
    first = result_store.cap_result(SID, "t3", "some_tool", text)
    assert result_store.cap_result(SID, "t3", "some_tool", text) == first
    assert result_store.cap_result(SID, "t3", "some_tool", first) is first
    assert os.listdir(result_store.session_folder(SID)) == ["t3.txt"]


def test_an_existing_file_with_another_text_is_never_overwritten():
    one = "a" * (result_store.DEFAULT_CAP + 1)
    two = "b" * (result_store.DEFAULT_CAP + 1)
    first = _saved_path(result_store.cap_result(SID, "t4", "some_tool", one))
    second = _saved_path(result_store.cap_result(SID, "t4", "some_tool", two))
    assert first != second
    with open(first, encoding="utf-8") as f:
        assert f.read() == one
    with open(second, encoding="utf-8") as f:
        assert f.read() == two


def test_the_preview_ends_at_a_line_end_in_its_second_half():
    lines = "".join(f"row {i:04d} of the listing\n" for i in range(4000))
    block = result_store.cap_result(SID, "t5", "some_tool", lines)
    preview = block.split("characters):\n", 1)[1]
    assert lines.startswith(preview)
    assert result_store.PREVIEW_CHARS // 2 <= len(preview) <= result_store.PREVIEW_CHARS
    assert lines[len(preview)] == "\n"
    # No line end in the second half: the preview is the plain cut.
    flat = "z" * (result_store.DEFAULT_CAP + 1)
    flat_preview = result_store.cap_result(SID, "t6", "some_tool", flat).split("):\n", 1)[1]
    assert flat_preview == flat[: result_store.PREVIEW_CHARS]


def test_command_runners_and_searches_have_smaller_caps_than_other_tools():
    assert result_store.cap_for("Grep") < result_store.cap_for("Bash")
    assert result_store.cap_for("Bash") < result_store.cap_for("some_tool")
    for name in ("Terminal.run", "Python"):
        assert result_store.cap_for(name) == result_store.cap_for("Bash")
    assert result_store.cap_for("Glob") == result_store.cap_for("Grep")
    text = "m" * (result_store.cap_for("Bash") + 1)
    assert result_store.cap_result(SID, "t7", "some_tool", text) is text
    assert result_store.cap_result(SID, "t7", "Bash", text) != text


def test_a_tool_may_declare_its_own_cap(monkeypatch):
    from server.executors import EXECUTOR_META

    monkeypatch.setitem(EXECUTOR_META, "small_tool", {"result_cap": 100})
    monkeypatch.setitem(EXECUTOR_META, "free_tool", {"result_cap": result_store.UNCAPPED})
    text = "q" * 5000
    assert result_store.cap_result(SID, "t8", "small_tool", text).startswith(
        result_store.SAVED_PREFIX
    )
    huge = "q" * (result_store.ROUND_CAP * 2)
    assert result_store.cap_result(SID, "t9", "free_tool", huge) is huge


def test_the_file_read_tool_is_exempt():
    huge = "r" * (result_store.DEFAULT_CAP * 3)
    assert result_store.cap_result(SID, "t10", "Read", huge) is huge


def test_a_failed_command_keeps_its_exit_status_after_the_preview():
    out = ("noise\n" * 20000) + "last line\n(exit code 2)\n[cwd] ran in /demo"
    block = result_store.cap_result(SID, "t11", "Bash", out)
    assert block.endswith("\n(exit code 2)\n[cwd] ran in /demo")
    # Another tool's text that merely mentions an exit code keeps no tail.
    other = result_store.cap_result(SID, "t12", "some_tool", out + ("x" * 30000))
    assert "(exit code 2)" not in other


def test_a_result_that_cannot_be_saved_is_still_cut(monkeypatch):
    def refuse(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(result_store, "_save", refuse)
    text = "s" * (result_store.DEFAULT_CAP + 1)
    block = result_store.cap_result(SID, "t13", "some_tool", text)
    assert "could not be saved" in block
    assert len(block) < len(text)


def test_ids_from_a_request_cannot_leave_the_session_folder(tmp_path):
    text = "t" * (result_store.DEFAULT_CAP + 1)
    block = result_store.cap_result("../../outside", "../../../etc/x", "some_tool", text)
    path = os.path.realpath(_saved_path(block))
    root = os.path.realpath(os.path.join(str(tmp_path), "sessions"))
    assert path.startswith(root + os.sep)


# ── One round ───────────────────────────────────────────────────────────────


def _blocks(sizes: dict[str, int]) -> list[dict]:
    return [
        {"type": "tool_result", "tool_use_id": tid, "content": tid[-1] * size}
        for tid, size in sizes.items()
    ]


def test_a_round_over_its_cap_saves_the_largest_results_first():
    each = result_store.DEFAULT_CAP - 1000
    count = result_store.ROUND_CAP // each + 1
    sizes = {f"r{i}": each - i for i in range(count)}
    blocks = _blocks(sizes)
    names = dict.fromkeys(sizes, "some_tool")
    saved = result_store.cap_round(SID, blocks, names)
    assert saved == {"r0"}  # the largest alone brings the round under
    total = sum(len(b["content"]) for b in blocks)
    assert total <= result_store.ROUND_CAP
    assert blocks[0]["content"].startswith(result_store.SAVED_PREFIX)
    assert all(not b["content"].startswith(result_store.SAVED_PREFIX) for b in blocks[1:])


def test_a_round_within_its_cap_is_not_changed():
    blocks = _blocks({"a1": 1000, "a2": 2000})
    before = json.dumps(blocks)
    assert result_store.cap_round(SID, blocks, {"a1": "some_tool", "a2": "some_tool"}) == set()
    assert json.dumps(blocks) == before


def test_the_round_cap_never_saves_a_picture_or_an_exempt_result():
    picture = {
        "type": "tool_result",
        "tool_use_id": "p1",
        "content": [{"type": "image", "source": {"type": "base64", "data": "A" * 10}}],
    }
    read = {
        "type": "tool_result",
        "tool_use_id": "f1",
        "content": "f" * (result_store.ROUND_CAP + 10),
    }
    blocks = [picture, read]
    before = json.dumps(blocks)
    saved = result_store.cap_round(SID, blocks, {"p1": "Browser.screenshot", "f1": "Read"})
    assert saved == set()
    assert json.dumps(blocks) == before


# ── Through the safety gate ─────────────────────────────────────────────────


class _State:
    """Mimics the tool-state shape process_tool_results consumes."""

    def __init__(self, tool_id, tool_name, output, model_prompt=False):
        self.tool_id = tool_id
        self.tool_name = tool_name
        self.output = output
        self.side_effects = []
        self.status = "pending"
        # The kind the gate read when the call returned (ToolState.model_prompt).
        self.model_prompt = model_prompt


def _run(states):
    return asyncio.run(
        process_tool_results(
            states,
            session_approvals={},
            config={},
            model_id="test-model",
            recent_messages=[],
            session_id=SID,
        )
    )


def _frames(sse_events):
    frames = [json.loads(e) for e in sse_events]
    return {f["tool_use_id"]: f for f in frames if "skill_result" in f}


def test_the_gate_caps_a_data_result_and_its_row_says_so():
    payload = "HEAD" + ("x" * (result_store.SHELL_CAP + 5000))
    tool_results, sse_events, _, _ = _run([_State("g1", "Bash", payload)])
    content = tool_results[0]["content"]
    assert content.startswith(result_store.SAVED_PREFIX)
    with open(_saved_path(content), encoding="utf-8") as f:
        assert f.read() == payload
    meta = _frames(sse_events)["g1"]["meta"]
    assert meta["truncated"] is True
    assert meta["output_chars"] == len(content)
    # No frame of its own for the cap: the row's meta carries it.
    assert not any("tool_result_truncated" in e for e in sse_events)


def test_the_gate_applies_the_round_cap_and_refreshes_the_rows():
    each = result_store.DEFAULT_CAP - 1000
    count = result_store.ROUND_CAP // each + 1
    states = [_State(f"g{i}", "some_tool", str(i % 10) * (each - i)) for i in range(count)]
    tool_results, sse_events, _, _ = _run(states)
    sent = {r["tool_use_id"]: r["content"] for r in tool_results}
    assert sum(len(c) for c in sent.values()) <= result_store.ROUND_CAP
    frames = _frames(sse_events)
    for tool_id, content in sent.items():
        saved = content.startswith(result_store.SAVED_PREFIX)
        assert frames[tool_id]["meta"]["truncated"] is saved
        assert frames[tool_id]["meta"]["output_chars"] == len(content)
    assert sent["g0"].startswith(result_store.SAVED_PREFIX)


@pytest.fixture
def prompt_skill(monkeypatch):
    """Register a synthetic executorless (prompt) skill in SKILLS."""
    name = "fake_prompt_skill"
    monkeypatch.setitem(skills_mod.SKILLS, name, {"name": name, "body": "x", "executor": ""})
    return name


def test_the_producer_sets_the_kind_of_a_result(prompt_skill, monkeypatch):
    # A skill's instructions and the text of a prompt executor are model
    # prompts. A data result, an error and an unknown tool are plain text.
    talk = "Mara: the Northwind exporter ships on Friday."
    assert isinstance(skills_mod.execute_tool(prompt_skill, {"input": "do it"}), ModelPrompt)
    assert isinstance(
        skills_mod.execute_tool("SummarizeTranscript", {"style": "brief"}, talk), ModelPrompt
    )
    monkeypatch.setitem(
        skills_mod.SKILLS,
        "wrapped_summary",
        {"name": "wrapped_summary", "body": "x", "executor": "SummarizeTranscript"},
    )
    assert isinstance(
        skills_mod.execute_tool("wrapped_summary", {"style": "brief"}, talk), ModelPrompt
    )
    assert not isinstance(skills_mod.execute_tool("Glob", {"pattern": "*.none"}), ModelPrompt)
    # A request to the app from a prompt executor stays a request.
    from server.approval.markers import APPROVAL, approval_request, is_app_request
    from server.executors import EXECUTOR_META, EXECUTORS

    monkeypatch.setitem(EXECUTORS, "AsksFirst", lambda *_: approval_request({"action": "Bash"}))
    monkeypatch.setitem(EXECUTOR_META, "AsksFirst", {"emits_prompt": True})
    assert is_app_request(skills_mod.execute_tool("AsksFirst", {}), APPROVAL)
    monkeypatch.setitem(
        skills_mod.SKILLS,
        "lost_executor",
        {"name": "lost_executor", "body": "x", "executor": "NoSuchExecutor"},
    )
    assert not isinstance(skills_mod.execute_tool("lost_executor", {}), ModelPrompt)
    assert not isinstance(skills_mod.execute_tool("definitely_unknown_tool", {}), ModelPrompt)


def test_a_model_prompt_is_never_cut(prompt_skill):
    # The instructions sit at the tail of the payload and must reach the model.
    payload = ("transcript line. " * 20000) + "\n\nSKILL INSTRUCTIONS:\nSENTINEL_INSTRUCTIONS"
    assert len(payload) > result_store.ROUND_CAP
    # The name of the call does not count: the skill's own name, Skill, and
    # a prompt executor all keep the whole text.
    for tool_id, tool_name in (
        ("s1", prompt_skill),
        ("s2", "Skill.run"),
        ("s3", "AnalyzeDocument"),
    ):
        tool_results, _, _, _ = _run([_State(tool_id, tool_name, payload, model_prompt=True)])
        assert tool_results[0]["content"] == payload


def test_a_data_result_is_cut_whatever_tool_name_it_has(prompt_skill):
    # The report of a skill that ran in an agent is data, also when the call
    # used the skill's own name.
    payload = "report line\n" * 10000
    assert len(payload) > result_store.DEFAULT_CAP
    for tool_id, tool_name in (("d1", prompt_skill), ("d2", "Skill.run")):
        tool_results, _, _, _ = _run([_State(tool_id, tool_name, payload)])
        assert tool_results[0]["content"].startswith(result_store.SAVED_PREFIX)


def test_the_round_cap_keeps_a_model_prompt_whole():
    prompt = ("transcript line. " * 12000) + "\n\nSKILL INSTRUCTIONS:\nSENTINEL_INSTRUCTIONS"
    data = "d" * (result_store.DEFAULT_CAP - 10)
    assert len(prompt) + len(data) > result_store.ROUND_CAP
    tool_results, _, _, _ = _run(
        [
            _State("p1", "Skill.run", prompt, model_prompt=True),
            _State("d1", "some_tool", data),
        ]
    )
    sent = {r["tool_use_id"]: r["content"] for r in tool_results}
    assert sent["p1"] == prompt
    assert sent["d1"].startswith(result_store.SAVED_PREFIX)


# ── A card's answer ─────────────────────────────────────────────────────────


def test_an_approved_actions_output_is_capped_when_the_turn_continues():
    big = "o" * (result_store.SHELL_CAP + 1)
    messages = [
        {"role": "user", "content": "run it"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "c1", "name": "Bash", "input": {}},
                {"type": "tool_use", "id": "c2", "name": "Bash", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "c1", "content": big},
                {"type": "tool_result", "tool_use_id": "c2", "content": "Done."},
            ],
        },
    ]
    result_store.cap_answers(SID, messages, {"c1"})
    first, second = messages[-1]["content"]
    assert first["content"].startswith(result_store.SAVED_PREFIX)
    assert second["content"] == "Done."


def test_a_continuation_leaves_the_results_the_gate_already_decided():
    # A skill's instructions ran in the same round as the call that paused
    # for a card. The gate kept them whole. The card's answer arrives: only
    # the answer is measured, alone and against the round cap.
    instructions = ("meeting line. " * 16000) + "\n\nSKILL INSTRUCTIONS:\nSENTINEL"
    answer = "o" * (result_store.SHELL_CAP - 10)
    assert len(instructions) + len(answer) > result_store.ROUND_CAP
    messages = [
        {"role": "user", "content": "run both"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "skill", "name": "Skill", "input": {}},
                {"type": "tool_use", "id": "card", "name": "Bash", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "skill", "content": instructions},
                {"type": "tool_result", "tool_use_id": "card", "content": answer},
            ],
        },
    ]
    result_store.cap_answers(SID, messages, {"card"})
    kept, answered = messages[-1]["content"]
    assert kept["content"] == instructions
    assert answered["content"].startswith(result_store.SAVED_PREFIX)
