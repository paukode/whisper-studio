"""The dispatcher tool: one fixed tool that calls any tool of the session.

The tools array is at the front of every request, so a change to it costs the
provider's prompt cache for the system prompt and the whole conversation. The
array therefore stays as it was at the start of the turn, and a tool the model
finds mid-turn (tool_search returns its schema as an ordinary tool result) is
called through ``use_tool``: the target's name and its arguments.

A dispatcher call never runs as itself. ``resolve_calls`` turns it into the
real call at the entry of the tool batch (server/tool_executor.py), before any
lifecycle step, so the agent scope, hooks, plan mode, approvals, the loop
guard, the concurrency grouping, the executors, the result caps and the
skill_result frame all see the real tool name and the real input. The
assistant message keeps the call as the model emitted it (the provider pairs
it with its result), so code that reads tool calls out of the conversation
uses ``resolved_call`` to see the real tool there too.

This module imports nothing from the app but server.tool_inputs, so any reader
(the gate, memory, file state, an agent's journal) can import it.
"""

from __future__ import annotations

import json

from server.tool_inputs import ToolInputError, _label, parse_tool_arguments

DISPATCH_TOOL_NAME = "use_tool"

DISPATCH_TOOL = {
    "name": DISPATCH_TOOL_NAME,
    "description": (
        "Call a tool that is not in your tool list. tool_search returns a "
        "tool's name, description and input_schema; pass that name here with "
        "`arguments` that follow the schema. The call runs as the named tool, "
        "with the same checks and the same result as a direct call. A tool "
        "that is in your tool list is called directly."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The exact name of the tool to call, as tool_search returned it",
            },
            "arguments": {
                "type": "object",
                "description": (
                    "The arguments of that tool, as its input_schema defines them. "
                    "Leave out only for a tool that takes no arguments."
                ),
            },
        },
        "required": ["name"],
    },
}


def _target(given) -> tuple[str, dict] | None:
    """The tool and the arguments a dispatcher input names, or None when it
    names no tool, names the dispatcher, or its arguments are not an object."""
    if not isinstance(given, dict):
        return None
    name = given.get("name")
    if not isinstance(name, str) or not name.strip() or name == DISPATCH_TOOL_NAME:
        return None
    arguments = given.get("arguments", {})
    if isinstance(arguments, str):
        # Some models send the nested object as a JSON string.
        try:
            arguments = parse_tool_arguments(arguments, name)
        except ToolInputError:
            return None
    if not isinstance(arguments, dict):
        return None
    return name, arguments


def resolved_call(block: dict) -> tuple[str, dict]:
    """The real tool name and input of a tool call read from the conversation.

    A direct call is returned as it is. A dispatcher call returns the tool it
    named and that tool's arguments. A dispatcher call that named no tool (it
    was refused when it ran) stays a dispatcher call."""
    name = str(block.get("name") or "") if isinstance(block, dict) else ""
    given = block.get("input") if isinstance(block, dict) else None
    if name == DISPATCH_TOOL_NAME:
        target = _target(given)
        if target is not None:
            return target
    return name, given if isinstance(given, dict) else {}


def resolved_name(block: dict) -> str:
    """The real tool name of a tool call read from the conversation."""
    return resolved_call(block)[0]


def resolve_calls(tool_uses: list[dict], schemas: dict) -> tuple[list[dict], dict[str, str], set]:
    """Replace every dispatcher call of a round with the call it stands for.

    Returns (calls, refused, dispatched). ``calls`` has one entry per input
    call, in order and with the same ids. ``refused`` maps the id of a
    dispatcher call that names no tool of ``schemas`` (the tools of this
    session, or of this agent run) to the reason; that call stays a
    dispatcher call and must not run. ``dispatched`` holds the ids of the
    calls that were resolved."""
    calls: list[dict] = []
    refused: dict[str, str] = {}
    dispatched: set = set()
    for call in tool_uses:
        if call.get("name") != DISPATCH_TOOL_NAME:
            calls.append(call)
            continue
        given = call.get("input")
        target = _target(given)
        named = given.get("name") if isinstance(given, dict) else None
        if named == DISPATCH_TOOL_NAME:
            reason = f"{DISPATCH_TOOL_NAME} cannot call itself. Name the tool you want to run."
        elif target is None:
            reason = (
                f"{DISPATCH_TOOL_NAME} needs `name` (the tool to call, a string) and "
                "`arguments` (that tool's arguments, a JSON object)."
            )
        elif target[0] not in schemas:
            reason = (
                f"'{_label(target[0])}' is not a tool you can call here. Find the exact "
                "name with tool_search."
            )
        else:
            calls.append({**call, "name": target[0], "input": target[1]})
            dispatched.add(call.get("id"))
            continue
        calls.append(call)
        refused[call.get("id")] = reason
    return calls, refused, dispatched


def uses_dispatcher(model_key: str | None) -> bool:
    """True when the model calls a found tool through the dispatcher: a GPT
    model on Bedrock and an on-device model. Their providers cannot add a
    tool to a request without changing its cached front (measured: the GPT
    endpoint accepts ``defer_loading`` and ignores it). A Claude model calls
    a found tool by its real name (server/chat/engine/claude_tools.py)."""
    from server.local.runtime import is_local_model
    from server.openai_bedrock.runtime import is_openai_model

    key = model_key or ""
    return is_local_model(key) or is_openai_model(key)


def call_now_hint(name: str, schemas: dict, listed: bool, dispatcher: bool = True) -> str:
    """The sentence that tells the model to call ``name`` in this round.
    ``listed`` says the tool is in the tools array. A tool that is not there
    is called through the dispatcher, and the sentence carries its schema, so
    the call needs no tool_search round first."""
    if listed or name not in schemas:
        return f"Call the `{name}` tool now."
    if not dispatcher:
        return (
            f"Find the `{name}` tool with tool_search (query `select:{name}`), then call `{name}`."
        )
    return (
        f"Call the `{name}` tool now through {DISPATCH_TOOL_NAME}: "
        f'{{"name": "{name}", "arguments": {{...}}}}. {schema_hint(name, schemas)}'
    )


def schema_hint(name: str, schemas: dict) -> str:
    """The sentence that gives a dispatched call's schema back after its
    arguments failed the check, so the model corrects the call in one round."""
    return (
        f"The input_schema of '{_label(name)}' is: "
        f"{json.dumps(schemas.get(name), ensure_ascii=False)}"
    )
