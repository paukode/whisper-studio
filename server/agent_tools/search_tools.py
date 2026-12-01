"""Executor for tool_search: finds tools in the full catalog and returns what
the model needs to call them now.

The result is an ordinary tool result at the end of the conversation: each
match's name, description and input schema. The tools array of the running
turn does not change (that would cost the prompt cache for the whole
conversation), so the model calls a match through the dispatcher (use_tool,
server/tool_dispatch.py) in the same turn. A match is also recorded as found
for the session, and the next turn's tools array carries it
(server/chat/tool_activation.py).
"""

import json

from server.tool_dispatch import DISPATCH_TOOL_NAME

# One result stays under the search result cap (server/chat/result_store.py,
# SEARCH_CAP, 20,000 characters): at most FULL_MAX matches come back with
# their whole description and schema, within FULL_CHARS_MAX characters
# together (the first match always in full); the next BRIEF_MAX are listed by
# name with one line each, and a narrower search returns their schemas.
FULL_MAX = 5
FULL_CHARS_MAX = 14_000
BRIEF_MAX = 20
_BRIEF_CHARS = 100

_HOW_TO_CALL = (
    f"Call a match now with {DISPATCH_TOOL_NAME}: "
    '{"name": "<tool name>", "arguments": {...}}, with arguments that follow '
    "its input_schema. A tool that is already in your tool list is called "
    "directly. The tools in next_turn are in your tool list from your next turn."
)


def _first_line(text: str) -> str:
    line = (text or "").strip().split("\n")[0]
    return line if len(line) <= _BRIEF_CHARS else line[: _BRIEF_CHARS - 3].rstrip() + "..."


def _matches(raw_query: str, all_tools: list, max_results: int) -> list[dict]:
    if raw_query.lower().startswith("select:"):
        wanted = [n.strip() for n in raw_query[len("select:") :].split(",") if n.strip()]
        by_name = {t.get("name", ""): t for t in all_tools}
        return [by_name[n] for n in dict.fromkeys(wanted) if n in by_name]
    words = raw_query.lower().split()
    scored = []
    for tool in all_tools:
        name = tool.get("name", "")
        desc = tool.get("description", "")
        score = 0
        for word in words:
            if word in name.lower():
                score += 3
            if word in desc.lower():
                score += 1
        if score > 0:
            scored.append((score, name, tool))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [t for _, _, t in scored[:max_results]]


def execute_tool_search(tool_input: dict, all_tools: list, session_id: str = "") -> str:
    """Search ``all_tools`` (the full catalog, or an agent's entitlement).

    Query forms: plain keywords (ranked), or ``select:name1,name2`` for exact
    names. Matches return their description and input_schema, and the result
    says how to call them in this turn. Unless ``activate=false``, the
    matches returned in full are recorded as found under ``session_id``, so
    the next turn advertises them.
    """
    raw_query = (tool_input.get("query") or "").strip()
    max_results = int(tool_input.get("max_results", 8))
    do_activate = tool_input.get("activate", True) is not False

    matched = _matches(raw_query, all_tools, max_results)

    full: list[dict] = []
    brief: list[dict] = []
    used = 0
    for tool in matched:
        entry = {
            "name": tool.get("name", ""),
            "description": tool.get("description", ""),
            "input_schema": tool.get("input_schema"),
        }
        size = len(json.dumps(entry, ensure_ascii=False))
        if not full or (len(full) < FULL_MAX and used + size <= FULL_CHARS_MAX and not brief):
            full.append(entry)
            used += size
        elif len(brief) < BRIEF_MAX:
            brief.append({"name": entry["name"], "description": _first_line(entry["description"])})

    out: dict = {"query": raw_query, "matches": full}
    if brief:
        out["more"] = brief
        out["more_note"] = (
            "Listed by name only. Search again with select:<name> for the schema of one."
        )
    omitted = len(matched) - len(full) - len(brief)
    if omitted > 0:
        out["not_listed"] = omitted
    out["total_tools"] = len(all_tools)
    if full:
        out["how_to_call"] = _HOW_TO_CALL
        if do_activate and session_id:
            from server.chat.tool_activation import activate

            added = activate(session_id, [e["name"] for e in full])
            if added:
                out["next_turn"] = added
    return json.dumps(out, ensure_ascii=False)
