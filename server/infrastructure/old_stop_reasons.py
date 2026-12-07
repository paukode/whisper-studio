"""Give stored agent reports the stop reasons of the one job vocabulary.

Before the one job vocabulary (server/agents/outcome.py), an agent record
could name its stop reason 'turn_limit' or 'error'. Migrations 032, 034 and 035
convert the stored rows, and a session import converts the rows of the
imported file, all with ``convert_agent_reports``.
"""

# The stop reasons from before the one job vocabulary, and their new names.
OLD_STOP_REASONS = {"turn_limit": "round_limit", "error": "failed"}


def convert_agent_reports(row) -> bool:
    """Convert only the stored report fields of a chat row, in place.

    A workflow's arguments, its trace, and the model's own stop reason are
    not reports, even if their contents look exactly like agent records.
    """
    if not isinstance(row, dict):
        return False
    changed = False
    pending = [row.get("agentReport"), row.get("teamReports")]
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
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return changed
