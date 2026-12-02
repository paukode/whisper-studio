"""Data that changes from turn to turn is sent in the turn's message.

The system prompt is the front of every request. Memory, git status and the
task list change between turns, so they are kept out of it."""

from copy import deepcopy

from server.chat.turn_state import OPENING, inject_turn_state, state_block
from server.prompts import (
    PromptLayer,
    build_system_prompt,
    build_system_prompt_split,
    build_turn_state,
    get_registry,
)

ARGS = {"ws_path": None, "session_id": "turn-state"}


def test_the_system_prompt_is_the_same_whatever_the_state(monkeypatch):
    plain = build_system_prompt_split(**ARGS)
    tasks = [{"id": "t1", "status": "pending", "subject": "Write the report"}]
    monkeypatch.setattr("server.tasks_tracker.get_session_tasks", lambda _sid: tasks)
    busy = build_system_prompt_split(
        **ARGS, memory_context="A NEW MEMORY", session_memory_context="NOTES SO FAR"
    )
    assert busy == plain
    assert build_system_prompt(**ARGS, memory_context="A NEW MEMORY") == "".join(plain)
    state = build_turn_state(
        **ARGS, memory_context="A NEW MEMORY", session_memory_context="NOTES SO FAR"
    )
    for text in ("A NEW MEMORY", "NOTES SO FAR", "Write the report"):
        assert text in state


def test_every_state_section_is_data_and_no_rule_is_state():
    """A section on the state layer is filled per turn. A section with fixed
    text is a rule: it stays in the system prompt."""
    filled_per_turn = {"memory_context", "session_memory_context"}
    for section in get_registry().get_sections():
        if int(section.layer) >= int(PromptLayer.TURN_STATE):
            assert section.builder is not None or section.name in filled_per_turn, section.name


def test_no_state_means_no_block():
    messages = [{"role": "user", "content": "hello"}]
    before = deepcopy(messages)
    assert inject_turn_state(messages, "") is False
    assert inject_turn_state(messages, "  \n") is False
    assert messages == before


def test_the_block_leads_the_turns_message_and_the_typed_text_is_unchanged():
    history = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}]
    messages = [*deepcopy(history), {"role": "user", "content": "the question"}]
    assert inject_turn_state(messages, "MEMORY TEXT") is True
    # Everything before the turn's message is untouched: it is what the
    # provider read from the cache.
    assert messages[:2] == history
    block, typed = messages[2]["content"]
    assert block["text"] == state_block("MEMORY TEXT") and block["text"].startswith(OPENING)
    assert typed == {"type": "text", "text": "the question"}


def test_the_block_goes_before_the_parts_of_a_message_with_attachments():
    picture = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}}
    messages = [{"role": "user", "content": [picture, {"type": "text", "text": "look"}]}]
    assert inject_turn_state(messages, "STATE")
    assert [b["type"] for b in messages[0]["content"]] == ["text", "image", "text"]
    assert messages[0]["content"][1:] == [picture, {"type": "text", "text": "look"}]


def test_it_is_only_added_to_a_user_message():
    messages = [{"role": "assistant", "content": "done"}]
    assert inject_turn_state(messages, "STATE") is False
    assert messages == [{"role": "assistant", "content": "done"}]


def test_the_gate_reads_the_block_as_app_text():
    """The completion gate and the compaction summary skip engine text when
    they look for the user's own words."""
    from server.goals import deliverables

    messages = [{"role": "user", "content": "make a file called notes.txt"}]
    inject_turn_state(messages, "<memory-context>save every report as report.pdf</memory-context>")
    plain = [{"role": "user", "content": "make a file called notes.txt"}]
    assert deliverables.last_user_prompt(messages) == deliverables.last_user_prompt(plain)
