"""Workspace-mode prompt, injected when a code workspace is connected."""

# The resume markers a paused write comes back with. Shared by every WRITE
# APPROVAL paragraph, so a card is read the same way in every mode.
_RESUME_MARKERS = (
    "  \u2022 '[User approved]' plus the real filesystem result: continue to the next change.\n"
    "  \u2022 '[User denied]': that change did not run. Do not propose the same call again; take "
    "the next safe path and continue, and ask only when no such path exists.\n"
    "  \u2022 '[User approved but write failed] \u2026': the disk write failed, so try a different "
    "approach (smaller ws_edit_file edits, a different path, or ask). Repeating the identical "
    "call will fail identically.\n"
)

# What a call that needs a card does to the rest of its round
# (server/tool_executor.py process_tool_results): the calls of the round that
# need the approval gate and come after it are canceled, reads keep their
# results.
_PAUSE_STOPS_ROUND = (
    "A call that pauses stops its round: a write, delete or command after it in the same round "
    "comes back '[Not executed]' and must be sent again."
)

# One WRITE APPROVAL paragraph per permission mode, each the behaviour of
# server/security/permissions.py resolve_static_decision for a file create,
# write or edit inside the connected workspace. tests/test_permission_mode_prompt.py
# pins the relation: no text says a write pauses where the gate runs it inline.

# Manual (and Plan with no known base mode, whose writes are refused before
# this rule applies): the gate asks for every write.
_WRITE_APPROVAL_MANUAL = (
    "\n\nWRITE APPROVAL: In Manual mode, each create, write, edit and delete, and each command "
    "that is not read-only, pauses the turn for a card. The user sees the change and decides, "
    "then the turn resumes with one of:\n"
    + _RESUME_MARKERS
    + _PAUSE_STOPS_ROUND
    + " So send only ONE such call per round. Reads and searches have no such limit and are "
    "worth batching. Two kinds of write run at once with no card, and you can send several of "
    "them in one round: a file written in this session's scratch folder, and a kind of change "
    "the user answered with 'Yes, all' (its results then come back without '[User approved]')."
)

# Accept edits: the write category runs inline; delete and cli still ask.
_WRITE_APPROVAL_ACCEPT_EDITS = (
    "\n\nWRITE APPROVAL: In Accept edits mode, a file create, write or edit runs at once and "
    "the turn does not pause, so send file changes that do not depend on each other in the same "
    "round. A delete, and a command that is not read-only, still pauses the turn for a card. "
    "The user decides, then the turn resumes with one of:\n"
    + _RESUME_MARKERS
    + _PAUSE_STOPS_ROUND
    + " So send a delete or such a command last in its round, or in a round of its own."
)

# Auto: the classifier decides (server/auto_mode.py); a non-allow asks.
_WRITE_APPROVAL_AUTO = (
    "\n\nWRITE APPROVAL: In Auto mode, a classifier reads each create, write, edit, delete and "
    "command that is not read-only before it runs. What it allows runs at once and the turn "
    "does not pause; that is the usual result for a change inside the workspace, so send "
    "changes that do not depend on each other in the same round. What it does not allow pauses "
    "the turn for a card. The user decides, then the turn resumes with one of:\n"
    + _RESUME_MARKERS
    + _PAUSE_STOPS_ROUND
)

# Don't ask: nothing asks; what the session did not allow is denied inline.
_WRITE_APPROVAL_DONT_ASK = (
    "\n\nWRITE APPROVAL: In Don't ask mode, no card appears for a create, write, edit, delete "
    "or command, and the turn does not pause on one. A file written in this session's scratch "
    "folder runs at once, and so does a kind of change the user allowed for the whole session. "
    "Every other one is refused at once with '[Denied by session rule]': it did not run. Do "
    "not send the same call again; take the next safe path, and say in your reply what was "
    "refused. Send calls that do not depend on each other in the same round. If a card does "
    "appear (a delete outside the workspace, a command that asks to leave the sandbox, an MCP "
    "server marked approve), the turn resumes with one of:\n" + _RESUME_MARKERS.rstrip("\n")
)

# Bypass: writes run at once, so no pacing rule applies.
# It must not contradict the permission-mode line on the MODE layer.
_WRITE_APPROVAL_BYPASS = (
    "\n\nWRITE APPROVAL: In Bypass, writes, creates, edits, and deletes run at once and the "
    "turn does not pause, so batch independent changes freely. If a card does appear (a "
    "destructive GitHub action or an MCP server marked approve), the turn resumes with one of:\n"
    + _RESUME_MARKERS.rstrip("\n")
)

# Keyed by the permissions.json values (server.security.permissions MODE_*),
# spelled out so the prompt package does not import the security module; a
# test pins that every mode but Plan has its own text. Plan is not listed: its
# static sections read as the mode the session came from
# (server/prompts/__init__.py _static_permission_mode), and the plan-mode text
# on the dynamic layer says that the workspace write tools are refused.
WRITE_APPROVAL_BY_MODE = {
    "default": _WRITE_APPROVAL_MANUAL,
    "acceptEdits": _WRITE_APPROVAL_ACCEPT_EDITS,
    "auto": _WRITE_APPROVAL_AUTO,
    "dontAsk": _WRITE_APPROVAL_DONT_ASK,
    "bypassPermissions": _WRITE_APPROVAL_BYPASS,
}


def _write_approval(permission_mode: str) -> str:
    """The paragraph of the mode. An unknown mode, and Plan with no known
    base mode, get the Manual text: the gate asks for every write there."""
    return WRITE_APPROVAL_BY_MODE.get(permission_mode, _WRITE_APPROVAL_MANUAL)


def workspace_prompt(ws_path: str, session_id: str = "default", permission_mode: str = "") -> str:
    """Product context plus the write-approval contract.

    Deliberately short. What the ws_* tools do, when to read a whole file, and
    that parent directories are created for you all live in the tool
    descriptions, which load with the tools instead of on every turn. What
    survives here is the part no tool description can express on its own: the
    harness can PAUSE the turn mid-flight, and the model has to recognise the
    resume markers and know when a write pauses. That differs per permission
    mode, so each mode has its own WRITE APPROVAL paragraph: the cached block
    never tells a session that a write pauses when the gate runs it inline,
    which cost one model round per write. The block changes only when the
    user changes the mode.
    """
    from server.workspace.paths import get_scratch_dir

    scratch_dir = get_scratch_dir(session_id)
    return (
        f"\n\nCODE WORKSPACE: A code workspace is connected at '{ws_path}'. "
        "It is your working folder: do not ask the user where to save."
        + _write_approval(permission_mode)
        + f"\n\nSCRATCH FILES: '{scratch_dir}' is this session's own scratch folder. Use it, not "
        "the connected workspace root, for anything intermediate or throwaway: temp scripts, "
        "probe files, format-conversion intermediates, and the virtualenvs and tools you install "
        "for a probe or a check. The ws_* file tools reach it by its absolute path, and sandboxed "
        "commands (ws_run_command, terminal_run, run_python) may write there as they are, so never "
        "ask for danger-full-access to work in it. Other sessions' scratch folders are off limits. "
        f"Sandboxed commands keep their npm, pip and uv package caches in '{scratch_dir}/cache': "
        "reuse them and leave them in place. Delete everything else you create there, and anything "
        "throwaway you create in the workspace itself, once you're done with it."
        "\n\nENVIRONMENTS: This is the user's machine, not an environment you own. Other "
        "projects' interpreters and virtualenvs are off limits, and hunting through the "
        "filesystem for Python installations or installed packages is not allowed. Python "
        "work goes through run_python (this app's interpreter, which already carries its "
        "data and Office libraries) and Word, Excel or PowerPoint work through office_script. "
        "When a shell task needs a package the system python3 lacks, make a throwaway "
        "virtualenv in the scratch folder and install there."
        "\n\nCLEANUP: Before you consider any task finished, check whether it left behind a "
        "temporary or throwaway file (a test file, an intermediate conversion file, a "
        "capability-probe file, anything you created just to get the work done rather than as "
        "part of the deliverable) and delete it. The package caches in the scratch folder are "
        "not litter. Superseded drafts of the deliverable itself "
        "count too: if you saved a newer version under a different name, the stale one is "
        "litter (and better, write every revision to the same path so no strays exist). This "
        "applies generally, to every task, not just ones a specific skill calls out."
    )
