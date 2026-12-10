"""Approval cards for a background agent started from a chat.

A background agent runs while no turn of its chat streams, so a gated call
cannot pause a turn on a card. A background agent that the chat started
asks in that chat (server/tool_approvals.py):

- The gate decides the call by the chat's permission mode, the mode the
  composer shows when the call is made. A call the mode allows runs; a call
  the mode refuses is refused.
- A call that needs a person gets a card under the chat's session id
  (server/approval/cards.py). The card goes out on the session events stream
  (``agent_approval``, with the agent's id and name) and the call waits.
- Yes runs the action, as a card's Yes does for a chat turn, and its result
  is the call's tool result. No gives the call a denial. The card offers no
  "Yes, all": the agent run does not read the chat's session memory.
- A run that ends while a card waits (Stop, its time limit) closes the card
  (``agent_approval_closed``). The time a card waits counts toward the run.
- A reset of the chat (server/chat/session_reset.py) settles the chat's
  waiting calls with a refusal and closes their cards: a card the reset
  forgot can no longer be answered, so no call waits on one.

The policy goes down with every delegation. ``asks_in_chat_scope`` is True
inside the run of an agent that asks and in everything that run starts (an
agent, a forked skill, a workflow): run_agent reads it, so the agents of an
agent that asks also ask in that chat, and a caller cannot leave the policy
out. The gate reads it too: a gated call that arrives inside such a run with
nowhere to ask is refused, never approved by the run itself.

Cron and headless runs keep their rules: a background agent that one of them
starts reads only, unless it has a worktree, and approves its own gated
calls.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from dataclasses import dataclass

from server.approval import cards

log = logging.getLogger("whisper-studio")

# True in the tool batch of the chat turn a person sends (TurnContext.
# midturn_inbox): a background agent started there asks in the chat. Set by
# server/chat/engine/tool_rounds.py.
started_from_chat: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "started_from_chat", default=False
)


# True inside the run of an agent whose gated calls a person decides, and in
# every run it starts: the approval policy goes down with a delegation, as the
# read-only scope does (server/agents/tool_access.py read_only_scope). Set by
# server/agents/runtime.py run_agent.
asks_in_chat_scope: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "asks_in_chat_scope", default=False
)

NOWHERE_TO_ASK = (
    "[Refused] This call did not run. A person in the chat decides the gated calls of "
    "this run, and this call has no card to ask with. Report this to the caller."
)


@dataclass(frozen=True)
class Asker:
    """Where a background agent asks: its chat, and who it is."""

    session_id: str
    agent_id: str
    agent_name: str


@dataclass(frozen=True)
class Answer:
    """What a waiting call gets back: Yes, or the text of why it did not run.
    ``closed`` is the reason its ``agent_approval_closed`` frame carries."""

    approved: bool
    refusal: str = ""
    closed: str = "answered"


@dataclass
class _Wait:
    future: asyncio.Future
    loop: asyncio.AbstractEventLoop
    event: dict

    def settle(self, answer: Answer) -> None:
        """Give the waiting call its answer, from any thread."""

        def _deliver() -> None:
            if not self.future.done():
                self.future.set_result(answer)

        self.loop.call_soon_threadsafe(_deliver)


_waits: dict[str, _Wait] = {}
_lock = threading.Lock()

STOPPED = "The agent stopped before the card was answered, so nothing ran."
ANSWER_IT = "This card belongs to a background agent: answer it with Yes or No on the card."


def denied_text(tool: str, summary: str) -> str:
    return f"[Denied] The user denied this {tool} call, so it did not run: {summary}"


def reset_text(tool: str, summary: str) -> str:
    return (
        f"[Denied] The chat was reset before the card of this {tool} call was "
        f"answered, so it did not run: {summary}"
    )


def _publish(session_id: str, kind: str, key: str, payload: dict) -> None:
    from server.agents.event_bus import event_bus

    try:
        event_bus.publish(session_id, {"type": kind, key: payload})
    except Exception as exc:  # noqa: BLE001 - the card still waits in pending()
        log.warning("agent approval %s: publish failed: %s", kind, exc)


async def ask(asker: Asker, card_id: str, request: dict) -> Answer:
    """Show the card ``card_id`` (its approval_request fields ``request``) in
    the agent's chat and wait for the answer: approved for Yes, else the
    refusal the call gets (No, or a reset of the chat). A cancelled run
    closes the card and raises CancelledError."""
    loop = asyncio.get_running_loop()
    event = {
        **request,
        "session_id": asker.session_id,
        "agent_id": asker.agent_id,
        "agent_name": asker.agent_name,
    }
    wait = _Wait(future=loop.create_future(), loop=loop, event=event)
    with _lock:
        _waits[card_id] = wait
    _publish(asker.session_id, "agent_approval", "agentApproval", event)
    closed = "answered"
    try:
        answer: Answer = await wait.future
        closed = answer.closed
        return answer
    except asyncio.CancelledError:
        closed = "stopped"
        raise
    finally:
        with _lock:
            _waits.pop(card_id, None)
        cards.finish(card_id)
        _publish(
            asker.session_id,
            "agent_approval_closed",
            "agentApprovalClosed",
            {"card_id": card_id, "agent_id": asker.agent_id, "reason": closed},
        )


def is_waiting(card_id: str) -> bool:
    with _lock:
        return card_id in _waits


def answer(card_id: str, approved: bool) -> str | None:
    """Give a waiting agent the person's answer. None when it was delivered,
    else why it could not be."""
    taken = cards.take(card_id)
    if isinstance(taken, str):
        return taken
    with _lock:
        wait = _waits.get(card_id)
    if wait is None:
        cards.finish(card_id)
        return STOPPED
    refusal = "" if approved else denied_text(wait.event["tool"], wait.event["summary"])
    wait.settle(Answer(approved, refusal))
    return None


def settle_session(session_id: str) -> int:
    """The chat ``session_id`` was reset: every call that waits on one of its
    cards gets a refusal now, and the card leaves ``pending`` at once.
    Returns how many calls waited."""
    with _lock:
        waits = [w for w in _waits.values() if w.event["session_id"] == session_id]
        for wait in waits:
            del _waits[wait.event["card_id"]]
    for wait in waits:
        refusal = reset_text(wait.event["tool"], wait.event["summary"])
        wait.settle(Answer(False, refusal, closed="reset"))
    return len(waits)


def pending(session_id: str | None = None) -> list[dict]:
    """The cards agents wait on, for a window that opens after they went out."""
    with _lock:
        waits = list(_waits.values())
    return [w.event for w in waits if session_id is None or w.event["session_id"] == session_id]
