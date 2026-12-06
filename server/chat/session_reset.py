"""Drop a session's in-process turn state.

The reset route (POST /api/chat/sessions/{id}/reset, the escape hatch for a
wedged session) and every cut of the chat's versions
(server/infrastructure/session_versions_routes.py) run this: the stream slot
is freed, a paused approval turn is dropped, the session's approval cards are
forgotten so none runs after the reset, the calls of background agents that
wait on one of those cards get a refusal (server/approval/agent_asks.py), and
text queued for the running turn is cleared so it cannot surface in the next
one. In-process state only: it never touches the stored chat history.
"""

import logging

log = logging.getLogger("whisper-studio")


def reset_turn_state(session_id: str) -> dict:
    """Clear the session's turn state; says what was there."""
    from server.approval import agent_asks
    from server.approval import cards as approval_cards
    from server.chat import stream_slot
    from server.chat.engine import midturn_inbox
    from server.chat.engine.pause import paused_sessions

    cleared_stream = stream_slot.drop(session_id)
    cleared_paused = paused_sessions.pop(session_id, None) is not None
    cleared_cards = approval_cards.forget_session(session_id)
    # A forgotten card cannot be answered: the agent calls that wait on one
    # end here, with the cards.
    settled_waits = agent_asks.settle_session(session_id)
    midturn_inbox.clear(session_id)
    log.info(
        "Session %s reset (cleared_stream=%s, cleared_paused=%s, cleared_cards=%d, "
        "settled_agent_waits=%d)",
        session_id,
        cleared_stream,
        cleared_paused,
        cleared_cards,
        settled_waits,
    )
    return {
        "cleared_stream": cleared_stream,
        "cleared_paused": cleared_paused,
        "cleared_cards": cleared_cards,
    }
