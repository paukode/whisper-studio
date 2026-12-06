"""
Agent registry: which agents run now or wait for a slot, for live messaging.

SendMessage reads it to know if an agent has a run that has not ended (the
message goes to its inbox: a running agent reads it in its next round, a
pending one in its first) or has none (the agent is resumed). ``schedule``
claims the next run of an agent, so two follow-ups give one resume. The list
of jobs and the report of a run come from the task registry and the journal
(server/tasks/registry.py, server/agents/journal.py), not from here.
"""

import threading
import time
from dataclasses import dataclass, field

from server.agents.outcome import END_STATES, is_active


@dataclass
class AgentInfo:
    """Tracked state for a running agent."""

    agent_id: str
    agent_type: str
    parent_id: str | None
    task: str
    # pending (scheduled, it waits for a slot), running, then an end state
    # (outcome.END_STATES).
    status: str = "running"
    created_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    model: str | None = None
    session_id: str = ""


class AgentRegistry:
    """Thread-safe registry of active agents."""

    def __init__(self):
        self._agents: dict[str, AgentInfo] = {}
        self._lock = threading.Lock()

    def register(
        self,
        agent_id: str,
        agent_type: str,
        task: str,
        *,
        parent_id: str | None = None,
        model: str | None = None,
        session_id: str = "",
    ) -> AgentInfo:
        info = AgentInfo(
            agent_id=agent_id,
            agent_type=agent_type,
            parent_id=parent_id,
            task=task,
            model=model,
            session_id=session_id,
        )
        with self._lock:
            self._agents[agent_id] = info
        return info

    def schedule(self, agent_id: str, agent_type: str, task: str, *, session_id: str = "") -> bool:
        """Claim the next run of an agent that waits for a slot: the agent is
        ``pending`` until its run registers. False when a run of it is already
        scheduled or running, in one step under the lock: the caller leaves
        its message in that run's inbox and starts no second run."""
        with self._lock:
            info = self._agents.get(agent_id)
            if info is not None and is_active(info.status):
                return False
            self._agents[agent_id] = AgentInfo(
                agent_id=agent_id,
                agent_type=agent_type,
                parent_id=None,
                task=task,
                status="pending",
                session_id=session_id,
            )
            return True

    def unschedule(self, agent_id: str, status: str) -> None:
        """A scheduled run ended before it registered (a Stop while it waited,
        a failure before it started): the claim ends with ``status``."""
        with self._lock:
            info = self._agents.get(agent_id)
            if info is not None and info.status == "pending":
                info.status = status
                info.completed_at = time.time()

    def update_status(self, agent_id: str, status: str) -> None:
        with self._lock:
            info = self._agents.get(agent_id)
            if info:
                info.status = status
                if status in END_STATES:
                    info.completed_at = time.time()

    def get(self, agent_id: str) -> AgentInfo | None:
        with self._lock:
            return self._agents.get(agent_id)

    def cleanup_completed(self, max_age_seconds: float = 3600) -> int:
        """Remove completed agents older than max_age_seconds."""
        cutoff = time.time() - max_age_seconds
        removed = 0
        with self._lock:
            to_remove = [
                aid
                for aid, info in self._agents.items()
                if info.status in END_STATES
                and info.completed_at is not None
                and info.completed_at < cutoff
            ]
            for aid in to_remove:
                del self._agents[aid]
                removed += 1
        return removed


# Singleton
agent_registry = AgentRegistry()
