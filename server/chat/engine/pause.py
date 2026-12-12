"""The unified paused-turn store.

One process-wide map of session_id -> paused conversation state, shared by
every provider path. A pause happens when a round's tool batch contains an
approval-gated tool or an AskUser: the engine stashes the canonical
messages plus placeholder tool_results, ends the stream, and the continuation
turn (approved_tool_result) restores from here.

In-memory by design: a backend restart drops in-flight pauses, which the
frontend already treats as a resettable state (the busy toast's Reset session).
"""

from uuid import uuid4

# session_id -> {"messages": [...], "pending_tool_results": [...],
#                "provider": "anthropic" | "openai" | "local", ...}
paused_sessions: dict[str, dict] = {}


def present_card(card_calls: dict[str, str], tool_id: str, payload: dict) -> dict:
    """Issue a question or folder card. Only this pause knows the provider call
    behind its public id. Approvals use the id their execution gate issued."""
    card_id = uuid4().hex
    card_calls[card_id] = tool_id
    return {**payload, "tool_use_id": card_id}
