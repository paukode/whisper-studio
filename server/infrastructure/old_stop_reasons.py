"""Give stored agent reports the stop reasons of the one job vocabulary.

Before the one job vocabulary (server/agents/outcome.py), an agent record
could name its stop reason 'turn_limit' or 'error'. Migrations 032 and 034
convert the stored rows, and a session import converts the rows of the
imported file, all with ``convert_agent_reports``.
"""

# The stop reasons from before the one job vocabulary, and their new names.
OLD_STOP_REASONS = {"turn_limit": "round_limit", "error": "failed"}


def convert_agent_reports(value) -> bool:
    """Rewrite the stop reason of every agent record nested in ``value``, in
    place. True on a change.

    A record of an agent names its agent (``agent_id`` or ``agent_type``);
    the stop reason of a model's reply is another vocabulary and stays. The
    input of a tool call (``toolUse[*].input``) is model text, for example
    the arguments of a workflow preview card, whose launch key hashes them:
    the walk never goes into it. Every other value is walked, so the agents
    of an ``agentReport`` and of ``teamReports`` convert.

    The walk uses a list, not recursion: a value that the JSON reader can
    parse is always walked to its end, at any depth."""
    changed = False
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            is_agent = "agent_id" in item or "agent_type" in item
            reason = item.get("stop_reason")
            # A stored stop reason can be a list or an object: only text is
            # looked up.
            if is_agent and isinstance(reason, str) and reason in OLD_STOP_REASONS:
                item["stop_reason"] = OLD_STOP_REASONS[reason]
                changed = True
            for key, child in item.items():
                if key == "toolUse" and isinstance(child, list):
                    for call in child:
                        if isinstance(call, dict):
                            pending.extend(v for k, v in call.items() if k != "input")
                        else:
                            pending.append(call)
                else:
                    pending.append(child)
        elif isinstance(item, list):
            pending.extend(item)
    return changed
