"""What reaches a running agent, and when it read it.

A message to an agent (SendMessage, action agent) waits in the agent's inbox
(server/agents/messaging.py). The agent's turn reads the inbox at the start
of each round, as the chat turn reads its own
(server/chat/engine/midturn_inbox.py): each message is added to the last user
message, persisted like every other reminder, so the model reads it in that
round and the token prefix never forks. The round and the time it was read
go into the agent's record (a ``message_read`` event) and the run's notes. A
message that arrives after the last round is named in the notes as not
read.

A follow-up resumes a stopped agent through the same inbox: the stored
messages get an interrupted result for each call left open
(server/agents/run_clock.py), and the first round adds the follow-up once.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from server.agents.messaging import AgentMessage, message_bus

FOLLOW_UP_HEAD = "[Follow-up from the caller after this run stopped]"


def _sender(msg: AgentMessage) -> str:
    return "the caller" if msg.from_id == "main" else f"agent {msg.from_id}"


def message_text(msg: AgentMessage) -> str:
    """How a message reads to the agent's model."""
    if msg.follow_up:
        return f"{FOLLOW_UP_HEAD} (message {msg.message_id})\n{msg.content}"
    return (
        f"[Message {msg.message_id} from {_sender(msg)}, sent while you were working. "
        f"Take it into account as you continue the task.]\n{msg.content}"
    )


def _clock(at: float) -> str:
    return time.strftime("%H:%M:%S UTC", time.gmtime(at))


class AgentInbox:
    """The inbox of one agent run. ``read`` drains it for a round; ``note``
    is the run's account of what it read and what it did not."""

    def __init__(self, agent_id: str, record: Callable[..., object] | None = None):
        self._agent_id = agent_id
        self._record = record
        self.read_log: list[AgentMessage] = []

    def read(self, round_num: int) -> list[str]:
        """The texts of the messages waiting for this run, marked as read in
        round ``round_num`` (0-based)."""
        texts: list[str] = []
        for msg in message_bus.receive(self._agent_id):
            msg.read_at = time.time()
            msg.read_round = round_num + 1
            self.read_log.append(msg)
            if self._record is not None:
                self._record(
                    "message_read",
                    message_id=msg.message_id,
                    from_id=msg.from_id,
                    read_round=msg.read_round,
                    read_at=msg.read_at,
                )
            texts.append(message_text(msg))
        return texts

    def note(self) -> str:
        """The run's note about its messages (server/agents/run_result.py
        keeps it apart from the report): each message read, with its round
        and time, then each message that came after the last round. Empty
        when the run got no message."""
        unread = message_bus.receive(self._agent_id)
        if not self.read_log and not unread:
            return ""
        lines = ["[Messages]"]
        for msg in self.read_log:
            lines.append(
                f"- {msg.message_id} from {_sender(msg)}: read in round {msg.read_round} "
                f"at {_clock(msg.read_at or 0.0)}"
            )
        for msg in unread:
            lines.append(f"- {msg.message_id} from {_sender(msg)}: not read, the run ended first")
        return "\n".join(lines)
