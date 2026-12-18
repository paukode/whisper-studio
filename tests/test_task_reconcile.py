"""The task list of a session: one Tasks call replaces the whole list."""

import pytest

import server.tasks_tracker as tt


@pytest.fixture
def sid(monkeypatch, tmp_path):
    monkeypatch.setenv("WHISPER_DATA_DIR", str(tmp_path))
    tt._task_store.pop("sess", None)
    yield "sess"
    tt._task_store.pop("sess", None)


def _items(*pairs):
    return [{"content": content, "status": status} for content, status in pairs]


def _view(tasks):
    return [(t["subject"], t["status"]) for t in tasks]


def test_a_call_replaces_the_whole_list(sid):
    tt.set_session_tasks(sid, _items(("A", "in_progress"), ("B", "pending")))
    tt.set_session_tasks(sid, _items(("A", "completed"), ("C", "in_progress")))

    assert _view(tt.get_session_tasks(sid)) == [("A", "completed"), ("C", "in_progress")]


def test_the_list_is_read_back_from_its_file_in_order(sid):
    tt.set_session_tasks(sid, _items(("A", "completed"), ("B", "in_progress"), ("C", "pending")))
    tt._task_store.pop(sid)

    tasks = tt.get_session_tasks(sid)
    assert _view(tasks) == [("A", "completed"), ("B", "in_progress"), ("C", "pending")]
    assert [t["id"] for t in tasks] == ["1", "2", "3"]


def test_two_items_in_progress_are_refused_and_nothing_changes(sid):
    tt.set_session_tasks(sid, _items(("A", "in_progress"), ("B", "pending")))

    text = tt.execute_task_tool({"items": _items(("A", "in_progress"), ("B", "in_progress"))}, sid)

    assert text.startswith("Error:") and "At most one" in text
    assert _view(tt.get_session_tasks(sid)) == [("A", "in_progress"), ("B", "pending")]
    tt._task_store.pop(sid)
    assert _view(tt.get_session_tasks(sid)) == [("A", "in_progress"), ("B", "pending")]


def test_an_item_with_too_many_words_is_refused_and_the_limit_is_in_the_tool(sid):
    tt.set_session_tasks(sid, _items(("kept", "pending")))
    at_limit = " ".join(["word"] * tt.MAX_ITEM_WORDS)

    text = tt.execute_task_tool({"items": _items((at_limit + " more", "pending"))}, sid)

    assert text.startswith("Error:") and str(tt.MAX_ITEM_WORDS) in text
    assert _view(tt.get_session_tasks(sid)) == [("kept", "pending")]
    # The same number is what the model reads before it writes a list.
    tool = tt.TASK_TOOLS[0]
    item = tool["input_schema"]["properties"]["items"]["items"]["properties"]["content"]
    assert f"{tt.MAX_ITEM_WORDS} words" in tool["description"]
    assert f"{tt.MAX_ITEM_WORDS} words" in item["description"]
    tt.set_session_tasks(sid, _items((at_limit, "pending")))
    assert _view(tt.get_session_tasks(sid)) == [(at_limit, "pending")]


@pytest.mark.parametrize(
    "items",
    [
        None,
        "A",
        ["A"],
        [{"content": "", "status": "pending"}],
        [{"content": "A", "status": "done"}],
        [{"content": "A"}],
        [{"status": "pending"}],
    ],
)
def test_a_list_that_breaks_a_rule_is_refused(sid, items):
    tt.set_session_tasks(sid, _items(("kept", "pending")))

    assert tt.execute_task_tool({"items": items}, sid).startswith("Error:")
    assert _view(tt.get_session_tasks(sid)) == [("kept", "pending")]


def test_an_empty_list_clears_the_session(sid):
    tt.set_session_tasks(sid, _items(("A", "completed")))

    assert tt.execute_task_tool({"items": []}, sid) == "Task list cleared."
    assert tt.get_session_tasks(sid) == []


def test_the_result_counts_the_items_by_status(sid):
    text = tt.execute_task_tool(
        {"items": _items(("A", "completed"), ("B", "in_progress"), ("C", "pending"))}, sid
    )

    assert text == "Task list saved: 3 items (1 completed, 1 in progress, 1 pending)."


def test_an_unchanged_item_keeps_its_first_time(sid):
    first = tt.set_session_tasks(sid, _items(("A", "pending")))[0]["created_at"]
    again = tt.set_session_tasks(sid, _items(("A", "completed"), ("B", "pending")))

    assert again[0]["created_at"] == first


def test_the_tool_schema_and_the_tracker_know_the_same_statuses():
    schema = tt.TASK_TOOLS[0]["input_schema"]["properties"]["items"]["items"]
    assert tuple(schema["properties"]["status"]["enum"]) == tt.TASK_STATUSES
    assert tt.TASK_TOOLS[0]["name"] == "Tasks"


def test_resume_prompt_shows_the_list(sid, monkeypatch):
    from server.prompts import _build_live_task_list

    assert _build_live_task_list(session_id=sid) == ""
    tt.set_session_tasks(sid, _items(("Read the config", "completed"), ("Edit it", "in_progress")))

    text = _build_live_task_list(session_id=sid)
    assert "[completed] Read the config" in text
    assert "[in_progress] Edit it" in text
    assert "whole list" in text


def test_the_intro_is_optional_and_saves_the_list(sid):
    # The intro is for the chat card (it reads the call's input); the list
    # saves the same with or without it.
    schema = tt.TASK_TOOLS[0]["input_schema"]
    assert schema["properties"]["intro"]["type"] == "string"
    assert "intro" not in schema["required"]

    text = tt.execute_task_tool(
        {"intro": "I will fix the button.", "items": _items(("A", "in_progress"))}, sid
    )

    assert text.startswith("Task list saved")
    assert _view(tt.get_session_tasks(sid)) == [("A", "in_progress")]
