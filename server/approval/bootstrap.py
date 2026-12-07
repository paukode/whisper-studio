"""Register ApprovalSpecs for the built-in workspace tools.

This module is the hybrid model's "registry collected centrally" half:
specs are declared here next to (but separate from) the workspace tool
implementations, and a single `register_defaults()` call wires them all
in at startup. Adding a new approval-required tool is one new entry
here, no frontend changes, no tool_executor edits.

Each executor is a thin async wrapper around the existing workspace
endpoint logic. The frontend never knows which endpoint actually runs
the work, it just POSTs the card's id to /api/approval/execute, which runs
the action and payload the server recorded for it (server/approval/cards.py).
"""

from __future__ import annotations

# ── Executors ─────────────────────────────────────────────────────────
from .executors import (
    _do_aws_cli,
    _do_command,
    _do_create,
    _do_delete,
    _do_enter_worktree,
    _do_exit_worktree,
    _do_folder_access,
    _do_mcp_elicit_respond,
    _do_mcp_tool_call,
    _do_merge_worktree,
    _do_preview_click,
    _do_preview_eval,
    _do_preview_fill,
    _do_preview_navigate,
    _do_preview_resize,
    _do_preview_start,
    _do_preview_stop,
    _do_run_python,
    _do_run_tool_script,
    _do_save_to_path,
    _do_terminal_close,
    _do_terminal_run,
    _do_terminal_send,
    _do_write,
    _mcp_elicit_summary,
    _mcp_tool_call_summary,
    _summary_command,
    _summary_create,
    _summary_delete,
    _summary_save,
    _summary_write,
    _ws_merge_render,
)
from .registry import register
from .spec import ApprovalSpec

# ── Registration ──────────────────────────────────────────────────────


def register_defaults() -> None:
    """Register specs for the built-in workspace tools. Called at startup."""
    # Writes, diff preview, write category
    for action in ("Write.replace", "Edit", "NotebookEdit"):
        register(
            action,
            ApprovalSpec(
                category="write",
                preview="diff",
                summary=_summary_write,
                executor=_do_write,
                risk_hint="low",
                # matched_via_normalization is set only by Edit's fuzzy
                # quote match; Write.replace never emits it, so build_payload
                # simply omits it there.
                # edit, replacements and the edit's own strings ride along
                # so the write reports an edit as one and can apply it again
                # to a file that changed since the handler read it
                # (approval/executors.py _do_write). build_payload keeps only
                # the fields a call has, so a whole-file write carries none.
                payload_fields=[
                    "path",
                    "content",
                    "original",
                    "matched_via_normalization",
                    "session_id",
                    "edit",
                    "replacements",
                    "old_string",
                    "new_string",
                    "replace_all",
                ],
            ),
        )

    for action in ("Write.create",):
        register(
            action,
            ApprovalSpec(
                category="write",
                preview="diff",
                summary=_summary_create,
                executor=_do_create,
                risk_hint="low",
                payload_fields=["path", "content", "session_id"],
            ),
        )

    # The direct-save move (SaveFile, Write.create without a workspace),
    # its own category (not "write") so it neither
    # inherits "Yes for all writes" session-memory from ordinary workspace
    # writes nor triggers the git-changes cache invalidation
    # /api/approval/execute does for the write/delete/cli categories (these
    # files live outside any workspace, so there's no git state to refresh).
    register(
        "save_to_path",
        ApprovalSpec(
            category="save",
            preview="text",
            summary=_summary_save,
            executor=_do_save_to_path,
            risk_hint="low",
            payload_fields=["path", "filename", "staged_path", "size", "create_only"],
        ),
    )

    # Remember, writes the user's rules under ~/.whisper with no card in
    # every mode but plan, where it raises this card (server/rules_tools.py).
    from server.rules_tools import register_rules_approval

    register_rules_approval()

    # Config.set (sensitive keys) and the cron tools follow the permission mode
    # (category "config"/"cron"): a person decides a change to the data root,
    # the permission mode or a scheduled job in every mode but bypass. Their
    # specs live with their executors to keep this file under the size budget.
    from server.agent_tools.config_tools import register_config_approval
    from server.cron_scheduler import register_cron_approval
    from server.executors.web import register_web_fetch_approval
    from server.security.secret_reads import register_secret_read_approval

    register_config_approval()
    register_cron_approval()
    register_secret_read_approval()
    # A WebFetch of a URL that came from no person, search result or fetched
    # page, after the chat read outside content (server/security/outside_content.py).
    register_web_fetch_approval()

    # Folder access, its own category so it is never covered by "Yes for all
    # writes"/"all commands". Opening a folder outside the connected workspace
    # as the workspace follows the permission mode every time (nothing is
    # remembered), with its own prompt and its own session bucket.
    register(
        "folder_access",
        ApprovalSpec(
            category="folder-access",
            preview="text",
            summary=lambda p: f"Open {p.get('path', '?')} as the workspace",
            executor=_do_folder_access,
            risk_hint="medium",
            payload_fields=["path", "reason", "create"],
        ),
    )

    # Deletes, text preview, delete category
    for action in ("DeleteFile",):
        register(
            action,
            ApprovalSpec(
                category="delete",
                preview="text",
                summary=_summary_delete,
                executor=_do_delete,
                risk_hint="medium",
                payload_fields=["path", "session_id"],
            ),
        )

    # Commands, command preview, cli category
    for action in ("Bash",):
        register(
            action,
            ApprovalSpec(
                category="cli",
                preview="command",
                summary=_summary_command,
                executor=_do_command,
                risk_hint="medium",
                # session_id: the owning session (its cwd, its background
                # task); run_in_background: honoured once approved.
                payload_fields=["command", "cwd", "session_id", "run_in_background"],
            ),
        )

    def _terminal_run_summary(p: dict) -> str:
        cmd = (p.get("command") or "?").splitlines()[0]
        if len(cmd) > 80:
            cmd = cmd[:77] + "..."
        mode = p.get("mode") or "hidden"
        return f"Terminal (action run) [{mode}]: {cmd}"

    def _terminal_run_command(p: dict) -> str:
        return p.get("command") or "?"

    register(
        "Terminal.run",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary=_terminal_run_summary,
            executor=_do_terminal_run,
            risk_hint="medium",
            payload_fields=[
                "command",
                "mode",
                "timeout",
                "cwd",
                "session_id",
            ],
            render_command=_terminal_run_command,
        ),
    )

    def _tool_script_summary(p: dict) -> str:
        code = (p.get("code") or "").strip()
        first = next((ln for ln in code.splitlines() if ln.strip()), "")
        if len(first) > 70:
            first = first[:67] + "..."
        return f"Run tool script: {first or '(empty)'}"

    register(
        "ToolScript",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary=_tool_script_summary,
            executor=_do_run_tool_script,
            risk_hint="medium",
            payload_fields=["code", "session_id"],
            render_command=lambda p: p.get("code") or "",
        ),
    )

    def _terminal_send_summary(p: dict) -> str:
        first = next((ln for ln in (p.get("input") or "").splitlines() if ln.strip()), "")
        if len(first) > 80:
            first = first[:77] + "..."
        where = " (visible terminal)" if p.get("target") == "visible" else ""
        return f"Terminal.send{where}: {first or '(read pending output)'}"

    register(
        "Terminal.send",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary=_terminal_send_summary,
            executor=_do_terminal_send,
            risk_hint="medium",
            payload_fields=["input", "target", "timeout", "cwd", "session_id"],
            render_command=lambda p: p.get("input") or "(read pending output)",
        ),
    )
    register(
        "Terminal.close",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary="Close the interactive terminal",
            executor=_do_terminal_close,
            risk_hint="low",
            payload_fields=["session_id"],
            render_command=lambda p: "Terminal.close",
        ),
    )

    register(
        "Worktree.merge",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary=lambda p: (
                f"Merge worktree branch {p.get('branch', '?')} into {p.get('target', '?')}"
            ),
            executor=_do_merge_worktree,
            risk_hint="medium",
            payload_fields=["name", "branch", "target", "session_id"],
            render_command=_ws_merge_render,
        ),
    )

    def _run_python_summary(p: dict) -> str:
        first = (p.get("code") or "").splitlines()[0] if (p.get("code") or "") else ""
        return "Run Python: " + first[:80] + ("…" if len(first) > 80 else "")

    register(
        "Python",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary=_run_python_summary,
            executor=_do_run_python,
            risk_hint="medium",
            payload_fields=["code", "session_id"],
            render_command=lambda p: p.get("code") or "",
        ),
    )

    def _aws_summary(p: dict) -> str:
        cmd = (p.get("command") or "").strip()
        # Surface the AWS service + operation, not the full flags
        parts = cmd.split(maxsplit=3)
        if len(parts) >= 3 and parts[0] == "aws":
            return f"aws {parts[1]} {parts[2]}"
        return cmd[:80] + ("…" if len(cmd) > 80 else "")

    register(
        "AwsCli",
        ApprovalSpec(
            category="cli",
            preview="command",
            summary=_aws_summary,
            executor=_do_aws_cli,
            risk_hint="medium",
            payload_fields=["command", "session_id"],
            render_command=lambda p: p.get("command") or "",
        ),
    )

    # Worktrees, text preview, dedicated category so users can
    # "Yes for all worktree operations" once they trust the flow.
    register(
        "enter_worktree",
        ApprovalSpec(
            category="worktree",
            preview="text",
            summary=lambda p: f"Enter worktree {p.get('name', '?')}",
            executor=_do_enter_worktree,
            risk_hint="low",
            payload_fields=["name", "session_id"],
        ),
    )
    register(
        "exit_worktree",
        ApprovalSpec(
            category="worktree",
            preview="text",
            summary=lambda p: "Exit current worktree",
            executor=_do_exit_worktree,
            risk_hint="low",
            payload_fields=["session_id", "force"],
        ),
    )

    # Live preview, dedicated category so users can "Yes for all preview
    # operations" independently of cli/write. Browser.eval carries the
    # highest risk_hint (arbitrary JS in a real page context); the rest
    # scale with how reversible/contained the action is.

    def _preview_start_summary(p: dict) -> str:
        name = p.get("session_name") or "?"
        exe = p.get("runtimeExecutable")
        if exe:
            args = " ".join(str(a) for a in (p.get("runtimeArgs") or []))
            return f"Preview (action start) [{name}]: {exe} {args}".strip()
        from server.preview.start_policy import approval_trusts_it

        if approval_trusts_it(p):
            return (
                f"Preview (action start) [{name}]: from .whisper/launch.json, a command not "
                "approved before (approving lets it start without asking from now on)"
            )
        return f"Preview (action start) [{name}]: from .whisper/launch.json"

    def _preview_start_command(p: dict) -> str:
        exe = p.get("runtimeExecutable")
        if not exe:
            # A named config shows the command pinned into the call, which is
            # exactly what runs on Yes (server/preview/start_policy.py).
            from server.preview.start_policy import display_command

            pinned = display_command(p)
            if pinned:
                return pinned
            return f"(resolve '{p.get('session_name', '?')}' from .whisper/launch.json)"
        args = " ".join(str(a) for a in (p.get("runtimeArgs") or []))
        return f"{exe} {args}".strip()

    from server.preview.start_policy import PIN_KEY, trust_approved

    register(
        "Preview.start",
        ApprovalSpec(
            category="preview",
            preview="command",
            summary=_preview_start_summary,
            executor=_do_preview_start,
            risk_hint="medium",
            # session_id on every preview action: the calling chat, which
            # owns what it starts and is checked before it stops or drives.
            payload_fields=[
                "session_name",
                "runtimeExecutable",
                "runtimeArgs",
                "port",
                "cwd",
                "url",
                "session_id",
                PIN_KEY,
            ],
            render_command=_preview_start_command,
            # A person's Yes on a named config trusts its pinned command, so
            # later starts of it need no card in any mode.
            on_approved_by_human=trust_approved,
        ),
    )

    register(
        "Preview.stop",
        ApprovalSpec(
            category="preview",
            preview="text",
            summary=lambda p: f"Stop preview session {p.get('session_name', '?')}",
            executor=_do_preview_stop,
            risk_hint="low",
            payload_fields=["session_name", "session_id"],
        ),
    )

    # One Browser call is a list of steps. Each step that changes the page is
    # decided under its own id below; this entry runs the list and is the
    # action of the one card a call can raise (server/preview/batch.py).
    from server.preview.batch import gate_batch, run_approved_step

    register(
        "Browser",
        ApprovalSpec(
            category="preview",
            preview="text",
            summary="Browser steps",
            executor=run_approved_step,
            risk_hint="medium",
            gate=gate_batch,
        ),
    )

    register(
        "Browser.navigate",
        ApprovalSpec(
            category="preview",
            preview="text",
            summary=lambda p: f"Browser (action navigate) [{p.get('session_name', '?')}]: {p.get('url', '?')}",
            executor=_do_preview_navigate,
            risk_hint="medium",
            payload_fields=["session_name", "url", "session_id"],
        ),
    )

    def _preview_click_summary(p: dict) -> str:
        name = p.get("session_name") or "?"
        sel = p.get("selector") or "?"
        extra = " (double-click)" if p.get("doubleClick") else ""
        return f"Browser (action click) [{name}]: {sel}{extra}"

    register(
        "Browser.click",
        ApprovalSpec(
            category="preview",
            preview="text",
            summary=_preview_click_summary,
            executor=_do_preview_click,
            risk_hint="medium",
            payload_fields=["session_name", "selector", "doubleClick", "session_id"],
        ),
    )

    def _preview_fill_summary(p: dict) -> str:
        name = p.get("session_name") or "?"
        sel = p.get("selector") or "?"
        val = str(p.get("value") or "")
        shown = val if len(val) <= 40 else val[:37] + "..."
        return f"Browser (action fill) [{name}]: {sel} = {shown!r}"

    def _preview_fill_command(p: dict) -> str:
        return f"fill({p.get('selector', '?')!r}, {p.get('value', '')!r})"

    register(
        "Browser.fill",
        ApprovalSpec(
            category="preview",
            preview="command",
            summary=_preview_fill_summary,
            executor=_do_preview_fill,
            risk_hint="medium",
            payload_fields=["session_name", "selector", "value", "session_id"],
            render_command=_preview_fill_command,
        ),
    )

    def _preview_eval_summary(p: dict) -> str:
        name = p.get("session_name") or "?"
        expr = (p.get("expression") or "").splitlines()[0][:80]
        return f"Browser (action eval) [{name}]: {expr}"

    register(
        "Browser.eval",
        ApprovalSpec(
            category="preview",
            preview="command",
            summary=_preview_eval_summary,
            executor=_do_preview_eval,
            risk_hint="high",  # arbitrary JS, the highest-risk single action
            payload_fields=["session_name", "expression", "session_id"],
            render_command=lambda p: p.get("expression") or "?",  # full, unabridged JS
        ),
    )

    def _preview_resize_summary(p: dict) -> str:
        name = p.get("session_name") or "?"
        preset = p.get("preset")
        if preset:
            return f"Browser (action resize) [{name}]: {preset}"
        return f"Browser (action resize) [{name}]: {p.get('width')}x{p.get('height')}"

    register(
        "Browser.resize",
        ApprovalSpec(
            category="preview",
            preview="text",
            summary=_preview_resize_summary,
            executor=_do_preview_resize,
            risk_hint="low",
            payload_fields=[
                "session_name",
                "preset",
                "width",
                "height",
                "colorScheme",
                "session_id",
            ],
        ),
    )

    # MCP tool calls, dedicated "mcp" category so per-server approval_mode /
    # tool_overrides (mcp_servers.json) sit on their own tier instead of
    # falling into "cli" or another generic bucket. Only reached when
    # server.mcp.MCPManager.call_tool decided the tool's tier isn't "auto"
    # (or is "writes" on a tool that looks like a mutation).
    register(
        "mcp_tool_call",
        ApprovalSpec(
            category="mcp",
            preview="text",
            summary=_mcp_tool_call_summary,
            executor=_do_mcp_tool_call,
            risk_hint="medium",
            payload_fields=["tool_key", "arguments", "server", "tool_name", "session_id"],
        ),
    )

    # MCP elicitations, an MCP server asking the human for input mid tool
    # call. Its own category (not "mcp") since it is answered directly via
    # POST /api/approval/execute from Settings > MCP (a `direct` action, no
    # card) rather than through the [WS_APPROVAL] pause-a-chat-turn pipeline
    # the rest of this file uses; resolve_static_decision never sees it.
    register(
        "mcp_elicit_respond",
        ApprovalSpec(
            category="mcp-elicit",
            preview="text",
            summary=_mcp_elicit_summary,
            executor=_do_mcp_elicit_respond,
            risk_hint="medium",
            payload_fields=["elicitation_id", "response_action", "content"],
            direct=True,
        ),
    )

    _bind_workspace_actions()


def _no_explicit_cwd(p: dict) -> bool:
    return not str(p.get("cwd") or "").strip()


def _terminal_uses_workspace(p: dict) -> bool:
    # Starts in the workspace.
    from server.executors.terminal import binds_workspace

    return binds_workspace(p)


def _preview_uses_workspace(p: dict) -> bool:
    # A start with its own cwd, or a pinned launch config that records the
    # workspace it came from, does not fall back to the connected one.
    from server.preview.start_policy import pinned_config

    return _no_explicit_cwd(p) and not (pinned_config(p) or {}).get("workspace")


# Actions whose executor resolves against the workspace connected when the
# user clicks Yes: workspace-relative writes and deletes, workspace commands,
# a worktree, and code that runs in it. Their
# cards carry the root they were raised in, and a Yes after that workspace
# was disconnected or replaced is refused instead of acting on the new one
# (server/approval/spec.py::stale_workspace_refusal). A terminal send is
# always bound (its writes are confined to the workspace); a terminal run is
# bound unless it names an absolute cwd that exists and its writes are not
# confined to the workspace (a visible, read-only or full-access run); a
# preview start unless it names a cwd or a pinned launch config records its
# workspace.
_WORKSPACE_BOUND = {
    **dict.fromkeys(
        (
            "Write.replace",
            "Edit",
            "NotebookEdit",
            "Write.create",
            "DeleteFile",
            "Bash",
            "enter_worktree",
            "Worktree.merge",
            "Python",
            "ToolScript",
        ),
        True,
    ),
    "Terminal.run": _terminal_uses_workspace,
    "Terminal.send": _terminal_uses_workspace,
    "Preview.start": _preview_uses_workspace,
}


def _bind_workspace_actions() -> None:
    from .registry import get

    for action, bound in _WORKSPACE_BOUND.items():
        spec = get(action)
        if spec is None:
            raise RuntimeError(f"workspace-bound approval action {action!r} is not registered")
        spec.workspace_bound = bound


__all__ = ["register_defaults"]
