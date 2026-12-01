"""Deferred-tool index: the compact catalog the model discovers tools from.

One line per deferred tool (name plus the first sentence of its description,
truncated), headed by a short instruction: find a tool with tool_search, call
it in the same turn through the dispatcher (use_tool).
Deferred skills are listed after the tools in a block of their own, with a
character budget set by the model's context window
(server.skills.build_skill_listing).
Deterministic (sorted) so it lives in the prompt-cached static block without
churning the prefix; the index only changes when the catalog itself changes,
which busts the tools cache block anyway.
"""

import json


def _first_sentence(text: str, limit: int = 100) -> str:
    s = (text or "").strip().split("\n")[0]
    for stop in (". ", "; "):
        idx = s.find(stop)
        if idx > 0:
            s = s[: idx + 1]
            break
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def build_deferred_index(deferred: list[dict], *, window_tokens: int | None = None) -> str:
    """The system-prompt block listing deferred tools and skills, or '' when
    none. ``window_tokens`` is the model's context window, which sets the
    budget of the skill listing (None: the fallback budget)."""
    if not deferred:
        return ""
    from server.skills import SKILLS, build_skill_listing

    skills = [t for t in deferred if t["name"] in SKILLS]
    deferred = [t for t in deferred if t["name"] not in SKILLS]
    blocks = [_tool_lines(deferred), build_skill_listing(skills, window_tokens=window_tokens)]
    return "\n\n".join(b for b in blocks if b)


def _tool_lines(deferred: list[dict]) -> str:
    if not deferred:
        return ""
    lines = [
        "## Additional tools (not loaded)",
        "These tools exist but are not in your tool list. Call tool_search with "
        "a keyword query (or select:name1,name2 for exact names): it returns each "
        "match's schema. Call a match in the same turn with use_tool (the tool's "
        "name and its arguments). From your next turn the tool is in your tool "
        "list and you call it directly.",
        "",
    ]
    for tool in sorted(deferred, key=lambda t: t["name"]):
        lines.append(f"- {tool['name']}: {_first_sentence(tool.get('description', ''))}")
    return "\n".join(lines)


def estimate_tool_tokens(tools: list[dict]) -> int:
    """Ballpark token cost of a tool list (4 chars per token heuristic)."""
    if not tools:
        return 0
    try:
        return len(json.dumps(tools)) // 4
    except (TypeError, ValueError):
        return 0
