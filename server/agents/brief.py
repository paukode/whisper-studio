"""The brief of an agent: what the caller writes and the text the agent reads.

An agent starts with no conversation. It knows only its brief, and the caller
sees only its final report. Both hand-overs lose detail, so the brief has a
free part and a fixed part:

- ``task`` is free text of any length: the goal and everything else the
  caller wants to say. Nothing limits what an agent can be asked to do.
- ``known``, ``scope`` and ``report`` are the parts a caller forgets most
  often. ``report`` is required, because a caller that does not say what it
  needs back gets a narration. ``known`` and ``scope`` are optional: a task
  may have nothing established and no limit.

``compose`` builds the one text the agent reads, the same for every model
(Claude, GPT, on-device), so the shape of a brief does not depend on how well
a model follows advice. The Agent tool uses these properties, from the chat
and from an agent that starts a child.
"""

from __future__ import annotations

from server.tool_inputs import ToolInputError

BRIEF_PROPERTIES: dict = {
    "task": {
        "type": "string",
        "description": (
            "The brief, written for someone who has seen nothing of this conversation: "
            "the goal, what it is for, what done looks like, and anything else the agent "
            "needs. Any length. "
            "Say whether the agent must change things or only find out."
        ),
    },
    "known": {
        "type": "string",
        "description": (
            "What you already know: facts you established, what you ruled out and why, "
            "the files, commands or pages to start from, and traps (a search hit that "
            "is not the thing). Write the facts out. The agent cannot see what you saw."
        ),
    },
    "scope": {
        "type": "string",
        "description": (
            "The limits: what the agent may change and what it must leave alone (files "
            "or folders, commits, new files, things other work depends on). Leave out "
            "when there is no limit."
        ),
    },
    "report": {
        "type": "string",
        "description": (
            "What you need back, in the form you will use it: the answer to which "
            "question, a list of changed files, a verdict, what it was not sure about. "
            "The report is all you get from the run."
        ),
    },
}
BRIEF_REQUIRED: tuple[str, ...] = ("task", "report")

# For the description of a tool that starts an agent.
BRIEF_GUIDE = (
    "The agent starts with no knowledge of this conversation: it has only the brief, "
    "and you get only its final report, which the user does not see. Both hand-overs "
    "lose detail, so delegate work that is worth it (independent parts that can run at "
    "the same time, a search or a check across many files whose result you need and "
    "whose file dumps you do not) and do yourself what a few tool calls settle. Put the "
    "facts in the brief, not a reference to them ('as we discussed' tells the agent "
    "nothing). Tell it to verify before it states something the brief did not give. "
    "Read the report as a claim: check what matters before you tell the user it is done."
)

_PARTS = (
    ("known", "What is already known"),
    ("scope", "Limits"),
    ("report", "Report back"),
)


def _text(given: dict, key: str) -> str:
    value = given.get(key)
    return value.strip() if isinstance(value, str) else ""


def compose(given: dict) -> str:
    """The brief the agent reads for the input ``given``: the task, then each
    part the caller gave under its heading. Raises ToolInputError when a
    required part is empty."""
    task = _text(given, "task")
    if not task:
        raise ToolInputError(
            "The agent was not started: `task` is empty. Write the brief for someone "
            "who has seen nothing of this conversation."
        )
    if not _text(given, "report"):
        raise ToolInputError(
            "The agent was not started: `report` is empty. Say what you need back from "
            "the agent, because its report is all you get from the run."
        )
    sections = [task]
    for key, heading in _PARTS:
        text = _text(given, key)
        if text:
            sections.append(f"## {heading}\n{text}")
    return "\n\n".join(sections)
