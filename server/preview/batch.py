"""One Browser call: a list of steps that run in order.

The model sends ``actions`` (server/tool_surface.py, the Steps tool). Each
step is one job with its own id (``Browser.click``): it is checked against its
own schema, a run may execute it only when that id is one of its tools, and a
step that changes the page gets its own permission decision.

The call runs in the approval gate (server/tool_approvals.py), where the
permission mode, the session's answers and the classifier are known:

- ``request`` runs when the tool is dispatched. It checks every step and
  returns the request the gate reads. No step runs when one of them is wrong.
- ``gate_batch`` runs the steps in order. A read step (screenshot, snapshot,
  console, network, inspect) runs as it is. Every other step goes through the
  same decision a single approval-gated call gets. The call stops at the
  first step that fails, and at a step a person must approve: a card is shown
  only for the first step of a call, so no result of an earlier step is lost
  behind it. The steps after a stop do not run and the result says so.
- ``run_approved_step`` is the Yes of that card: it runs the one step the
  person saw.

The result is one text, or texts and screenshots in step order
(server/approval/markers.py ``preview_image``); the tool executor caps and
frames it once, like the result of any call.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from server.approval.markers import PREVIEW_IMAGE, approval_request, is_app_request, preview_image
from server.approval.spec import ApprovalOutcome
from server.tool_inputs import ToolInputError

TOOL = "Browser"


def _action(step_id: str) -> str:
    return step_id.split(".", 1)[1]


def _read_steps() -> dict:
    """The steps that only read the page: id -> coroutine function or
    function of the step input."""
    from server.preview import manager as m

    return {
        "Browser.screenshot": m.preview_screenshot_sentinel,
        "Browser.console": m.preview_console_text,
        "Browser.network": m.preview_network_text,
        "Browser.snapshot": m.preview_snapshot_text,
        "Browser.inspect": m.preview_inspect_text,
    }


def _step_schemas() -> dict:
    from server.preview.tools import PREVIEW_TOOLS
    from server.tool_inputs import schemas_for_tools

    return schemas_for_tools(PREVIEW_TOOLS)


def request(tool_input: dict, session_id: str, tool_scope=None):
    """The gate request for one Browser call, or the text that refuses it.
    Every step is checked before any step runs."""
    from server import tool_surface
    from server.tool_inputs import validate_tool_input

    try:
        steps = tool_surface.steps_of(TOOL, tool_input)
    except ToolInputError as exc:
        return f"Error: {exc} No step ran."
    schemas = _step_schemas()
    for number, (step_id, given) in enumerate(steps, start=1):
        label = f"Step {number} ({_action(step_id)})"
        if tool_scope is not None and step_id not in tool_scope.permitted:
            return (
                f"[Refused] {label} is not one of this run's tools, so no step ran. "
                "Send only the steps you have."
            )
        try:
            validate_tool_input(step_id, given, schemas)
        except ToolInputError:
            needs = ", ".join((schemas.get(step_id) or {}).get("required") or [])
            return (
                f"Error: {label} does not match the arguments of that action"
                + (f" (it needs {needs})" if needs else "")
                + ". No step ran."
            )
    return approval_request(
        {
            "action": TOOL,
            "steps": [{"id": step_id, "input": given} for step_id, given in steps],
            "session_id": session_id,
        }
    )


# ── results ──────────────────────────────────────────────────────────────────


@dataclass
class StepResult:
    number: int
    step_id: str
    text: str = ""
    image: dict | None = None


def _span(first: int, last: int) -> str:
    return f"Step {first}" if first == last else f"Steps {first} to {last}"


def _not_run(first: int, total: int) -> str:
    if first > total:
        return ""
    return f"{_span(first, total)} did not run."


def compose(results: list[StepResult], total: int, head: str = ""):
    """The result of a call: ``head`` (why it stopped, when it did), then the
    result of each step that ran. One text, or a preview_image request when
    a step took a screenshot. A call of one step is the result of that step
    as it is."""
    plain = total == 1 and not head
    parts: list[dict] = []
    if head:
        parts.append({"type": "text", "text": head})
        if results:
            parts.append({"type": "text", "text": "Results of the steps that ran:"})
    for result in results:
        label = f"Step {result.number} ({_action(result.step_id)})"
        if result.image is not None:
            caption = result.image.get("caption") or "Screenshot"
            parts.append({"type": "text", "text": caption if plain else f"{label}: {caption}"})
            parts.append({"type": "image", **result.image})
        else:
            parts.append(
                {"type": "text", "text": result.text if plain else f"{label}: {result.text}"}
            )
    if any(p["type"] == "image" for p in parts):
        return preview_image({"parts": parts})
    return "\n\n".join(p["text"] for p in parts)


def _plain_error(text: str) -> str:
    for prefix in ("Error: ", "[Error] "):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


def _failure_head(number: int, total: int, step_id: str, text: str) -> str:
    if total == 1:
        return text if text.startswith(("Error", "[")) else f"Error: {text}"
    rest = _not_run(number + 1, total)
    return f"Error: step {number} of {total} ({_action(step_id)}) failed: {_plain_error(text)}" + (
        f"\n{rest}" if rest else ""
    )


# ── the gate ─────────────────────────────────────────────────────────────────


@dataclass
class StepState:
    """What the gate reads of one step: the call it belongs to and its id."""

    tool_id: str
    tool_name: str
    duration_ms: int | None = None
    stats: dict | None = None


def _announce(session_id: str, tool_use_id: str, number: int, total: int, step: dict) -> None:
    """Tell the open chat which step runs now (the tool_step frame)."""
    if not session_id:
        return
    from server.agents.event_bus import event_bus

    shown = {k: v for k, v in step["input"].items() if k != "session_name"}
    event_bus.publish(
        session_id,
        {
            "type": "tool_step",
            "tool_use_id": tool_use_id,
            "name": step["id"],
            "step": number,
            "total": total,
            "input": shown,
        },
    )


async def _read(step_id: str, given: dict) -> StepResult | str:
    """Run a read step: its result, or the text that says why it failed."""
    import inspect
    import json

    from server.preview.manager import READ_FAILURES

    out = _read_steps()[step_id](dict(given))
    if inspect.isawaitable(out):
        out = await out
    if is_app_request(out, PREVIEW_IMAGE):
        return StepResult(0, step_id, image=json.loads(out[len(PREVIEW_IMAGE) :]))
    text = str(out)
    if text.startswith(READ_FAILURES):
        return text
    return StepResult(0, step_id, text=text)


async def gate_batch(state, parsed: dict, sse_events: list, *, gate_step, unattended: bool):
    """Run the steps of one Browser call and return the gate's ApprovalStep.

    ``gate_step(step_state, sentinel, sse_events, card_for=..., raise_card=...)``
    is the gate's own decision for one approval-gated action
    (server.tool_approvals.gate_approval with the turn's arguments bound)."""
    from server.tool_approvals import ASK, OUTPUT, PAUSE, REPLY, ApprovalStep, CardFor
    from server.tool_executor import tool_outcome

    steps = parsed.get("steps") or []
    session_id = str(parsed.get("session_id") or "")
    total = len(steps)
    read_steps = _read_steps()
    results: list[StepResult] = []
    head = ""
    started = time.monotonic()
    for number, step in enumerate(steps, start=1):
        step_id, given = step["id"], step["input"]
        if not unattended:
            _announce(session_id, state.tool_id, number, total, step)
        if step_id in read_steps:
            try:
                got = await _read(step_id, given)
            except Exception as exc:  # noqa: BLE001 (a step that raised has failed)
                got = f"{type(exc).__name__}: {exc}"
            if isinstance(got, str):
                head = _failure_head(number, total, step_id, got)
                break
            got.number = number
            results.append(got)
            continue
        first = number == 1
        rest = total > 1
        verdict = await gate_step(
            StepState(state.tool_id, step_id),
            approval_request({"action": step_id, **given, "session_id": session_id}),
            sse_events,
            card_for=CardFor(
                TOOL,
                {"steps": steps, "session_id": session_id},
                f"Step 1 of {total}. " if total > 1 else "",
                " (the other steps of the call do not run with it: each step is checked on its own)"
                if rest
                else "",
            )
            if first
            else None,
            raise_card=first,
        )
        if verdict.kind == PAUSE:
            return verdict
        if verdict.kind == ASK:
            head = (
                f"Step {number} of {total} ({_action(step_id)}) needs the user's approval, "
                f"so the call stopped before it. {_not_run(number, total)} Send "
                f"{'it' if number == total else 'them'} in a new {TOOL} call."
            )
            break
        if verdict.kind == REPLY or tool_outcome(step_id, verdict.text).is_error:
            head = _failure_head(number, total, step_id, verdict.text)
            break
        results.append(StepResult(number, step_id, text=verdict.text))
    state.duration_ms = (getattr(state, "duration_ms", None) or 0) + int(
        (time.monotonic() - started) * 1000
    )
    # A page that is not on this Mac is outside content
    # (server/security/outside_content.py).
    from server.security.outside_content import frame_browser

    name = str((steps[0].get("input") or {}).get("session_name") or "") if steps else ""
    return ApprovalStep(OUTPUT, frame_browser(compose(results, total, head), name, session_id))


# ── the card's Yes ───────────────────────────────────────────────────────────


async def run_approved_step(payload: dict) -> ApprovalOutcome:
    """Run the first step of the call: the one step the person approved on
    the card. The other steps did not get a decision, so they do not run."""
    from server.approval import registry

    steps = payload.get("steps") or []
    if not steps:
        return ApprovalOutcome(ok=False, error="The card holds no step to run.")
    step_id, given = steps[0]["id"], steps[0]["input"]
    spec = registry.get(step_id)
    if spec is None:
        return ApprovalOutcome(ok=False, error=f"unknown step '{step_id}'")
    outcome = await spec.executor({**given, "session_id": payload.get("session_id", "")})
    if outcome.ok and outcome.output:
        from server.security.outside_content import frame_browser

        outcome.output = frame_browser(
            outcome.output, str(given.get("session_name") or ""), payload.get("session_id")
        )
    total = len(steps)
    if total == 1:
        return outcome
    label = f"Step 1 of {total} ({_action(step_id)})"
    rest = f"{_not_run(2, total)} Send {'it' if total == 2 else 'them'} in a new {TOOL} call."
    if not outcome.ok:
        return ApprovalOutcome(
            ok=False, error=f"{label} failed: {outcome.error or 'unknown error'}\n{rest}"
        )
    return ApprovalOutcome(
        ok=True,
        output=(
            f"{label}: {outcome.output or 'done'}\n\n"
            f"A step that needs the user's approval ends the call. {rest}"
        ),
    )
