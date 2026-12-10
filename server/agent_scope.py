"""Which agent the running code works for.

A chat turn runs with no agent scope. run_agent enters the agent's id for the
whole run, and everything the run dispatches inherits it: contextvars copy
into asyncio tasks and, through tool_router._submit, onto worker threads.

The state an agent keeps for itself is keyed by the session id and this
scope: its working directory (server/cwd_tracker.py), the files it read
(server/file_state.py) and its task list (server/tasks_tracker.py). A fresh
agent therefore starts with none of the chat's state, and nothing it does
changes the chat's state. A fork gets a copy of its caller's read state when
it starts (server/agents/fork.py), never a share of it.

A leaf module: it imports nothing from the server package.
"""

import contextvars

_SCOPE: contextvars.ContextVar[str | None] = contextvars.ContextVar("agent_scope", default=None)

# Joins the session id and the scope in a key. No session id contains it.
SEPARATOR = "\x00"


def current() -> str | None:
    """The id of the agent the running code works for, None in a chat turn."""
    return _SCOPE.get()


def enter(agent_id: str | None):
    """Make ``agent_id`` the scope of the current context. Returns the token
    for ``leave``."""
    return _SCOPE.set(agent_id)


def leave(token) -> None:
    _SCOPE.reset(token)


def key_for(session_id: str, scope: str | None) -> str:
    """The key of per-session state that belongs to ``scope``: the session
    id alone for the chat (None), the session id and the agent id for an
    agent."""
    return f"{session_id}{SEPARATOR}{scope}" if scope else session_id


def key(session_id: str) -> str:
    """The key of per-session state for the running code."""
    return key_for(session_id, current())


def of_session(stored_key: str, session_id: str) -> bool:
    """True when ``stored_key`` belongs to ``session_id``: the chat's own key
    or the key of one of its agents."""
    return stored_key == session_id or stored_key.startswith(session_id + SEPARATOR)
