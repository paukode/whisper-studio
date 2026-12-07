"""
The inbox of each agent: the messages sent to it and not read yet.

SendMessage (action agent) queues a message here and replies with its id.
The agent's turn reads its inbox at the start of each round
(server/agents/inbox.py), so a message reaches the running agent in its next
round. A follow-up that resumes a stopped agent goes through the same inbox.
"""

import threading
import time
import uuid
from dataclasses import dataclass, field


def _message_id() -> str:
    return f"msg-{uuid.uuid4().hex[:8]}"


@dataclass
class AgentMessage:
    """A message to an agent. ``read_at`` and ``read_round`` are set when the
    agent's turn reads it. ``follow_up`` marks the message that resumed a
    stopped agent."""

    from_id: str
    to_id: str  # "*" for broadcast
    content: str
    timestamp: float = field(default_factory=time.time)
    message_id: str = field(default_factory=_message_id)
    follow_up: bool = False
    read_at: float | None = None
    read_round: int | None = None


class MessageBus:
    """Thread-safe message bus for inter-agent communication."""

    def __init__(self):
        self._mailboxes: dict[str, list[AgentMessage]] = {}
        # agent_id -> owning chat session
        self._sessions: dict[str, str] = {}
        self._lock = threading.Lock()

    def send(
        self, from_id: str, to_id: str, content: str, *, follow_up: bool = False
    ) -> AgentMessage:
        """Queue a message for one agent and return it (with its id)."""
        msg = AgentMessage(from_id=from_id, to_id=to_id, content=content, follow_up=follow_up)
        with self._lock:
            if to_id not in self._mailboxes:
                self._mailboxes[to_id] = []
            self._mailboxes[to_id].append(msg)
        return msg

    def broadcast(self, from_id: str, content: str, session_id: str) -> list[AgentMessage]:
        """Queue a message for every other mailbox of ``session_id``: a
        broadcast from one session never reaches another session's agents.
        Returns the queued messages, one per agent."""
        sent: list[AgentMessage] = []
        with self._lock:
            targets = [aid for aid in self._mailboxes if self._sessions.get(aid, "") == session_id]
            for aid in targets:
                if aid == from_id:
                    continue
                msg = AgentMessage(from_id=from_id, to_id=aid, content=content)
                self._mailboxes[aid].append(msg)
                sent.append(msg)
        return sent

    def receive(self, agent_id: str) -> list[AgentMessage]:
        """Receive and consume all pending messages for an agent."""
        with self._lock:
            messages = self._mailboxes.get(agent_id, [])
            self._mailboxes[agent_id] = []
            return list(messages)

    def discard(self, agent_id: str, message_id: str) -> None:
        """Take one queued message back out of an agent's inbox."""
        with self._lock:
            box = self._mailboxes.get(agent_id)
            if box is not None:
                box[:] = [m for m in box if m.message_id != message_id]

    def create_mailbox(self, agent_id: str, session_id: str = "") -> None:
        with self._lock:
            if agent_id not in self._mailboxes:
                self._mailboxes[agent_id] = []
            if session_id:
                self._sessions[agent_id] = session_id

    def delete_mailbox(self, agent_id: str) -> None:
        with self._lock:
            self._mailboxes.pop(agent_id, None)
            self._sessions.pop(agent_id, None)


# Singleton
message_bus = MessageBus()
