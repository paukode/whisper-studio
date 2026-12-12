"""Prettier, then ESLint, on a JS/TS file the assistant just wrote.

The JS/TS side of server/code_tools/after_write.py, for a file in a project:

- Prettier formats the file only when the project sets Prettier up (a
  .prettierrc or another Prettier config). The project's own Prettier runs
  when it has one installed, else the app's own, with the project's config.
- ESLint fixes what it can (``--fix``) only with the project's own ESLint and
  config. A project with no ESLint of its own gets the app's ESLint and its
  default rules as a check only: nothing in the file changes, as ruff only
  checks the files of a project that does not configure it.

Both run with the app's node, so the project's ignore files apply. Prettier
goes first, so the ESLint findings reported are those of the file as it is
left.
"""

import os

from . import eslint
from .commands import (
    ToolUnavailable,
    choose_eslint,
    choose_prettier,
    eslint_argv,
    first_error_line,
    node_path,
    run_tool,
)

JS_FIX_TIMEOUT_S = 30.0


def after_write(root: str, full_path: str, rel: str) -> str:
    """The note for the model: what Prettier and ESLint did not fix, or why
    they could not run. Empty when nothing is left to say."""
    node = node_path()
    if node is None:
        return f"[eslint] Could not check {rel}: Node.js was not found."
    file_dir = os.path.dirname(full_path)
    notes = []
    prettier = choose_prettier(root, file_dir)
    if isinstance(prettier, str):
        notes.append(f"[prettier] Could not format {rel}: {prettier}.")
    elif prettier is not None:
        try:
            run = run_tool(
                [node, prettier.entry, "--write", full_path],
                cwd=os.path.realpath(root),
                timeout=JS_FIX_TIMEOUT_S,
            )
            if run.returncode != 0:
                reason = first_error_line(run.stderr) or f"exit status {run.returncode}"
                notes.append(f"[prettier] Could not format {rel}: {reason}.")
        except ToolUnavailable as e:
            notes.append(f"[prettier] Could not format {rel}: Prettier could not run ({e}).")
    notes.append(_eslint(node, root, full_path, rel))
    return "\n".join(n for n in notes if n)


def _eslint(node: str, root: str, full_path: str, rel: str) -> str:
    choice = choose_eslint(root, os.path.dirname(full_path))
    if isinstance(choice, str):
        return f"[eslint] Could not check {rel}: {choice}."
    args = ("--fix",) if choice.own else ()
    try:
        run = run_tool(
            eslint_argv(node, choice, *args, "--format", "json", full_path),
            cwd=choice.cwd,
            timeout=JS_FIX_TIMEOUT_S,
        )
    except ToolUnavailable as e:
        return f"[eslint] Could not check {rel}: ESLint could not run ({e})."
    results = eslint.parse(run)
    if results is None:
        reason = first_error_line(run.stderr) or first_error_line(run.stdout) or "no output"
        return f"[eslint] Could not check {rel} (exit status {run.returncode}): {reason}."
    messages = eslint.findings(results)
    if not messages:
        return ""
    if choice.own:
        return f"[eslint] {eslint.render(messages, rel, after_fix=True)}"
    return (
        f"[eslint] {eslint.label(choice)}, so ESLint only checked the file; nothing was "
        f"fixed. {eslint.render(messages, rel)}"
    )
