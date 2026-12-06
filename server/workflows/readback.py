"""What the model reads back of a workflow run: a bounded answer.

The journal of a run holds the full text of every agent, and a script can
return all of it. An answer that carried the journal passed 400,000
characters for one status call, and the excerpt on the run's task cut the
return value at 4,000 characters with no way to read the rest. So a read of
a run (Workflow.status, Workflow.wait, Job.output on the run's task) gives:

- the run's state and spend;
- one line for each agent: its number, label, state, id and the first line
  of what it returned. Never an agent's transcript;
- the run's return value. Up to RETURN_VALUE_CAP characters it is in the
  answer as it is. Over that it goes through the result store
  (server/chat/result_store.py): the answer holds the size, the path of the
  saved copy and a preview, and the model reads the part it needs with the
  file tools. The file is named by the run, so every read of the same run
  names the same file and the value is saved one time.

The limits keep one answer under the cap of an ordinary tool result
(result_store.DEFAULT_CAP): AGENT_LINES lines of at most LABEL_CHARS +
OUTCOME_CHARS characters of text, and one return value.
"""

from __future__ import annotations

import json
from collections import Counter

from server.chat import result_store

# How much of an agent's label and of the first line of its text a line keeps.
LABEL_CHARS = 40
OUTCOME_CHARS = 120
# How many agents an answer lists: the last ones the run started. All of
# them are counted by state (``agent_states``).
AGENT_LINES = 100
# A return value up to this size, as text, is in the answer as it is.
RETURN_VALUE_CAP = result_store.SEARCH_CAP

# The states of an agent call that ended with its work done.
_FINISHED = ("completed", "cache_hit")

INCOMPLETE_NOTE = (
    "The agents marked incomplete stopped at a round, time or cost limit before "
    "they finished. Treat their results as partial and re-run the remainder."
)


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def first_line(text, limit: int = OUTCOME_CHARS) -> str:
    """The first line of ``text`` that says something, at most ``limit``
    characters."""
    for line in str(text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return _cut(line, limit)
    return ""


def agent_line(call: dict) -> str:
    """One agent call of a run (a row of manager.agent_call_rows) as a line."""
    state = str(call.get("status") or "running")
    reason = str(call.get("stop_reason") or "")
    if reason and state not in _FINISHED and reason != state:
        state = f"{state}: {reason}"
    label = _cut(" ".join(str(call.get("label") or "").split()), LABEL_CHARS)
    line = f"#{call.get('seq', '?')}" + (f" {label}" if label else "") + f" [{state}]"
    if call.get("agent_id"):
        line += f" agent {call['agent_id']}"
    outcome = first_line(call.get("outcome"))
    return f"{line}: {outcome}" if outcome else line


def value_text(value) -> str:
    """A return value as the text a file of it holds: a string as it is,
    anything else as JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _saved(session_id: str, run: dict, text: str) -> str:
    """The block that stands for a return value too large for the answer."""
    return result_store.save_result(
        session_id or run.get("session_id") or "",
        f"workflow-{run['run_id']}-result",
        "Workflow.status",
        text,
        f"over the limit of {RETURN_VALUE_CAP:,} for the return value of a workflow",
    )


def return_value(session_id: str, run: dict):
    """The return value of ``run`` for an answer: the value itself, or the
    block of its saved copy when its text is over RETURN_VALUE_CAP."""
    value = run.get("result")
    text = value_text(value)
    if len(text) <= RETURN_VALUE_CAP:
        return value
    return _saved(session_id, run, text)


def status_view(session_id: str, run: dict) -> dict:
    """The answer of a status read of ``run`` (a row of manager.get_run)."""
    calls = run.get("agent_calls") or []
    view = {
        "run_id": run["run_id"],
        "name": run.get("name", ""),
        "status": run.get("status"),
        "agents_spawned": run.get("agents_spawned", 0),
        "cost_usd": run.get("cost_usd", 0),
        "error": run.get("error", ""),
        "agent_states": dict(Counter(str(c.get("status") or "running") for c in calls)),
        "agents": [agent_line(c) for c in calls[-AGENT_LINES:]],
    }
    if len(calls) > AGENT_LINES:
        view["agents_not_listed"] = len(calls) - AGENT_LINES
    if any(c.get("status") == "incomplete" for c in calls):
        view["incomplete_note"] = INCOMPLETE_NOTE
    view["result"] = return_value(session_id, run)
    return view


def output_text(session_id: str, run: dict) -> str:
    """What Job.output returns for the task of ``run``: the headline numbers,
    then the error or the return value."""
    from server.workflows.manager import result_head

    calls = run.get("agent_calls") or []
    incomplete = sum(1 for c in calls if c.get("status") == "incomplete")
    head = result_head(str(run.get("status") or ""), {**run, "agents_incomplete": incomplete})
    if run.get("error"):
        return f"{head}\n\nError: {run['error']}"
    value = return_value(session_id, run)
    text = value if isinstance(value, str) else value_text(value)
    return f"{head}\n\nResult:\n{text}" if text else head
