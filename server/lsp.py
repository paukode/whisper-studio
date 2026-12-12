"""
The code-intelligence tool for the assistant: Diagnostics.

Diagnostics run ruff on Python and ESLint on JS/TS (the project's own when it
has one, else the app's own with its default rules), with the commands
server/code_tools resolves. The project is the session's folder for a file
inside it, else the nearest folder above the file with a .git, pyproject.toml
or package.json, else the file's own folder. It talks to no language server.
"""

import os

from server.code_tools import eslint, ruff
from server.code_tools.commands import JS_EXTENSIONS, PYTHON_EXTENSIONS, project_root

LSP_TOOLS = [
    {
        "name": "Diagnostics",
        "description": (
            "Lint a code file and return its errors and warnings: ruff for Python (the "
            "project's ruff config applies), ESLint for JS/TS (the project's own ESLint "
            "and config when it has them, else the app's default rules). Use this to "
            "understand what's wrong before fixing code."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "The file: relative to the session's folder, or an absolute path"
                    ),
                },
            },
            "required": ["path"],
        },
    },
]


def execute_lsp_tool(tool_name: str, tool_input: dict) -> str:
    from server.workspace import get_workspace_path

    if tool_name != "Diagnostics":
        return f"Unknown LSP tool: {tool_name}"
    folder = get_workspace_path() or None
    path = str(tool_input.get("path", "") or "").strip()
    named = os.path.expanduser(path)
    if not os.path.isabs(named):
        if not folder:
            return (
                f"{path or 'The path'} is relative, and this session has no folder: "
                "give the file's absolute path."
            )
        named = os.path.join(folder, named)
    full = os.path.realpath(named)
    if not path or not os.path.isfile(full):
        return f"File not found: {path}"
    root = project_root(full, folder) or os.path.dirname(full)
    rel = os.path.relpath(full, root)
    ext = os.path.splitext(full)[1].lower()
    if ext in PYTHON_EXTENSIONS:
        return ruff.check_file(root, full, rel)
    if ext in JS_EXTENSIONS:
        return eslint.check_file(root, full, rel)
    size = os.path.getsize(full)
    return f"No linter for {ext or 'this'} files. File: {path} ({size} bytes, readable)."
