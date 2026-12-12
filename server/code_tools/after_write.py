"""Fix and format the assistant's code right after a write, and tell only the
model what changed.

``after_write`` runs the project's tools on a code file the app just wrote
into a project (commands.project_root: the session's folder, or the nearest
folder above the file with a .git, pyproject.toml or package.json): ruff for
Python (server/code_tools/ruff.py), Prettier and ESLint for JS/TS
(server/code_tools/js_format.py). A file in no project gets no checks. It
returns the note the model reads with the write's result: the tools' findings
and, when they changed the file, that change itself, so the model's picture of
the file matches the disk without reading it again. The note never reaches
the activity row (ApprovalOutcome.model_note), which shows the write like any
other.
"""

import difflib
import os

from .commands import JS_EXTENSIONS, PYTHON_EXTENSIONS, project_root

# The change is shown as a diff when that is shorter than the file, else as
# the whole file; past this size neither is shown.
MAX_SHOWN_CHARS = 20_000


def handles(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in (*PYTHON_EXTENSIONS, *JS_EXTENSIONS)


def after_write(folder: str | None, full_path: str) -> str:
    """The model's note for the code file the app just wrote to
    ``full_path``, in a session whose folder is ``folder`` (None for a
    session with no folder). Empty, and nothing runs, for a file in no
    project."""
    real = os.path.realpath(full_path)
    root = project_root(real, folder)
    if root is None:
        return ""
    rel = os.path.relpath(real, root)
    written = _text(real)
    if os.path.splitext(real)[1].lower() in PYTHON_EXTENSIONS:
        from . import ruff

        note = ruff.after_write(root, real, rel)
    else:
        from . import js_format

        note = js_format.after_write(root, real, rel)
    now = _text(real)
    if written is not None and now is not None and now != written:
        change = _change_note(rel, written, now)
        note = f"{note}\n\n{change}" if note else change
    return note


def _text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _change_note(rel: str, written: str, now: str) -> str:
    head = (
        f"The project's formatter changed {rel} after your write, so the file is not "
        "exactly what you sent. Edits match against the file as it is now"
    )
    diff = "".join(
        difflib.unified_diff(
            written.splitlines(keepends=True),
            now.splitlines(keepends=True),
            "as you wrote it",
            "as it is now",
            n=2,
        )
    )
    if len(diff) < len(now) and len(diff) <= MAX_SHOWN_CHARS:
        return f"{head}; the change:\n```diff\n{diff.rstrip()}\n```"
    if len(now) <= MAX_SHOWN_CHARS:
        return f"{head}; the whole file now:\n```\n{now.rstrip()}\n```"
    return f"{head}. The change is too large to show here: read the part you edit next."
