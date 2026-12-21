"""JS/TS checks for the assistant with ESLint.

``check`` backs ``Diagnostics`` for a JS/TS file (``check_file``), and this
module's helpers back the check after every JS/TS write
(server/code_tools/js_format.py). The
project's own ESLint runs when the project has it and a config it reads
(``<the app's node> <project>/node_modules/eslint/bin/eslint.js --format
json``, from the directory that holds it), so the project's version, config
and plugins apply. Otherwise the app's own ESLint runs from the project root
with the app's default rules (commands.choose_eslint). The json formatter
ships with every ESLint (compact was removed from core in ESLint 9). A missing
node, or an ESLint that fails to start (exit 2: a broken plugin), is reported
as the tool's status, never as findings about the file.
"""

import json
import os

from .commands import (
    ToolUnavailable,
    choose_eslint,
    eslint_argv,
    first_error_line,
    node_path,
    run_tool,
)

ESLINT_TIMEOUT_S = 30.0
MAX_LISTED = 40

_NOT_A_FINDING = "This is the tool's status, not a finding about the file."


def label(choice) -> str:
    """How a result names the ESLint that ran."""
    version = choice.package.version
    if choice.own:
        return f"ESLint {version}"
    return f"ESLint {version} with the app's default rules ({choice.fallback})"


def check(root: str, full_path: str, rel: str) -> tuple[int | None, str]:
    """ESLint's findings for a JS/TS file in the project at ``root``: how
    many, and the text that lists them. The count is None when the file was
    not linted (no node, an ESLint that fails to start); the text then is the
    tool's status."""
    file_dir = os.path.dirname(full_path)
    choice = choose_eslint(root, file_dir)
    if isinstance(choice, str):
        return None, f"ESLint is not available: {choice}. {_NOT_A_FINDING}"
    node = node_path()
    if node is None:
        return None, (
            "ESLint is not available: Node.js was not found (the app runs ESLint with its "
            f"own node). {_NOT_A_FINDING}"
        )
    try:
        run = run_tool(
            eslint_argv(node, choice, "--format", "json", full_path),
            cwd=choice.cwd,
            timeout=ESLINT_TIMEOUT_S,
        )
    except ToolUnavailable as e:
        return None, f"ESLint could not run ({e}). {_NOT_A_FINDING}"

    results = parse(run)
    if results is None:
        reason = first_error_line(run.stderr) or first_error_line(run.stdout) or "no output"
        return None, (
            f"{label(choice)} could not lint {rel} (exit status {run.returncode}): "
            f"{reason}. {_NOT_A_FINDING}"
        )

    messages = findings(results)
    if not messages:
        return 0, f"{label(choice)}: no issues in {rel}."
    return len(messages), f"{label(choice)}: {render(messages, rel)}"


def parse(run) -> list | None:
    """ESLint's JSON results, or None when ESLint itself failed (exit 2, or
    output that is not the JSON list)."""
    if run.returncode not in (0, 1):
        return None
    try:
        results = json.loads(run.stdout)
    except ValueError:
        return None
    return results if isinstance(results, list) else None


def findings(results: list) -> list[dict]:
    """The messages about the code. A file the project's ignores exclude comes
    back as one rule-less "File ignored" warning, which is not a finding."""
    return [
        m
        for r in results
        if isinstance(r, dict)
        for m in r.get("messages") or []
        if isinstance(m, dict) and not str(m.get("message", "")).startswith("File ignored")
    ]


def render(messages: list[dict], rel: str, *, after_fix: bool = False) -> str:
    """ "N issues in rel:" and one line per finding, at most MAX_LISTED."""
    lines = []
    for m in messages[:MAX_LISTED]:
        severity = "error" if m.get("severity") == 2 else "warning"
        rule = f" ({m['ruleId']})" if m.get("ruleId") else ""
        lines.append(
            f"  {rel}:{m.get('line') or 0}:{m.get('column') or 0}: {severity} "
            f"{m.get('message') or ''}{rule}"
        )
    if len(messages) > MAX_LISTED:
        lines.append(f"  ... and {len(messages) - MAX_LISTED} more")
    count = f"{len(messages)} issue" if len(messages) == 1 else f"{len(messages)} issues"
    where = f"left in {rel} after --fix" if after_fix else f"in {rel}"
    return f"{count} {where}:\n" + "\n".join(lines)


def check_file(root: str, full_path: str, rel: str) -> str:
    """Diagnostics for a JS/TS file."""
    return check(root, full_path, rel)[1]
