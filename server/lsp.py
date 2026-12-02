"""
The code-intelligence tool for the assistant: lsp_diagnostics.

Diagnostics run ruff on Python and the workspace's own ESLint on JS/TS, with
the commands server/code_tools resolves (the same ones Settings > Code tools
reports). It talks to no language server.
"""

import os

from server.code_tools import eslint, ruff
from server.code_tools.commands import JS_EXTENSIONS, PYTHON_EXTENSIONS

LSP_TOOLS = [
    {
        "name": "lsp_diagnostics",
        "description": (
            "[LSP] Lint a workspace file and return its errors and warnings: ruff for "
            "Python (the project's ruff config applies), the workspace's own ESLint for "
            "JS/TS. Use this to understand what's wrong before fixing code."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative file path in the workspace"},
            },
            "required": ["path"],
        },
    },
]


def execute_lsp_tool(tool_name: str, tool_input: dict) -> str:
    from server.workspace import _ws_validate_path, get_workspace_path

    ws = get_workspace_path()
    if not ws:
        return "No workspace connected."

    path = tool_input.get("path", "")
    full_path = os.path.join(ws, path)

    if not _ws_validate_path(full_path, ws) or not os.path.isfile(full_path):
        return f"File not found: {path}"

    ext = os.path.splitext(path)[1].lower()

    if tool_name == "lsp_diagnostics":
        if ext in PYTHON_EXTENSIONS:
            return ruff.check_file(ws, full_path, path)
        elif ext in JS_EXTENSIONS:
            return eslint.check_file(ws, full_path, path)
        else:
            size = os.path.getsize(full_path)
            return f"No LSP configured for {ext} files. File: {path} ({size} bytes, readable)."

    return f"Unknown LSP tool: {tool_name}"
