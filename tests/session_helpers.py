"""Helpers for tests that need a stored session."""

from server.infrastructure import sessions


def seed(session_id: str, *, title: str = "t", history=None, **fields) -> None:
    """Store a session with ``history`` as its chat history."""
    session = sessions.new_session(session_id, title=title, now="2026-01-01")
    session.chat_history = list(history or [])
    for name, value in fields.items():
        setattr(session, name, value)
    sessions.store_session(session)


def history_of(session_id: str) -> list:
    """The stored chat history of a session ([] when it is not stored)."""
    stored = sessions.load_session(session_id)
    return stored.chat_history if stored else []


def set_history(session_id: str, history: list) -> None:
    """Replace the stored chat history of a session."""

    def change(session):
        session.chat_history = list(history)

    assert sessions.update_session(session_id, change) is not None
