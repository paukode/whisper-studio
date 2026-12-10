"""
Agent registry: which agents run now or wait for a slot, for live messaging.

SendMessage reads it to know if an agent has a run that has not ended (the
message goes to its inbox: a running agent reads it in its next round, a
pending one in its first) or has none (the agent is resumed). ``schedule``
claims the next run of an agent, so two follow-ups give one resume, and
gives that run a generation: a number of its own. An agent id names the
conversation, not the run, so a run that ends and a resume that claims the
same id while the first one tidies up share the id. The ending run's
teardown acts only while ``owns`` says its generation still holds the claim
(server/tasks/agents.py, server/agents/runtime.py). The list
of jobs and the report of a run come from the task registry and the journal
(server/tasks/registry.py, server/agents/journal.py), not from here.
"""

import itertools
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
    # The run that holds this claim (AgentRegistry.schedule). In memory only.
    generation: int = 0


class AgentRegistry:
    """Thread-safe registry of active agents."""

    def __init__(self):
        self._agents: dict[str, AgentInfo] = {}
        self._lock = threading.Lock()
        self._generations = itertools.count(1)

    def register(
        self,
        agent_id: str,
        agent_type: str,
        task: str,
        *,
        parent_id: str | None = None,
        model: str | None = None,
        session_id: str = "",
        generation: int = 0,
    ) -> AgentInfo:
        """A run starts working. ``generation`` is the one its schedule gave;
        a run that was not scheduled (a blocking agent) gets a new one."""
        with self._lock:
            info = AgentInfo(
                agent_id=agent_id,
                agent_type=agent_type,
                parent_id=parent_id,
                task=task,
                model=model,
                session_id=session_id,
                generation=generation or next(self._generations),
            )
            self._agents[agent_id] = info
        return info

    def schedule(self, agent_id: str, agent_type: str, task: str, *, session_id: str = "") -> int:
        """Claim the next run of an agent that waits for a slot: the agent is
        ``pending`` until its run registers. Returns the generation of the
        claimed run (a positive number). 0 when a run of it is already
        scheduled or running, in one step under the lock: the caller leaves
        its message in that run's inbox and starts no second run."""
        with self._lock:
            info = self._agents.get(agent_id)
            if info is not None and is_active(info.status):
                return 0
            generation = next(self._generations)
            self._agents[agent_id] = AgentInfo(
                agent_id=agent_id,
                agent_type=agent_type,
                parent_id=None,
                task=task,
                status="pending",
                session_id=session_id,
                generation=generation,
            )
            return generation

    @staticmethod
    def _held(info: AgentInfo | None, generation: int) -> bool:
        # Generation 0: a caller that does not know its run (old call sites,
        # tests); it acts as before.
        return info is not None and (not generation or info.generation == generation)

    def owns(self, agent_id: str, generation: int) -> bool:
        """Whether the run of ``generation`` still holds the agent's claim: no
        later run has claimed the id since. Generation 0 always owns."""
        if not generation:
            return True
        with self._lock:
            return self._held(self._agents.get(agent_id), generation)

    def unschedule(self, agent_id: str, status: str, generation: int = 0) -> bool:
        """A scheduled run ended before it registered (a Stop while it waited,
        a failure before it started): the claim ends with ``status``. Only the
        claim of ``generation``: a later run's claim stays. True when it
        ended a claim."""
        with self._lock:
            info = self._agents.get(agent_id)
            if self._held(info, generation) and info.status == "pending":
                info.status = status
                info.completed_at = time.time()
                return True
            return False

    def update_status(self, agent_id: str, status: str, generation: int = 0) -> None:
        """Set the status of the run of ``generation``; a later run's claim
        is left as it is."""
        with self._lock:
            info = self._agents.get(agent_id)
            if self._held(info, generation):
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
