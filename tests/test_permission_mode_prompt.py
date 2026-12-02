"""The permission-mode line and the act-before-asking rules in the system prompt.

Contracts: the Bypass line appears only in a Bypass session, it sits in the
cached static block, the bytes stay the same from one round to the next, and a
flip between two non-Bypass modes leaves the static block unchanged.
"""

import os

import pytest

from server.ask_user import ASK_USER_TOOL
from server.prompts import PromptLayer, build_system_prompt, build_system_prompt_split, get_registry
from server.prompts.base import ACT_BEFORE_ASKING, ASK_BEFORE_LONG_WORK, BASE, KEEP_WORKING
from server.prompts.modes import BYPASS_MODE, GUARDED_MODE
from server.prompts.workspace import workspace_prompt
from server.security.permissions import MODE_BYPASS, VALID_MODES

_NON_BYPASS = sorted(VALID_MODES - {MODE_BYPASS})


def _split(mode: str, ws: str | None = "/tmp/ws"):
    return build_system_prompt_split(ws_path=ws, session_id="s", permission_mode=mode)


def test_section_is_on_a_cached_layer():
    section = get_registry().get("permission_mode")
    assert section is not None
    assert int(section.layer) <= int(PromptLayer.WORKSPACE)


@pytest.mark.parametrize("ws", [None, "/tmp/ws"])
def test_bypass_line_only_in_bypass_and_in_the_static_block(ws):
    static, dynamic = _split(MODE_BYPASS, ws)
    assert BYPASS_MODE.strip() in static
    assert BYPASS_MODE.strip() not in dynamic
    assert GUARDED_MODE.strip() not in static + dynamic
    for mode in _NON_BYPASS:
        static, dynamic = _split(mode, ws)
        assert BYPASS_MODE.strip() not in static + dynamic
        assert GUARDED_MODE.strip() in static


def test_unknown_mode_never_claims_bypass():
    prompt = build_system_prompt(ws_path=None, session_id="s")
    assert BYPASS_MODE.strip() not in prompt
    assert GUARDED_MODE.strip() in prompt


@pytest.mark.parametrize("mode", [MODE_BYPASS, *_NON_BYPASS])
def test_static_bytes_are_stable_across_rounds(mode):
    first = _split(mode)
    second = _split(mode)
    assert first == second


def test_modes_differ_only_in_the_text_that_is_about_the_mode():
    """A mode change costs the cached block once. Everything outside the
    permission-mode line and the WRITE APPROVAL paragraph keeps its bytes."""

    def rest(static: str) -> str:
        for line in (BYPASS_MODE, GUARDED_MODE):
            static = static.replace(line, "")
        head, tail = static.split("\n\nWRITE APPROVAL:", 1)
        return head + tail[tail.index("\n\nSCRATCH FILES") :]

    assert len({rest(_split(mode)[0]) for mode in sorted(VALID_MODES)}) == 1
    # With no workspace there is no write-approval text: the scratch folder
    # is the working folder and a write there never asks.
    assert len({_split(mode, None)[0] for mode in _NON_BYPASS}) == 1


@pytest.mark.parametrize("mode", [MODE_BYPASS, "default"])
def test_split_joins_to_the_string_prompt(mode):
    static, dynamic = _split(mode)
    assert static + dynamic == build_system_prompt(
        ws_path="/tmp/ws", session_id="s", permission_mode=mode
    )


def test_bypass_line_names_what_still_asks():
    text = BYPASS_MODE.lower()
    assert "outside the workspace" in text
    assert "github" in text
    assert "approve" in text
    assert "rm -rf /" in text


def test_guarded_rule_forbids_variables_in_delete_paths():
    assert "literal absolute path" in GUARDED_MODE
    assert "$" in GUARDED_MODE


def test_identity_carries_keep_working_and_denial_rules():
    assert KEEP_WORKING in BASE
    assert ACT_BEFORE_ASKING in BASE
    assert "reply go" in KEEP_WORKING
    assert "commit" in KEEP_WORKING
    assert "do not retry the same call" in ACT_BEFORE_ASKING


def test_questions_before_long_work_come_before_the_keep_working_rules():
    # The keep-working and denial rules alone read as "never ask", and a rule
    # that only allowed a question after them was never used: the rule that
    # shapes long work comes first, and names the tool the chat always has.
    from server.chat.tool_partition import CORE_TOOLS

    assert ASK_BEFORE_LONG_WORK in BASE
    assert (
        BASE.index(ASK_BEFORE_LONG_WORK) < BASE.index(KEEP_WORKING) < BASE.index(ACT_BEFORE_ASKING)
    )
    from server.tool_surface import name_of

    ask = name_of("ask_user_question")
    assert ask in ASK_BEFORE_LONG_WORK
    assert ask in CORE_TOOLS


def test_workspace_denial_line_does_not_order_a_question():
    text = workspace_prompt("/tmp/ws", "s")
    denied = next(line for line in text.splitlines() if "[User denied]" in line)
    assert "ask what they want" not in denied
    assert "next safe path" in denied


def test_ask_user_description_never_asks_for_tool_permission():
    desc = ASK_USER_TOOL["description"]
    assert "approval," not in desc
    assert "approval gate" in desc
    assert "permission for a tool call" in desc
    assert "numbered list" in desc


# ── the WRITE APPROVAL paragraph follows the mode ────────────────────────


_WS = "/tmp/ws"
_IN_WORKSPACE = {"path": "src/app.py", "content": "x"}
_PAUSES = "pauses the turn"
_ONE_PER_ROUND = "ONE such call per round"
_RUNS_INLINE = "the turn does not pause"
_DENIED = "[Denied by session rule]"
_REAL_MODES = sorted(VALID_MODES - {"plan"})


def _write_approval(mode: str) -> str:
    text = workspace_prompt(_WS, "s", mode)
    start = text.index("WRITE APPROVAL:")
    return text[start : text.index("\n\nSCRATCH FILES")]


def _decision(mode: str, category: str = "write", approvals=None, given=None) -> str | None:
    """What the approval gate does with a call in the connected workspace."""
    from server.security.permissions import resolve_static_decision

    tool = {"write": "ws_write_file", "delete": "ws_delete_file"}[category]
    return resolve_static_decision(tool, given or _IN_WORKSPACE, category, approvals or {}, mode)


@pytest.fixture
def _workspace(monkeypatch, tmp_path):
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: str(tmp_path))


def test_every_permission_mode_has_its_own_write_approval_text():
    from server.prompts.workspace import WRITE_APPROVAL_BY_MODE

    assert set(WRITE_APPROVAL_BY_MODE) == VALID_MODES - {"plan"}
    assert len(set(WRITE_APPROVAL_BY_MODE.values())) == len(WRITE_APPROVAL_BY_MODE)
    # An unknown mode, and Plan with no base mode, read as the mode that asks.
    assert workspace_prompt(_WS, "s") == workspace_prompt(_WS, "s", "default")
    assert workspace_prompt(_WS, "s", "plan") == workspace_prompt(_WS, "s", "default")


@pytest.mark.parametrize("mode", _REAL_MODES)
def test_no_mode_says_a_write_pauses_when_the_gate_runs_it_inline(_workspace, mode):
    """The field cost: the text said every write pauses and allowed one write
    per round, in modes whose gate runs a write with no card. The text of a
    mode follows what resolve_static_decision does with a write there."""
    text = _write_approval(mode)
    decision = _decision(mode)
    asks = decision == "ask"
    # One write per round is the rule exactly where each write gets a card.
    assert (_ONE_PER_ROUND in text) is asks
    # Where the gate runs or refuses the write inline, the text says the turn
    # goes on, and never that a write pauses it.
    assert (_RUNS_INLINE in text) is not asks
    writes = text.split(". ")[0]
    assert (_PAUSES in writes) is asks, writes
    # An inline refusal has its own marker, named only where it can happen.
    assert (_DENIED in text) is (decision == "deny")
    # The classifier of Auto is named only where it decides.
    assert ("classifier" in text) is (decision is None)


@pytest.mark.parametrize("mode", _REAL_MODES)
def test_a_text_names_the_pause_markers_wherever_a_card_can_appear(_workspace, mode):
    text = _write_approval(mode)
    for marker in ("'[User approved]'", "'[User denied]'", "'[User approved but write failed]"):
        assert marker in text
    # A delete that asks in a mode whose writes do not: the text says so.
    if _decision(mode) != "ask" and _decision(mode, "delete") == "ask":
        assert "delete" in text.split(_RUNS_INLINE, 1)[1]


@pytest.mark.parametrize("mode", _REAL_MODES)
def test_a_text_names_the_writes_that_run_inline_in_a_mode_that_stops_them(_workspace, mode):
    """A session-wide yes and a write in the scratch folder run with no card
    in every mode. The modes whose other writes stop say so."""
    from server.infrastructure.paths import data_root

    # The scratch folders are in the data root (server/workspace/paths.py).
    scratch = {"path": os.path.join(data_root(), "scratch", "s", "probe.py"), "content": "x"}
    assert _decision(mode, approvals={"write": "allow"}) == "allow"
    assert _decision(mode, given=scratch) == "allow"
    if _decision(mode) in ("ask", "deny"):
        text = _write_approval(mode)
        assert "scratch folder" in text
        assert "whole session" in text or "'Yes, all'" in text


def test_the_tool_call_rule_defers_to_the_write_approval_text():
    from server.prompts.working import TOOL_CALLS

    assert "WRITE APPROVAL rule of your permission mode" in TOOL_CALLS
    # It sets no pace for writes of its own.
    assert _PAUSES not in TOOL_CALLS and "per round" not in TOOL_CALLS
    for mode in _REAL_MODES:
        assert workspace_prompt(_WS, "s", mode).count("WRITE APPROVAL:") == 1


def test_the_mode_texts_change_nothing_else_in_the_workspace_block():
    blocks = {mode: workspace_prompt(_WS, "s", mode) for mode in _REAL_MODES}
    first = blocks[_REAL_MODES[0]]
    head = first[: first.index("WRITE APPROVAL")]
    tail = first[first.index("\n\nSCRATCH FILES") :]
    for text in blocks.values():
        assert text.startswith(head) and text.endswith(tail)


def test_bypass_text_says_writes_run_at_once():
    static, _ = _split(MODE_BYPASS)
    assert _PAUSES not in static
    assert "batch independent changes freely" in static


# ── Plan mode: the text follows the executor, with or without a folder ───


@pytest.mark.parametrize("ws", [None, "/tmp/ws"])
def test_plan_text_is_sent_with_and_without_a_workspace(ws):
    on = build_system_prompt_split(ws_path=ws, session_id="plan-ws", plan_mode=True)
    off = build_system_prompt_split(ws_path=ws, session_id="plan-ws", plan_mode=False)
    assert "PLAN MODE ACTIVE" in on[1] and "PLAN MODE ACTIVE" not in on[0]
    assert "PLAN MODE ACTIVE" not in off[0] + off[1]
    # The toggle leaves the cached block alone.
    assert on[0] == off[0]


def test_plan_text_names_exactly_the_tools_the_executor_refuses():
    import re

    from server.chat.tool_pool import assemble_full_catalog
    from server.tool_executor import _PLAN_MODE_BLOCKED
    from server.tool_surface import name_of

    _, dynamic = build_system_prompt_split(ws_path=None, session_id="plan-names", plan_mode=True)
    text = dynamic[dynamic.index("PLAN MODE ACTIVE") :].split("\n\n")[0]
    # The text names tools as the model calls them (server/tool_surface.py).
    known = {t["name"] for t in assemble_full_catalog()}
    named = set(re.findall(r"[A-Z][A-Za-z]+", text)) & known
    blocked = {name_of(handler) for handler in _PLAN_MODE_BLOCKED}
    assert named - {name_of("create_plan")} == blocked
    assert "'[Plan Mode]'" in text


def test_plan_text_overrules_the_write_approval_text_of_the_base_mode():
    sid = "plan-over-accept"
    build_system_prompt_split(ws_path=_WS, session_id=sid, permission_mode="acceptEdits")
    static, dynamic = build_system_prompt_split(
        ws_path=_WS, session_id=sid, permission_mode="plan", plan_mode=True
    )
    # The cached block still reads as the mode the session came from.
    assert "In Accept edits mode" in static
    assert "comes before the WRITE APPROVAL rule" in dynamic


# ── Plan reads as the mode the session came from ─────────────────────────


def test_bypass_plan_bypass_flip_keeps_the_static_bytes():
    sid = "flip-bypass"
    before, _ = build_system_prompt_split(
        ws_path="/tmp/ws", session_id=sid, permission_mode=MODE_BYPASS
    )
    during, _ = build_system_prompt_split(
        ws_path="/tmp/ws", session_id=sid, permission_mode="plan", plan_mode=True
    )
    after, _ = build_system_prompt_split(
        ws_path="/tmp/ws", session_id=sid, permission_mode=MODE_BYPASS
    )
    assert before == during == after
    assert BYPASS_MODE.strip() in during


def test_plan_without_a_known_base_mode_never_claims_bypass():
    static, _ = build_system_prompt_split(
        ws_path="/tmp/ws", session_id="plan-first", permission_mode="plan", plan_mode=True
    )
    assert BYPASS_MODE.strip() not in static
    assert GUARDED_MODE.strip() in static


def test_plan_base_mode_is_per_session():
    build_system_prompt_split(ws_path="/tmp/ws", session_id="a-bypass", permission_mode=MODE_BYPASS)
    build_system_prompt_split(ws_path="/tmp/ws", session_id="b-default", permission_mode="default")
    a, _ = build_system_prompt_split(
        ws_path="/tmp/ws", session_id="a-bypass", permission_mode="plan"
    )
    b, _ = build_system_prompt_split(
        ws_path="/tmp/ws", session_id="b-default", permission_mode="plan"
    )
    assert BYPASS_MODE.strip() in a
    assert BYPASS_MODE.strip() not in b


# ── the chat route passes the live mode to the prompt ────────────────────


@pytest.mark.parametrize("mode", [MODE_BYPASS, "default"])
def test_chat_route_builds_the_prompt_for_the_live_mode(monkeypatch, mode):
    import server.chat.routes as routes_mod
    from tests.golden_harness import (
        FakeBedrockClient,
        msg_end,
        msg_start,
        run_chat_turn,
        text_block,
    )

    monkeypatch.setattr(routes_mod, "get_mode", lambda: mode)
    monkeypatch.setattr(routes_mod, "is_plan_mode", lambda: False)
    fake = FakeBedrockClient([[msg_start(), *text_block("Done."), *msg_end()]])
    run_chat_turn(monkeypatch, fake, {"question": "hi", "session_id": f"route-{mode}"})
    system = fake.requests[0].get("system") or ""
    text = system if isinstance(system, str) else "".join(b.get("text", "") for b in system)
    if mode == MODE_BYPASS:
        assert BYPASS_MODE.strip() in text
        assert GUARDED_MODE.strip() not in text
    else:
        assert GUARDED_MODE.strip() in text
        assert BYPASS_MODE.strip() not in text


def test_plan_mode_runs_a_read_only_command_and_refuses_a_write():
    """Git reads go through the shell, so plan mode lets a read-only command
    run and refuses any other, like the write tools."""
    from server.tool_executor import _PLAN_MODE_BLOCKED, plan_mode_blocks

    for command in ("git status --short", "git log --oneline -1", "ls -la", "grep -rn TODO ."):
        assert not plan_mode_blocks("ws_run_command", {"command": command}), command
    for command in ("touch x", "ls README.md && touch x", "git commit -m x", "rm -rf build", ""):
        assert plan_mode_blocks("ws_run_command", {"command": command}), command
    assert plan_mode_blocks("ws_run_command", None)
    for name in _PLAN_MODE_BLOCKED - {"ws_run_command"}:
        assert plan_mode_blocks(name, {"path": "a"}), name
    assert not plan_mode_blocks("ws_read_file", {"path": "a"})
