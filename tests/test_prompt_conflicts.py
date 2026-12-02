"""No two instructions the model is sent may ask for opposite things.

A field session built one slide deck in 191 model calls. A main cause: the
system prompt demanded the complete code in the reply, its own no-workspace
section said to build files with the file tools, and the deck skill said to
deliver an artifact card. These tests pin the relations between the texts,
over every state the prompt is assembled for, so the disagreement cannot
come back in another place.
"""

import itertools
import os
import shutil

import pytest

from server.context_report import (
    CONFLICT_TOPICS,
    find_conflicts,
    find_missing_tool_refs,
    model_facing_texts,
)
from server.prompts import PromptLayer, build_system_prompt_split, get_registry
from server.prompts.working import (
    FILE_DELIVERY,
    MCP_TOOLS,
    TASK_TRACKING,
    TOOL_CALLS,
    VERIFICATION,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODES = ("default", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan")
WORKSPACES = (None, "/tmp/demo-workspace")


@pytest.fixture
def bundled_skills(tmp_path, monkeypatch):
    """The skills this repository ships, loaded as the user's skills."""
    import server.skills as skills

    target = tmp_path / "skills"
    shutil.copytree(os.path.join(REPO, "skills"), target)
    monkeypatch.setattr(skills, "SKILLS_DIR", str(target))
    monkeypatch.setattr(skills, "SKILLS", skills.load_skills(str(target)))
    monkeypatch.setattr(skills, "TOOLS", [])
    skills.rebuild_tools()
    return skills.SKILLS


def _catalog() -> list[dict]:
    from server.chat.tool_pool import assemble_full_catalog

    return list(assemble_full_catalog())


def _states():
    """Every (workspace, permission mode) pair, as (static, dynamic) prompts."""
    for index, (ws_path, mode) in enumerate(itertools.product(WORKSPACES, MODES)):
        yield (
            ws_path,
            mode,
            build_system_prompt_split(
                ws_path=ws_path,
                session_id=f"conflict-{index}",
                plan_mode=mode == "plan",
                permission_mode=mode,
            ),
        )


# ── The detector itself ───────────────────────────────────────────────────────


def test_a_demand_and_a_ban_on_the_same_topic_are_a_conflict():
    texts = {
        "old_rule": "When you change an app, always output the FULL updated code in one block.",
        "skill:demo": "Never output the deck as a text code block. Do not print the whole file.",
    }
    [finding] = find_conflicts(texts)
    assert finding["topic"] == "whole_file_in_reply"
    assert finding["demands"] == ["old_rule"]
    assert finding["forbids"] == ["skill:demo"]


def test_two_texts_on_the_same_side_are_not_a_conflict():
    texts = {
        "a": "Never print a whole file in your reply.",
        "b": "Do not output full files in code blocks.",
    }
    assert find_conflicts(texts) == []


@pytest.mark.parametrize(
    "demand",
    [
        "Call task_update immediately when a step is done.",
        "Verify with a screenshot after every change.",
    ],
)
def test_each_working_rule_has_a_topic_that_catches_its_opposite(demand):
    texts = {"prompt": FILE_DELIVERY + TOOL_CALLS + VERIFICATION + TASK_TRACKING, "other": demand}
    findings = find_conflicts(texts)
    assert [f["demands"] for f in findings] == [["other"]]
    assert findings[0]["topic"] in CONFLICT_TOPICS


# ── The shipped texts, in every state ─────────────────────────────────────────


def test_no_state_holds_two_instructions_that_cannot_both_be_followed(bundled_skills):
    """The prompt, every tool description and every bundled skill body, read
    together: on no topic does one demand what another forbids. This is the
    relation the 191-call session broke (print the full code, and write the
    file with the tools)."""
    tools = _catalog()
    for ws_path, mode, (static, dynamic) in _states():
        texts = model_facing_texts({"prompt": static + dynamic}, tools)
        assert find_conflicts(texts) == [], f"workspace={ws_path} mode={mode}"


def test_the_working_rules_are_cached_and_stated_once_in_every_state():
    for ws_path, mode, (static, dynamic) in _states():
        for rule in (FILE_DELIVERY, TOOL_CALLS, VERIFICATION, TASK_TRACKING):
            assert static.count(rule) == 1, f"workspace={ws_path} mode={mode}"
            assert rule not in dynamic


def test_every_fixed_section_sits_on_a_cached_layer():
    """A section with fixed text and no builder never varies per request, so
    parking it on a per-request layer bills it again on every round. The
    per-request sections with fixed text are the ones a caller fills or
    switches on for one request."""
    per_request = {"plan_mode", "memory_context", "session_memory_context"}
    for section in get_registry().get_sections():
        if section.builder is None and section.name not in per_request:
            assert int(section.layer) <= int(PromptLayer.WORKSPACE), section.name


def test_no_state_names_a_tool_the_model_does_not_have(bundled_skills):
    """A sentence that tells the model to use a tool is only sent while that
    tool is in the catalog. Checked for the prompt and for the skill bodies."""
    names = {t["name"] for t in _catalog()}
    for ws_path, mode, (static, dynamic) in _states():
        missing = find_missing_tool_refs({"prompt": static + dynamic}, names)
        assert missing == [], f"workspace={ws_path} mode={mode}: {missing}"
    bodies = {f"skill:{n}": s.get("body", "") for n, s in bundled_skills.items()}
    # A skill's own input fields and file names are not tool references.
    allowed = names | {"source_path", "style_options", "key_points", "action_items"}
    assert find_missing_tool_refs(bodies, allowed) == []


def test_the_working_rules_name_only_tools_that_are_always_offered():
    """The rules are fixed text in the cached block, so every tool they name
    must be in the core set, which is offered in every state."""
    from server.chat.tool_partition import CORE_TOOLS

    text = FILE_DELIVERY + TOOL_CALLS + VERIFICATION + TASK_TRACKING
    assert find_missing_tool_refs({"working": text}, set(CORE_TOOLS)) == []


def test_the_mcp_note_appears_only_while_an_mcp_tool_exists(monkeypatch):
    from server.mcp import mcp_manager

    monkeypatch.setattr(mcp_manager, "get_bedrock_tools", lambda: [])
    static, dynamic = build_system_prompt_split(ws_path=None, session_id="mcp-off")
    assert "mcp_" not in static + dynamic

    monkeypatch.setattr(mcp_manager, "get_bedrock_tools", lambda: [{"name": "mcp_demo_search"}])
    static, dynamic = build_system_prompt_split(ws_path=None, session_id="mcp-on")
    assert static.count(MCP_TOOLS) == 1
    assert MCP_TOOLS not in dynamic


# ── Task list calls never cost their own round ───────────────────────────────


def test_task_tool_descriptions_agree_with_the_task_tracking_rule():
    from server.tasks_tracker import TASK_TOOLS

    texts = {f"tool:{t['name']}": t["description"] for t in TASK_TOOLS}
    texts["prompt"] = TASK_TRACKING
    assert find_conflicts(texts) == []
    by_name = {t["name"]: t["description"] for t in TASK_TOOLS}
    for name in ("task_create", "task_update", "task_stop"):
        assert "same round" in by_name[name] or "one round" in by_name[name], name
    assert "do not call this" in by_name["task_list"]


def test_the_live_task_list_is_per_request_and_the_rule_is_not(monkeypatch):
    """The model is told not to call task_list to re-read its own tasks, so
    the list has to reach it another way: the state block of the turn's
    message. The system prompt holds the rule and never the list."""
    from server.prompts import build_turn_state

    tasks = [{"id": "t1", "status": "in_progress", "subject": "Draft the outline"}]
    monkeypatch.setattr("server.tasks_tracker.get_session_tasks", lambda _sid: tasks)
    static, dynamic = build_system_prompt_split(ws_path=None, session_id="tasks")
    assert "Draft the outline" in build_turn_state(ws_path=None, session_id="tasks")
    assert "Draft the outline" not in static + dynamic
    assert TASK_TRACKING in static


# ── The deck skill delivers one file ──────────────────────────────────────────


def test_the_deck_skill_has_one_deliverable_path(bundled_skills):
    """One deliverable, one file: the skill writes the deck with the file
    tools and names no second home for it. An instruction to also make an
    artifact card is what led a session to keep two copies in step."""
    skill = bundled_skills["presentation_builder"]
    body = skill["body"]
    from server.tool_surface import name_of

    assert name_of("ws_create_file") in body and name_of("ws_edit_file") in body
    for text in (body, skill["description"]):
        # The tool, not the word: the skill may say "no artifact card".
        assert f"`{name_of('create_artifact')}`" not in text
        assert f"{name_of('create_artifact')} tool" not in text
    assert find_conflicts({"prompt": FILE_DELIVERY, "skill": body}) == []


# ── Verification is stated once ───────────────────────────────────────────────


def test_heavy_visual_checks_go_to_an_agent_that_can_run_them():
    """The verification rule sends a pass with many screenshots to an agent.
    That only works while the agent type it gets can call the preview tools,
    so the relation is pinned here: no preview tool is on the list a
    full-access agent is refused."""
    from server.agents.config import AGENT_TYPES
    from server.preview.tools import PREVIEW_TOOL_NAMES
    from server.tool_surface import mention

    assert mention("spawn_agent") in VERIFICATION
    general = AGENT_TYPES["general"]
    assert not general.read_only
    assert general.allowed_tools is None or set(PREVIEW_TOOL_NAMES) <= general.allowed_tools
