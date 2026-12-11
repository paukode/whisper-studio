"""The approval branch of the tool gate, split out of server/tool_executor.py
(process_tool_results) along its topic so both files stay under the line
budget.

A tool that needs approval returns a ``[WS_APPROVAL]`` sentinel carrying JSON.
The frontend never sees the prefix: ``gate_approval`` reads the payload
against the ApprovalSpec registered for its action and either refuses it, runs
it inline, denies it by session rule, or emits the generic
``approval_request`` frame and pauses the turn. A pre-approved action runs
through ``_execute_ws_approval_inline``, the same ApprovalSpec executor the
card's Yes runs, so there is one execution path.
"""

from __future__ import annotations

import json
import logging
import time
from typing import NamedTuple

from server.approval import cards
from server.approval.markers import APPROVAL
from server.approval.spec import WORKSPACE_ROOT_KEY, ApprovalOutcome, turn_workspace_refusal
from server.auto_mode import classify_tool_call
from server.security import outside_content, secret_reads
from server.security.explainer import explain_permission
from server.security.permissions import (
    approval_floor,
    changes_app_config,
    decided_by,
    resolve_static_decision,
)
from server.utils import ndjson_dumps

log = logging.getLogger("whisper-studio")

# What the gate does with the call after gate_approval (ApprovalStep.kind).
REPLY = "reply"  # ``text`` is its answer as is: tool_result and frame, unbudgeted
OUTPUT = "output"  # ``text`` is its output from here on: budgeted and framed
PAUSE = "pause"  # an approval card went out: the turn pauses, no sibling runs
ASK = "ask"  # a person must decide and no card went out (raise_card=False)


class ApprovalStep(NamedTuple):
    kind: str
    text: str = ""
    # An inline run's ApprovalOutcome.model_note: appended to the tool result
    # after the budget, never shown in the activity row.
    model_note: str = ""
    card_id: str = ""  # the issued approval, if the turn paused


class CardFor(NamedTuple):
    """The card of an action that is one step of a larger call
    (server/preview/batch.py). Its Yes runs ``action`` with the step's own
    payload plus ``extra``; ``lead`` and ``tail`` go around the step's
    summary."""

    action: str
    extra: dict
    lead: str = ""
    tail: str = ""


async def _execute_ws_approval_inline(
    ws_parsed: dict, *, agent: bool = False, tool_use_id: str = ""
) -> ApprovalOutcome:
    """Run a pre-approved action through the same ApprovalSpec executor the
    UI's Yes button uses. Single execution path: no duplicated write/delete/
    command logic. Adding a new approval-required tool requires only a
    `register()` call, not a branch here. Returns the executor's outcome; the
    text the model reads is inline_result_text, and a write's stats ride on
    the outcome to the skill_result meta.

    `agent=True` marks the call as originating from a subagent's UNCONDITIONAL
    auto-approve path (server/agents/runtime.py): no human, no category gate.
    It stamps `__agent__` onto the payload so an executor can tell an
    unattended run. The chat/auto-mode caller
    leaves this False, because there a mode, a session answer, a rule or the
    auto-mode classifier authorised the action; every payload through here is
    stamped `__unreviewed__` (server.approval.spec.UNREVIEWED_KEY), since no
    person saw this exact action on a card, and an executor that confines
    what it runs reads that stamp (a command runs workspace-write confined
    unless a person approved it).

    `tool_use_id` is the call's id (ToolState.tool_id): a write keeps its edit
    under it for the diff dialog (server/workspace/edits.py)."""
    from server.approval import registry as approval_registry
    from server.approval.spec import UNREVIEWED_KEY

    action = ws_parsed.get("action", "")
    spec = approval_registry.get(action)
    if not spec:
        return ApprovalOutcome(
            ok=False, error=f"unknown action '{action}' (no ApprovalSpec registered)"
        )
    payload = spec.build_payload(ws_parsed)
    # Forward session_id if present in the original parsed payload so
    # executors that need it (worktree enter/exit) can read it.
    if "session_id" in ws_parsed and "session_id" not in payload:
        payload["session_id"] = ws_parsed["session_id"]
    # Stamp the origin and the call id AFTER build_payload (which whitelists
    # fields when payload_fields is set and would otherwise drop them).
    payload[UNREVIEWED_KEY] = True
    if agent:
        payload["__agent__"] = True
    if tool_use_id:
        payload["__tool_use_id__"] = tool_use_id
    try:
        return await spec.executor(payload)
    except Exception as e:  # noqa: BLE001
        return ApprovalOutcome(ok=False, error=f"Executor crashed: {e}")


async def _run_inline(state, ws_parsed: dict, *, agent: bool = False) -> ApprovalOutcome:
    """Run ``ws_parsed`` inline for ``state`` and keep what the meta needs:
    the write's stats, and the run's time added to the call's duration
    (route_tool only returned the sentinel; the action itself runs here)."""
    started = time.monotonic()
    try:
        outcome = await _execute_ws_approval_inline(
            ws_parsed, agent=agent, tool_use_id=state.tool_id
        )
    finally:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        state.duration_ms = (getattr(state, "duration_ms", None) or 0) + elapsed_ms
    state.stats = outcome.stats
    return outcome


def inline_result_text(action: str, outcome: ApprovalOutcome) -> str:
    """The tool result the model reads for an action the gate ran inline."""
    if outcome.ok:
        return outcome.output or f"[OK] {action}"
    # A command that ran and failed carries its output next to the exit code.
    # The frame of an outside error stays first, so the history shows it as
    # the app's frame (server/security/outside_content.py).
    error = outside_content.prefixed("Error: ", outcome.error or "unknown error")
    return f"{error}\n\n{outcome.output}" if outcome.output else error


def _bind_to_workspace(spec, state, ws_parsed: dict) -> str | None:
    """Stamp a workspace-bound payload with the root it was resolved against,
    then return why the turn may not run it now (or None).

    The root is the one taken when the tool returned (ToolState.ws_root); a
    state that never ran through execute_tool_batch falls back to the root
    the call works in now (the session's folder in a turn)."""
    if not spec.binds_workspace(ws_parsed):
        return None
    if getattr(state, "ws_root_taken", False):
        root = state.ws_root
    else:
        from server.workspace.state import connected_root

        root = connected_root()
    ws_parsed[WORKSPACE_ROOT_KEY] = root
    return turn_workspace_refusal(spec, ws_parsed)


def _explainer_input(spec, ws_parsed: dict, secret: str | None) -> dict:
    """What the risk explainer reads: the fields the card shows, never the
    server's own stamps. ``secret_access`` goes on only with a card that asks
    for that read, so the explainer never warns about a Keychain read the
    call did not ask for."""
    shown = spec.build_payload(ws_parsed)
    for key in list(shown):
        if key.startswith("__") or key in (WORKSPACE_ROOT_KEY, "session_id"):
            shown.pop(key)
    if secret != "ask":
        shown.pop(secret_reads.SECRET_ACCESS_KEY, None)
    return shown


def _settle_secret_access(spec, ws_parsed: dict, mode: str) -> str | None:
    """Settle the payload's credential-store read for ``mode``: None when the
    call asks for none, else "allow" | "ask" | "deny" (secret_reads.decision).
    bypassPermissions runs it with no card; every other mode with a person
    keeps the request for a person to decide; dontAsk refuses it."""
    key = secret_reads.SECRET_ACCESS_KEY
    asked = spec.category == secret_reads.SECRET_READ_CATEGORY or secret_reads.requested(ws_parsed)
    ws_parsed.pop(secret_reads.SECRET_READS_KEY, None)
    if not asked:
        ws_parsed.pop(key, None)
        return None
    ws_parsed[key] = True
    return secret_reads.decision(mode)


def card_category(category: str, secret: str | None, steer: bool) -> str:
    """The category a card shows and a session choice on it remembers."""
    if secret == "ask":
        return secret_reads.SECRET_READ_CATEGORY
    if steer:
        return outside_content.CHANGE_CATEGORY
    return category


def skill_refusal(name: str, why: str) -> str:
    """The result of a skill's first script run that no person can approve."""
    return (
        f"[Error] The command was NOT run. It runs a script of the skill '{name}', and the "
        f"first script of a skill needs a person's approval, but {why}. A person can "
        f"approve it once in a chat turn, or mark the skill as trusted in Settings, Skills."
    )


def tool_name_for_model(action: str) -> str:
    """How the text a model reads names the approval action ``action``.

    An action is a tool id (``Python``, ``Cron.create``) or an action
    that is no tool (``save_to_path``). A tool id is named as a model calls
    it (server/tool_surface.py); any other action keeps its name."""
    from server.tool_surface import mention

    return mention(action.removesuffix("_destructive"))


async def gate_approval(
    state,
    tool_output: str,
    sse_events: list[str],
    *,
    session_approvals: dict,
    config: dict | None,
    model_id: str,
    recent_messages: list[dict] | None,
    mode: str,
    session_id: str,
    cost_session_id: str,
    unattended: bool,
    card_for: CardFor | None = None,
    raise_card: bool = True,
    slot_token: float | None = None,
    ask_person=None,
) -> ApprovalStep:
    """Decide what happens to ``state``, whose output is the ``[WS_APPROVAL]``
    sentinel ``tool_output``. Frames it emits (ws_auto_applied,
    ws_folder_opened, auto_mode_breaker, approval_request) go on
    ``sse_events``; an action it runs inline adds its run time to
    ``state.duration_ms`` and leaves a write's diff stats on ``state.stats``,
    both for the skill_result meta. The keywords are
    process_tool_results' own (server/tool_executor.py).

    An action made of steps (ApprovalSpec.gate) hands each step back here.
    For a step, ``card_for`` names the card to raise in place of the step's
    own, and ``raise_card=False`` returns ASK where a card would go out.

    ``ask_person`` (server/approval/agent_asks.py Asker) is set for a
    background agent a chat started: the run is unattended, but a person in
    that chat decides its gated calls by the chat's permission mode, and the
    call waits on the card instead of pausing a turn."""
    from server.approval import registry as approval_registry

    ws_data = tool_output[len(APPROVAL) :]
    try:
        ws_parsed = json.loads(ws_data)
    except json.JSONDecodeError as e:
        log.error("Malformed [WS_APPROVAL] payload: %s", e)
        return ApprovalStep(REPLY, f"[Error] Malformed approval payload: {e}")
    action = ws_parsed.get("action", "")
    spec = approval_registry.get(action)
    if not spec:
        log.error("approval: no ApprovalSpec registered for action=%r, refusing", action)
        return ApprovalStep(
            REPLY,
            f"[Error] No approval registered for action {action!r}. "
            f"Refusing to run. Register an ApprovalSpec in server/approval/bootstrap.py.",
        )
    if spec.gate is not None:
        import functools

        return await spec.gate(
            state,
            ws_parsed,
            sse_events,
            gate_step=functools.partial(
                gate_approval,
                session_approvals=session_approvals,
                config=config,
                model_id=model_id,
                recent_messages=recent_messages,
                mode=mode,
                session_id=session_id,
                cost_session_id=cost_session_id,
                unattended=unattended,
                ask_person=ask_person,
                slot_token=slot_token,
            ),
            unattended=unattended,
        )
    # A workspace-bound payload is stamped with the root it was
    # resolved against, and refused if, since the tool ran, the user
    # let go of the turn's workspace or that root stopped being the
    # connected one: no card for it, and no pre-approved or unattended
    # run in the folder connected now. A card's Yes is checked against
    # the same stamp (approval.spec.stale_workspace_refusal).
    refusal = _bind_to_workspace(spec, state, ws_parsed)
    if refusal:
        return ApprovalStep(OUTPUT, refusal)
    # Reading the credential stores (server/security/secret_reads.py): the
    # one place a command's secret_access is settled. bypassPermissions runs
    # it with no card; every other mode with a person asks a person, until a
    # "Yes, all" or "Block" on the card settles it for the session; Don't ask
    # refuses it, and so does a run with no person to ask.
    # A background agent a chat started asks a person in that chat, by the
    # mode the chat has now (agent_asks.py); every other unattended run has
    # no person.
    if ask_person is not None:
        from server.security.permissions import get_mode

        mode, session_approvals = get_mode(), {}
    no_person = unattended and ask_person is None
    if no_person:
        from server.approval import agent_asks

        if agent_asks.asks_in_chat_scope.get():
            # The run's policy is to ask a person, and this call came with
            # nowhere to ask: a missing asker never turns into the run's own
            # approval.
            return ApprovalStep(OUTPUT, agent_asks.NOWHERE_TO_ASK)
    secret = _settle_secret_access(spec, ws_parsed, mode)
    if secret == "deny":
        return ApprovalStep(OUTPUT, secret_reads.REFUSED_DONT_ASK)
    if secret == "ask" and no_person:
        return ApprovalStep(OUTPUT, secret_reads.REFUSED_UNATTENDED)
    # A person's "Yes, all" or "Block" on a credential card holds for the
    # rest of the session (the user's rule of 2026-12-09).
    if secret == "ask":
        remembered = session_approvals.get(secret_reads.SECRET_READ_CATEGORY)
        if remembered == "deny":
            return ApprovalStep(OUTPUT, secret_reads.BLOCKED_IN_SESSION)
        if remembered == "allow":
            secret = "allow"
    # The first run of a skill's own script (server/skills.py): a person
    # decides it in every mode but bypassPermissions, and the card's Yes
    # trusts the skill, so its later scripts run with no card.
    from server.security.permissions import MODE_BYPASS, MODE_DONT_ASK
    from server.skills import SCRIPT_ACTIONS, command_runs_trusted_skill, untrusted_skill_of

    new_skill = None if mode == MODE_BYPASS else untrusted_skill_of(action, ws_parsed)
    if new_skill and mode == MODE_DONT_ASK:
        return ApprovalStep(OUTPUT, skill_refusal(new_skill, "the permission mode is Don't ask"))
    if new_skill and no_person:
        return ApprovalStep(OUTPUT, skill_refusal(new_skill, "this run has no person to ask"))
    # After the chat read text from outside the app
    # (server/security/outside_content.py), a change to the assistant's own
    # instructions asks a person in every mode but bypassPermissions (the
    # user's rule of 2026-12-09), and a WebFetch of a URL from nowhere waits
    # for the mode. Don't ask and a run with no person refuse both.
    sources = outside_content.read_outside(cost_session_id or session_id)
    steer = (
        bool(sources)
        and mode != MODE_BYPASS
        and outside_content.changes_instructions(action, spec.category, ws_parsed)
    )
    sends = spec.category == outside_content.SEND_CATEGORY
    held = outside_content.DONT_ASK if mode == MODE_DONT_ASK else ""
    held = held or (outside_content.NO_PERSON if no_person else "")
    if steer and held:
        return ApprovalStep(OUTPUT, outside_content.refused_change(action, held))
    if sends and held:
        return ApprovalStep(OUTPUT, outside_content.refused_fetch(str(ws_parsed.get("url")), held))
    if steer:
        remembered = session_approvals.get(outside_content.CHANGE_CATEGORY)
        if remembered == "deny":
            return ApprovalStep(
                OUTPUT, outside_content.refused_change(action, outside_content.BLOCKED_IN_SESSION)
            )
        steer = remembered != "allow"
    lead = outside_content.card_lead(sources) if steer else ""
    if no_person:
        # A write to the app's own grant or config files follows the permission
        # mode (the app-config table), so a person decides it. An unattended
        # run has none, so it is refused rather than auto-approved.
        if changes_app_config(spec.category, ws_parsed):
            return ApprovalStep(
                OUTPUT,
                "[Error] A write to the app's own grant or config files needs a "
                "person's approval, and this run has no person to ask. Ask the "
                "top-level session, where a person can approve it, to make this change.",
            )
        # Unattended (agent) turns auto-approve unconditionally: no
        # human, no classifier, no category gate. Mirrors the
        # pre-migration server/agents/runtime.py inline handling
        # exactly (agent=True stamps the payload so high-blast-radius
        # executors can still refuse to run unattended).
        outcome = await _run_inline(state, ws_parsed, agent=True)
        sse_events.append(ndjson_dumps({"ws_auto_applied": ws_parsed}))
        return ApprovalStep(OUTPUT, inline_result_text(action, outcome), outcome.model_note or "")

    category = spec.category

    log.info(
        "approval: action=%s category=%s %s",
        action,
        category,
        decided_by(mode, session_approvals),
    )

    # A trusted folder skill runs its own scripts with no card. Scoped to the
    # skill's own files; validate_command still applied upstream.
    auto_allow_trusted = action in SCRIPT_ACTIONS and command_runs_trusted_skill(
        ws_parsed.get("command", "")
    )

    # Precedence: the hard floors (MCP-approve, and
    # outside bypass a delete outside the workspace and a visible terminal
    # run), app storage, bypassPermissions (allows the rest,
    # anywhere), trusted skill, session approvals, approved launch.json
    # preview (allow), dontAsk, acceptEdits, auto (classifier), ask. See
    # server.security.permissions.resolve_static_decision.
    if secret == "ask" or new_skill or steer:
        # Not the classifier or a session approval: a person.
        decision = "ask"
    else:
        from server.skill_invoke import allows as skill_allows

        decision = resolve_static_decision(
            state.tool_name,
            ws_parsed,
            category,
            session_approvals,
            mode,
            auto_allow_trusted,
            # ``session_id`` is the turn scope here (process_tool_results).
            skill_allowed=bool(skill_allows(session_id, state.tool_name, ws_parsed)),
        )
    if decision is None:
        # mode == "auto" and nothing else resolved it: selecting the
        # Auto permission mode IS the opt-in, so the classifier runs
        # here with no separate enable flag. Only actions that actually
        # need approval reach this point (read-only tools resolve
        # earlier). model_id is empty for the offline local-model path,
        # which must stay Bedrock-free and falls back to asking.
        cfg = config or {}
        if model_id:
            from server.security.permissions import (
                is_auto_mode_tripped,
                record_classifier_verdict,
            )

            if session_id and is_auto_mode_tripped(session_id):
                # Circuit breaker already tripped this turn (see
                # record_classifier_verdict below): stop consulting
                # the classifier and ask for every remaining
                # approval-gated call until the user resumes auto
                # mode (POST /api/permissions/auto-mode/resume) or a
                # new turn starts.
                decision = "ask"
            else:
                verdict = await classify_tool_call(
                    state.tool_name,
                    ws_parsed,
                    cfg,
                    recent_messages=recent_messages or [],
                    session_id=cost_session_id,
                )
                decision = "allow" if verdict.get("decision") == "allow" else "ask"
                if session_id:
                    breaker = record_classifier_verdict(session_id, allowed=(decision == "allow"))
                    if breaker["tripped"]:
                        sse_events.append(
                            ndjson_dumps({"auto_mode_breaker": {"reason": breaker["reason"]}})
                        )
        else:
            decision = "ask"

    if decision == "allow":
        # The auto-mode classifier may have awaited since the
        # check above. A disconnect or a switch in that window
        # refuses here, before a payload meant for the old root
        # runs in the folder connected now.
        late_refusal = turn_workspace_refusal(spec, ws_parsed)
        if late_refusal:
            return ApprovalStep(OUTPUT, late_refusal)
        # Pre-approved: execute inline and return result to LLM
        log.info("approval: executing inline (pre-approved)")
        from server.workspace import get_workspace_path

        ws_before = get_workspace_path()
        outcome = await _run_inline(state, ws_parsed)
        # Auto-applied event keeps the file tree / editor in sync.
        sse_events.append(ndjson_dumps({"ws_auto_applied": ws_parsed}))
        # If the action switched the workspace (OpenFolder), tell the frontend to open the panel. Detected by
        # diffing the connected path, the same generic signal the
        # manual approval route uses, so no per-action branch here.
        ws_after = get_workspace_path()
        if ws_after and ws_after != ws_before:
            sse_events.append(ndjson_dumps({"ws_folder_opened": ws_after}))
        return ApprovalStep(OUTPUT, inline_result_text(action, outcome), outcome.model_note or "")
    if decision == "deny":
        path = ws_parsed.get("path", ws_parsed.get("command", ""))
        return ApprovalStep(REPLY, f"[Denied by session rule] {action}: {path}, blocked by user.")

    if not raise_card:
        return ApprovalStep(ASK)
    if ask_person is not None:
        return await _ask_in_chat(ask_person, state, spec, ws_parsed, secret, new_skill, lead)

    # Fetch risk explanation (3s timeout inside explain_permission)
    explanation = None
    if config and model_id:
        explanation = await explain_permission(
            tool_name=state.tool_name,
            tool_input=_explainer_input(spec, ws_parsed, secret),
            recent_messages=recent_messages or [],
            config=config,
            session_id=cost_session_id,
        )

    # The explanation can take seconds. A disconnect or a
    # switch meanwhile refuses the call here, rather than
    # pausing the turn on a card whose Yes would be refused.
    late_refusal = turn_workspace_refusal(spec, ws_parsed)
    if late_refusal:
        return ApprovalStep(OUTPUT, late_refusal)

    # Build the generic approval_request event from the spec.
    # No more per-action shape: the frontend reads `preview`
    # and picks one of four renderers (diff/command/list/text).
    payload = spec.build_payload(ws_parsed)
    summary = spec.render_summary(ws_parsed)
    if secret == "ask" and spec.category != secret_reads.SECRET_READ_CATEGORY:
        summary = f"READS THE KEYCHAIN AND CREDENTIAL STORES: {summary}"
    if new_skill:
        summary = (
            f"FIRST SCRIPT OF THE SKILL {new_skill}. Yes also lets this skill run "
            f"its own scripts without asking again: {summary}"
        )
    summary = f"{lead}{summary}"
    # The card's Yes runs exactly this action and payload, once: the server
    # keeps them under the card's id (server/approval/cards.py) and never runs
    # a payload a client posts back.
    card_action = action
    if card_for is not None:
        card_action = card_for.action
        payload = {**payload, **card_for.extra}
        summary = f"{card_for.lead}{summary}{card_for.tail}"
    # A Clear during the permission check must not leave a runnable card
    # behind. The tool round will discard this pause when it sees the lost slot.
    from server.chat import stream_slot

    if slot_token is not None and not stream_slot.owns(cost_session_id, slot_token):
        return ApprovalStep(PAUSE)
    card_id = cards.issue(
        session_id=cost_session_id, action=card_action, payload=payload, tool_use_id=state.tool_id
    )
    event = {
        "approval_request": {
            "card_id": card_id,
            "tool_use_id": state.tool_id,
            "action": card_action,
            # What the model calls this tool. The UI puts it in the text the
            # model reads when the person answers the card.
            "tool": tool_name_for_model(card_action),
            # A credential read or an instruction change has its own
            # category, so the card's "Yes, all" and "Block" cover only it.
            "category": card_category(category, secret, steer),
            "preview": spec.preview,
            "summary": summary,
            "payload": payload,
            "risk_hint": spec.risk_hint,
            "explanation": explanation,
            # A hard floor asks every time, whatever the
            # session remembers, so the card must not offer
            # "Yes, all" / "Block" for it. A write to the app's own
            # grant or config files is the same: it never falls under a
            # blanket "yes for all writes", so the card must not offer it.
            "always_asks": (
                bool(new_skill)
                or approval_floor(state.tool_name, ws_parsed, category, mode) is not None
                or changes_app_config(category, ws_parsed)
            ),
        }
    }
    sse_events.append(ndjson_dumps(event))

    # Pause the stream. All approval actions (command, write,
    # create, delete) wait for the user. After approval, the
    # frontend sends a new /api/chat turn carrying the real
    # tool_result so the LLM resumes with truthful state.
    return ApprovalStep(PAUSE, card_id=card_id)


async def _ask_in_chat(
    asker, state, spec, ws_parsed: dict, secret, new_skill, lead: str = ""
) -> ApprovalStep:
    """A background agent's card in its chat (server/approval/agent_asks.py):
    the call waits for the answer. Yes runs the action as a card's Yes does
    and trusts a new skill; No denies the call."""
    from server import skills
    from server.approval import agent_asks

    action = ws_parsed.get("action", "")
    payload = spec.build_payload(ws_parsed)
    summary = spec.render_summary(ws_parsed)
    if secret == "ask" and spec.category != secret_reads.SECRET_READ_CATEGORY:
        summary = f"READS THE KEYCHAIN AND CREDENTIAL STORES: {summary}"
    if new_skill:
        summary = (
            f"FIRST SCRIPT OF THE SKILL {new_skill}. Yes also lets this skill run "
            f"its own scripts without asking again: {summary}"
        )
    summary = f"{lead}{summary}"
    card_id = cards.issue(
        session_id=asker.session_id, action=action, payload=payload, tool_use_id=state.tool_id
    )
    request = {
        "card_id": card_id,
        "tool_use_id": state.tool_id,
        "action": action,
        "tool": tool_name_for_model(action),
        "category": spec.category,
        "preview": spec.preview,
        "summary": summary,
        "payload": payload,
        "risk_hint": spec.risk_hint,
        "explanation": None,
        # The agent run does not read the chat's "Yes, all" memory.
        "always_asks": True,
    }
    answer = await agent_asks.ask(asker, card_id, request)
    if not answer.approved:
        return ApprovalStep(REPLY, answer.refusal)
    late_refusal = turn_workspace_refusal(spec, ws_parsed)
    if late_refusal:
        return ApprovalStep(OUTPUT, late_refusal)
    if new_skill:
        skills.trust(new_skill)
    outcome = await _run_card_yes(state, spec, ws_parsed, payload)
    return ApprovalStep(OUTPUT, inline_result_text(action, outcome), outcome.model_note or "")


async def _run_card_yes(state, spec, ws_parsed: dict, payload: dict) -> ApprovalOutcome:
    """Run the card payload ``payload`` after a person's Yes, where the call
    waits on the card (a background agent's). It takes the entry point of
    every card's Yes (execute_approved_by_human), so what the Yes makes the
    app remember (a launch config's pinned command) is remembered here too,
    and no origin stamp says an agent approved it. The run's time and a
    write's stats go on ``state``, as for an inline run.

    A run pinned to its own root (a worktree, a workflow's folder) acts
    there, whatever is connected: its payload goes without the stamp of the
    connected workspace, so a workspace change while the card waited does
    not make the Yes out of date. For a run that is not pinned, the caller
    checked the connected workspace in this same step."""
    from server.approval.spec import execute_approved_by_human
    from server.workspace.state import get_workspace_override

    payload = dict(payload)
    if get_workspace_override():
        payload.pop(WORKSPACE_ROOT_KEY, None)
    if "session_id" in ws_parsed and "session_id" not in payload:
        payload["session_id"] = ws_parsed["session_id"]
    if state.tool_id:
        payload["__tool_use_id__"] = state.tool_id
    started = time.monotonic()
    try:
        outcome = await execute_approved_by_human(spec, payload)
    except Exception as e:  # noqa: BLE001
        outcome = ApprovalOutcome(ok=False, error=f"Executor crashed: {e}")
    finally:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        state.duration_ms = (getattr(state, "duration_ms", None) or 0) + elapsed_ms
    state.stats = outcome.stats
    return outcome
