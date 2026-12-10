"""Deferred-tool index: the compact catalog the model discovers tools from.

One line per deferred tool (name plus the first sentence of its description,
truncated), headed by a short instruction: find a tool with ToolSearch, call
it through the dispatcher (UseTool).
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


def build_deferred_index(
    deferred: list[dict], *, window_tokens: int | None = None, dispatcher: bool = True
) -> str:
    """The system-prompt block listing deferred tools and skills, or '' when
    none. ``window_tokens`` is the model's context window, which sets the
    budget of the skill listing (None: the fallback budget). ``dispatcher``
    says how this model calls a found tool (tool_dispatch.uses_dispatcher):
    through UseTool, or by the tool's own name."""
    if not deferred:
        return ""
    from server.skills import SKILLS, build_skill_listing

    # A skill only the user runs (disable-model-invocation) is not listed:
    # the model is not told it exists (server/skill_invoke.py).
    skills = [
        t
        for t in deferred
        if t["name"] in SKILLS and SKILLS[t["name"]].get("model_invocable", True)
    ]
    deferred = [t for t in deferred if t["name"] not in SKILLS]
    blocks = [
        _tool_lines(deferred, dispatcher),
        build_skill_listing(skills, window_tokens=window_tokens, dispatcher=dispatcher),
    ]
    return "\n\n".join(b for b in blocks if b)


HOW_TO_CALL_DISPATCHED = (
    "it returns each match's schema. Call a match with UseTool (the tool's name and its arguments)."
)
HOW_TO_CALL_DIRECT = "it loads each match. Then call a match by its name, like any other tool."


def _tool_lines(deferred: list[dict], dispatcher: bool = True) -> str:
    if not deferred:
        return ""
    lines = [
        "## Additional tools (not loaded)",
        "These tools exist but are not in your tool list. Call ToolSearch with "
        "a keyword query (or select:name1,name2 for exact names): "
        + (HOW_TO_CALL_DISPATCHED if dispatcher else HOW_TO_CALL_DIRECT),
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
