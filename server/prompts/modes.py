"""Mode-specific prompt modifiers: plan mode and the permission modes."""


def plan_mode_text(blocked) -> str:
    """The plan-mode text. ``blocked`` is the set of tools the executor
    refuses while plan mode is active (server/tool_executor.py
    _PLAN_MODE_BLOCKED): the text names exactly those, so the two cannot
    drift."""
    from server.tool_surface import mention

    # The model reads the names it calls the tools by (server/tool_surface.py).
    names = ", ".join(sorted({mention(name) for name in blocked}))
    return (
        "\n\nPLAN MODE ACTIVE: You are in read-only planning mode. "
        "You may read files and analyze the codebase, but you MUST NOT use these tools: "
        f"{names}. Each one is refused with '[Plan Mode]' and changes nothing, so do not send "
        "it. The one exception: Bash runs a read-only command (git status, git log, git "
        "diff, ls, grep, cat), and refuses a command that writes. This rule comes before the WRITE APPROVAL rule of the permission mode. "
        "When you have designed the plan, call the Plan tool with the FULL detailed plan "
        "in `markdown`, a short `title`, and a one-line `summary`. Then reply with ONLY that "
        "one-line summary: do NOT write the plan body in your message. The plan is saved and "
        "shown to the user in the side pane, where they can review and approve it."
    )


# The permission-mode line (server/prompts/__init__.py "permission_mode"). One
# branch is emitted per request, chosen on the mode in permissions.json. Both
# branches sit on the cached MODE layer: the mode changes only when the user
# picks another one, and a flip between two non-Bypass modes keeps the bytes.
# Plan reads as the mode the session came from (server/prompts/__init__.py
# _static_permission_mode), so a Bypass, Plan, Bypass flip keeps them too.
BYPASS_MODE = (
    "\n\nPERMISSION MODE: Bypass. The user chose to let you act without check-ins: run commands, "
    "edit, create and delete files, and commit, inside and outside the workspace. No approval "
    "card appears for these, so do not ask before you act; act and report what you did. Only "
    "remote destructive GitHub actions (delete a repository or branch, merge a pull request, an "
    "API DELETE) and MCP servers the user marked approve still ask. rm -rf / is always refused. "
    "If a card appears anyway, wait for its result; do not ask the same thing in chat."
)

# Outside Bypass the delete check reads each rm operand as written. A shell
# variable it cannot resolve stops the command for a card, so the model writes
# the path out.
GUARDED_MODE = (
    "\n\nDELETE PATHS: In a command that deletes files (rm, rmdir, find -delete), write each "
    "path as a literal absolute path, never a shell variable such as $DIR. The approval check "
    "reads the path as written, and a variable it cannot resolve stops the command for a card."
)
