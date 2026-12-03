"""One Browser call is a list of steps: each step is checked and decided on
its own, the call stops at the first step that fails, and the result is one
text or texts and pictures in step order."""

import asyncio
import json

import pytest

from server.approval import cards
from server.approval import registry as approval_registry
from server.approval.bootstrap import register_defaults
from server.approval.markers import APPROVAL, is_app_request, preview_image
from server.preview import batch
from server.preview import manager as m
from server.security.permissions import MODE_BYPASS, MODE_DEFAULT
from server.tool_executor import process_tool_results

register_defaults()

CHAT = "chat-1"


class _State:
    def __init__(self, output):
        self.tool_id = "tu_1"
        self.tool_name = "Browser"
        self.output = output
        self.tool_use = {"id": "tu_1", "name": "Browser", "input": {}}
        self.status = "done"
        self.side_effects = []
        self.duration_ms = 0


class _Scope:
    def __init__(self, *permitted):
        self.permitted = frozenset(permitted)


def _call(*steps, session_name="dev"):
    return {"session_name": session_name, "actions": [dict(s) for s in steps]}


@pytest.fixture
def page(monkeypatch):
    """A preview whose every step is recorded in ``ran`` and succeeds."""
    ran: list[str] = []

    def reads(name, text):
        async def read(payload):
            ran.append(name)
            return text

        return read

    def writes(name):
        async def write(payload):
            ran.append(name)
            return True, f"{name} done"

        return write

    async def screenshot(payload):
        ran.append("screenshot")
        return preview_image({"media_type": "image/jpeg", "data": "AAAA", "caption": "Shot"})

    monkeypatch.setattr(m, "preview_snapshot_text", reads("snapshot", "- heading"))
    monkeypatch.setattr(m, "preview_inspect_text", reads("inspect", "{}"))
    monkeypatch.setattr(m, "preview_screenshot_sentinel", screenshot)
    monkeypatch.setattr(m, "navigate_in_preview", writes("navigate"))
    monkeypatch.setattr(m, "click_in_preview", writes("click"))
    monkeypatch.setattr(m, "fill_in_preview", writes("fill"))
    monkeypatch.setattr("server.preview.capability.missing_browser_message", lambda: None)
    monkeypatch.setattr("server.tool_approvals.explain_permission", _no_explanation)
    return ran


async def _no_explanation(**_):
    return None


def _run(call, monkeypatch, *, mode=MODE_DEFAULT, approvals=None, unattended=False):
    from server.preview.router import execute_preview_tool

    monkeypatch.setattr("server.security.permissions.load_permissions", lambda: {"mode": mode})
    output = asyncio.run(execute_preview_tool("Browser", {**call, "__session_id__": CHAT}))
    results, sse, pending, _question = asyncio.run(
        process_tool_results(
            [_State(output)],
            session_approvals=approvals or {},
            config={},
            model_id="",
            recent_messages=[],
            mode=mode,
            session_id=CHAT,
            cost_session_id=CHAT,
            unattended=unattended,
        )
    )
    frames = [json.loads(e) for e in sse]
    return results[0]["content"], frames, pending


NAVIGATE = {"action": "navigate", "url": "http://localhost:5173"}
CLICK = {"action": "click", "selector": "#go"}
SNAPSHOT = {"action": "snapshot"}
SCREENSHOT = {"action": "screenshot"}


# ── the checks before any step runs ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("call", "says"),
    [
        ({"session_name": "dev"}, "needs `actions`"),
        ({"session_name": "dev", "actions": []}, "needs `actions`"),
        (_call({"action": "hover"}), "Step 1"),
        (_call(SNAPSHOT, {"selector": "#go"}), "Step 2"),
        (_call(*[SNAPSHOT] * 21), "at most 20"),
    ],
)
def test_a_call_that_is_not_a_list_of_steps_is_refused(call, says):
    out = batch.request(call, CHAT)
    assert not is_app_request(out, APPROVAL)
    assert out.startswith("Error:") and says in out and "No step ran" in out


def test_a_step_is_checked_against_the_schema_of_its_own_action(page):
    out = batch.request(_call(SNAPSHOT, {"action": "click"}, NAVIGATE), CHAT)
    assert out.startswith("Error: Step 2 (click)") and "selector" in out
    assert page == []


def test_a_run_cannot_send_a_step_that_is_not_one_of_its_tools(page):
    read_only = _Scope("Browser.snapshot", "Browser.screenshot")
    out = batch.request(_call(SNAPSHOT, CLICK), CHAT, read_only)
    assert out.startswith("[Refused] Step 2 (click)")
    assert is_app_request(batch.request(_call(SNAPSHOT, SCREENSHOT), CHAT, read_only), APPROVAL)


def test_a_read_only_run_may_call_the_tool_for_the_steps_it_has():
    from server.tool_surface import in_scope

    assert in_scope("Browser", {"Browser.snapshot"})
    assert not in_scope("Browser", {"Read"})


def test_the_calling_chat_is_set_by_the_app_and_goes_to_every_step():
    out = batch.request({**_call(NAVIGATE, CLICK), "session_id": "other"}, CHAT)
    parsed = json.loads(out[len(APPROVAL) :])
    assert parsed["session_id"] == CHAT
    assert [s["id"] for s in parsed["steps"]] == ["Browser.navigate", "Browser.click"]
    assert all(s["input"]["session_name"] == "dev" for s in parsed["steps"])
    assert all("session_id" not in s["input"] for s in parsed["steps"])


def test_one_call_takes_at_most_the_limit_of_the_tool():
    from server import tool_surface

    spec = next(s for s in tool_surface.MERGED if s.name == "Browser")
    assert is_app_request(batch.request(_call(*[SNAPSHOT] * spec.limit), CHAT), APPROVAL)


# ── steps run in order ───────────────────────────────────────────────────────


def test_read_steps_run_in_order_with_no_card(page, monkeypatch):
    text, frames, pending = _run(
        _call(SNAPSHOT, {"action": "inspect", "selector": "h1"}), monkeypatch
    )
    assert page == ["snapshot", "inspect"] and pending is False
    assert text == "Step 1 (snapshot): - heading\n\nStep 2 (inspect): {}"
    assert not [f for f in frames if "approval_request" in f]


def test_a_call_of_one_step_returns_the_result_of_that_step(page, monkeypatch):
    text, _frames, _pending = _run(_call(SNAPSHOT), monkeypatch)
    assert text == "- heading"


def test_pictures_come_back_in_step_order(page, monkeypatch):
    content, frames, _pending = _run(_call(SNAPSHOT, SCREENSHOT, SNAPSHOT), monkeypatch)
    assert [b["type"] for b in content] == ["text", "text", "image", "text"]
    assert content[1]["text"] == "Step 2 (screenshot): Shot"
    assert content[2]["source"]["data"] == "AAAA"
    (frame,) = [f for f in frames if "skill_result" in f]
    assert frame["skill_result"] == "Browser" and frame["is_error"] is False
    assert [i["caption"] for i in frame["preview_images"]] == ["Shot"]


def test_the_call_stops_at_the_first_step_that_fails_and_names_it(page, monkeypatch):
    async def no_page(payload):
        page.append("inspect")
        return "No page loaded yet for this session; call Browser (action navigate) first."

    monkeypatch.setattr(m, "preview_inspect_text", no_page)
    text, frames, _pending = _run(
        _call(SNAPSHOT, {"action": "inspect", "selector": "h1"}, SNAPSHOT, SCREENSHOT), monkeypatch
    )
    assert page == ["snapshot", "inspect"]
    assert text.startswith("Error: step 2 of 4 (inspect) failed: No page loaded yet")
    assert "Steps 3 to 4 did not run." in text
    assert "Step 1 (snapshot): - heading" in text
    (frame,) = [f for f in frames if "skill_result" in f]
    assert frame["is_error"] is True


# ── each step that changes the page gets its own decision ───────────────────


def test_a_first_step_that_asks_raises_one_card_for_that_step(page, monkeypatch):
    _content, frames, pending = _run(_call(NAVIGATE, CLICK, SNAPSHOT), monkeypatch)
    assert pending is True and page == []
    (card,) = [f["approval_request"] for f in frames if "approval_request" in f]
    assert card["action"] == "Browser" and card["category"] == "preview"
    assert card["summary"].startswith("Step 1 of 3. ") and "localhost:5173" in card["summary"]
    assert card["payload"]["url"] == "http://localhost:5173"

    taken = cards.take(card["card_id"])
    outcome = asyncio.run(approval_registry.get(taken.action).executor(dict(taken.payload)))
    cards.finish(card["card_id"])
    assert page == ["navigate"], "the Yes runs the one step the person saw"
    assert outcome.ok and outcome.output.startswith("Step 1 of 3 (navigate): navigate done")
    assert "Steps 2 to 3 did not run." in outcome.output


def test_the_card_of_a_call_of_one_step_runs_that_step(page, monkeypatch):
    _content, frames, _pending = _run(_call(CLICK), monkeypatch)
    (card,) = [f["approval_request"] for f in frames if "approval_request" in f]
    assert not card["summary"].startswith("Step")
    taken = cards.take(card["card_id"])
    outcome = asyncio.run(approval_registry.get(taken.action).executor(dict(taken.payload)))
    cards.finish(card["card_id"])
    assert outcome.ok and outcome.output == "click done"


def test_a_later_step_that_asks_ends_the_call_with_no_card(page, monkeypatch):
    content, frames, pending = _run(_call(SNAPSHOT, SCREENSHOT, CLICK, SNAPSHOT), monkeypatch)
    assert pending is False and page == ["snapshot", "screenshot"]
    assert not [f for f in frames if "approval_request" in f]
    assert content[0]["text"].startswith("Step 3 of 4 (click) needs the user's approval")
    assert "Steps 3 to 4 did not run." in content[0]["text"]
    assert [b["type"] for b in content].count("image") == 1, "the picture taken before it is kept"


def test_a_session_answer_for_the_category_lets_every_step_run(page, monkeypatch):
    text, frames, pending = _run(
        _call(NAVIGATE, CLICK, SNAPSHOT), monkeypatch, approvals={"preview": "allow"}
    )
    assert pending is False and page == ["navigate", "click", "snapshot"]
    assert text.startswith("Step 1 (navigate): navigate done")
    assert len([f for f in frames if "ws_auto_applied" in f]) == 2


def test_a_blocked_category_stops_the_call_at_the_step_it_blocks(page, monkeypatch):
    text, _frames, pending = _run(
        _call(SNAPSHOT, CLICK, SNAPSHOT), monkeypatch, approvals={"preview": "deny"}
    )
    assert pending is False and page == ["snapshot"]
    assert text.startswith("Error: step 2 of 3 (click) failed:") and "Step 3 did not run." in text


def test_bypass_runs_every_step_with_no_card(page, monkeypatch):
    _text, frames, pending = _run(_call(NAVIGATE, CLICK), monkeypatch, mode=MODE_BYPASS)
    assert pending is False and page == ["navigate", "click"]
    assert not [f for f in frames if "approval_request" in f]


def test_an_unattended_run_runs_its_steps_and_never_pauses(page, monkeypatch):
    _text, _frames, pending = _run(_call(NAVIGATE, SNAPSHOT), monkeypatch, unattended=True)
    assert pending is False and page == ["navigate", "snapshot"]


def test_a_step_that_fails_after_approval_stops_the_call(page, monkeypatch):
    async def missing(payload):
        page.append("click")
        return False, "no element matches #go"

    monkeypatch.setattr(m, "click_in_preview", missing)
    text, _frames, _pending = _run(
        _call(NAVIGATE, CLICK, SNAPSHOT), monkeypatch, approvals={"preview": "allow"}
    )
    assert page == ["navigate", "click"]
    assert text.startswith("Error: step 2 of 3 (click) failed: no element matches #go")
    assert "Step 3 did not run." in text and "Step 1 (navigate): navigate done" in text


# ── the step that runs is announced ──────────────────────────────────────────


def test_each_step_is_announced_as_it_starts(page, monkeypatch):
    from server.agents.event_bus import event_bus

    seen: list[dict] = []
    monkeypatch.setattr(event_bus, "publish", lambda channel, event: seen.append((channel, event)))
    _run(_call(SNAPSHOT, {"action": "inspect", "selector": "h1"}), monkeypatch)
    assert [(c, e["type"], e["name"], e["step"], e["total"]) for c, e in seen] == [
        (CHAT, "tool_step", "Browser.snapshot", 1, 2),
        (CHAT, "tool_step", "Browser.inspect", 2, 2),
    ]
    assert seen[1][1]["input"] == {"selector": "h1"}
    assert all(e["tool_use_id"] == "tu_1" for _c, e in seen)


def test_a_tool_step_event_is_its_own_frame():
    from server.chat.engine.tool_rounds import _route_event

    event = {
        "type": "tool_step",
        "tool_use_id": "tu_1",
        "name": "Browser.click",
        "step": 1,
        "total": 2,
    }
    assert _route_event(dict(event)) == {
        "tool_step": {"tool_use_id": "tu_1", "name": "Browser.click", "step": 1, "total": 2}
    }
