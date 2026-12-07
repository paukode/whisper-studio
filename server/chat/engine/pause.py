"""The unified paused-turn store.

One process-wide map of session_id -> paused conversation state, shared by
every provider path. A pause happens when a round's tool batch contains an
approval-gated tool or an AskUser: the engine stashes the canonical
messages plus placeholder tool_results, ends the stream, and the continuation
turn (approved_tool_result) restores from here.

In-memory by design: a backend restart drops in-flight pauses, which the
frontend already treats as a resettable state (chat ⋯ menu).
"""

# session_id -> {"messages": [...], "pending_tool_results": [...],
#                "provider": "anthropic" | "openai" | "local", ...}
paused_sessions: dict[str, dict] = {}


def answers_this_pause(paused: dict, tool_ids: list[str]) -> bool:
    """Every submitted answer or skip must belong to the batch that paused.
    A batch of questions can resume with only some of its questions answered."""
    pending = {b["tool_use_id"] for b in paused["pending_tool_results"]}
    return bool(tool_ids) and all(i and i in pending for i in tool_ids)
