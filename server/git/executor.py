"""
Git tool executor, handles git tool calls with safety validation.

Each tool handler validates inputs against the security layer, executes
git commands via subprocess.run(), parses output, tracks operations,
and returns formatted results for the AI assistant.
"""

import os
import subprocess

from server.approval.markers import approval_request
from server.executors import register_executor
from server.git.core import (
    _run_git,
    get_branch,
    get_default_branch,
)
from server.git.filesystem import is_safe_ref_name
from server.git.security import format_refusal, scan_diff
from server.workspace import get_workspace_path

# --- Helpers ---


def _nested_repos(ws: str, limit: int = 12) -> list[str]:
    """The folders right inside ``ws`` that hold a git repository."""
    try:
        names = sorted(os.listdir(ws))
    except OSError:
        return []
    found = [n for n in names if os.path.exists(os.path.join(ws, n, ".git"))]
    return found[:limit]


def _get_git_cwd():
    """The repository a git tool runs in, and an error when there is none:
    (cwd, error_msg).

    It is the workspace folder. A workspace that is the parent of several
    projects is not a repository: the error names the repositories inside it
    and how to reach one."""
    ws = get_workspace_path()
    if not ws:
        return None, "No workspace connected. Connect a workspace first."
    if not os.path.exists(os.path.join(ws, ".git")):
        nested = _nested_repos(ws)
        if not nested:
            return None, "Workspace is not a git repository."
        return None, (
            f"Workspace is not a git repository. Repositories inside it: "
            f"{', '.join(nested)}. To work in one, run git -C <folder> through Bash."
        )
    return ws, None


def _git(args, cwd, timeout=15):
    """Run git command, return (stdout, stderr, returncode)."""
    result = _run_git(args, cwd=cwd, timeout=timeout)
    return result.stdout, result.stderr, result.returncode


# --- Write tool executors ---

# --- Approval-gated write helpers (called by ApprovalSpec executors) ---
#
# The tool registrations (below) return a `[WS_APPROVAL]` payload so the
# user sees a card and approves the action. These helpers run the real
# git command, invoked from server/approval/bootstrap.py once approval
# is granted (or session-approved with "Yes, all cli").


# Anchored regex for accepted git remote URL forms. Allows alnum, dot,
# slash, at, colon, underscore, hyphen, explicitly NO shell metachars,
# spaces, semicolons, backticks, or quotes. Rejects file:// to keep
# the assistant from cloning arbitrary local paths.
import re as _re  # noqa: E402

_GIT_URL_RE = _re.compile(r"^(https?://|ssh://|git@)[\w./@:_-]+$")


def _derive_clone_dest(url: str) -> str:
    """Default destination: ~/Documents/<repo-name>. Strips trailing .git."""
    base = url.rstrip("/").split("/")[-1]
    if base.endswith(".git"):
        base = base[:-4]
    if not base:
        base = "repo"
    return os.path.join(os.path.expanduser("~"), "Documents", base)


def do_git_clone(payload: dict) -> tuple[bool, str]:
    """Clone a remote repo, optionally connect as workspace. Returns
    (ok, output_or_error). Mirrors the (bool, str) shape every other
    approval-gated git helper uses so bootstrap.py can wrap it uniformly."""
    url = (payload.get("url") or "").strip()
    if not url:
        return False, "url is required"
    if not _GIT_URL_RE.match(url):
        return False, (
            f"invalid url {url!r}; accepted forms are https://, ssh://, "
            "or git@host:path (no shell metacharacters, no file://)"
        )

    dest_in = (payload.get("dest") or "").strip()
    dest = os.path.expanduser(dest_in) if dest_in else _derive_clone_dest(url)
    dest = os.path.realpath(dest) if os.path.exists(dest) else os.path.abspath(dest)

    if os.path.exists(dest) and os.path.isdir(dest) and os.listdir(dest):
        return False, f"destination already exists and is not empty: {dest}"
    if os.path.exists(dest) and not os.path.isdir(dest):
        return False, f"destination exists but is not a directory: {dest}"

    parent = os.path.dirname(dest)
    try:
        os.makedirs(parent, exist_ok=True)
    except OSError as e:
        return False, f"cannot create parent directory {parent}: {e}"

    # Subprocess hygiene matches _run_git: no shell, no stdin, no credential
    # prompt hang. The clone runs as a separate process (not via _run_git)
    # because git clone needs to be invoked from the parent directory
    # without a pre-existing repo.
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = ""
    from server.git.core import get_git_exe

    try:
        result = subprocess.run(
            [get_git_exe(), "clone", "--", url, dest],
            capture_output=True,
            text=True,
            cwd=parent,
            timeout=300,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "git clone timed out after 300s (network too slow or repo too large)"

    if result.returncode != 0:
        return False, f"git clone failed: {(result.stderr or result.stdout or '').strip()}"

    # Default `open` to True. Auto-connect routes through the same helper
    # the REST endpoint uses so config / watcher / recents all stay in sync.
    should_open = payload.get("open", True)
    suffix = ""
    if should_open:
        try:
            from server.workspace import connect_workspace

            connect_workspace(dest)
            suffix = " Opened as workspace."
        except Exception as e:
            suffix = f" (clone succeeded but workspace connect failed: {e})"

    return True, f"Cloned {url} to {dest}.{suffix}"


@register_executor("git_clone", read_only=False, concurrent_safe=False)
def _exec_git_clone(tool_input, transcript, current_attachments):
    """Emit an approval request. Actual `git clone` runs only after the
    user clicks Yes (or 'Yes, all cli' is set for the session). Unlike
    every other git_* tool, this one does NOT call _get_git_cwd(), by
    design, it runs without a pre-existing workspace."""
    import json

    tool_input.pop("__session_id__", "")
    url = (tool_input.get("url") or "").strip()
    if not url:
        return "Error: url is required."
    payload = json.dumps(
        {
            "action": "git_clone",
            "url": url,
            "dest": tool_input.get("dest") or "",
            "open": tool_input.get("open", True),
        }
    )
    return approval_request(payload)


# Read-only diff flags: no pager, no color, no external diff or textconv, and
# zero context so only the lines a commit adds are scanned.
_STAGED_DIFF = [
    "-c",
    "core.quotePath=false",
    "diff",
    "--cached",
    "-U0",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--src-prefix=a/",
    "--dst-prefix=b/",
]


def _staged_secrets(cwd: str, add_args: list[str] | None) -> tuple[list, str]:
    """Scan what the commit would hold for real secrets.

    With ``add_args`` the files are staged into a COPY of the index first, so
    a refusal leaves the user's index exactly as it was. Returns (findings,
    error); a file name alone never makes a finding.
    """
    import shutil
    import tempfile

    if add_args is None:
        result = _run_git(_STAGED_DIFF, cwd=cwd, timeout=60, errors="replace")
        if result.returncode != 0:
            return [], f"could not read the staged changes: {result.stderr.strip()}"
        return scan_diff(result.stdout), ""

    stdout, stderr, rc = _git(["rev-parse", "--git-path", "index"], cwd)
    if rc != 0:
        return [], f"could not find the git index: {stderr.strip()}"
    index = os.path.join(cwd, stdout.strip())
    with tempfile.TemporaryDirectory(prefix="ws-git-scan-") as tmp:
        scratch = os.path.join(tmp, "index")
        if os.path.exists(index):
            shutil.copy2(index, scratch)
        env = {"GIT_INDEX_FILE": scratch}
        result = _run_git(["add", *add_args], cwd=cwd, timeout=60, env=env)
        if result.returncode != 0:
            return [], f"staging failed: {result.stderr.strip()}"
        result = _run_git(_STAGED_DIFF, cwd=cwd, timeout=60, env=env, errors="replace")
        if result.returncode != 0:
            return [], f"could not read the staged changes: {result.stderr.strip()}"
        return scan_diff(result.stdout), ""


def do_git_add_commit(payload: dict) -> tuple[bool, str]:
    """Execute a previously approved git_add_commit. Returns (ok, output_or_error).

    The commit is refused only when its staged changes contain a real secret
    (server/git/security.py). File names never block it.
    """
    cwd, err = _get_git_cwd()
    if err:
        return False, err
    files = payload.get("files", []) or []
    message = payload.get("message", "")
    stage_all = payload.get("all", False)

    if not message:
        return False, "commit message is required"

    if files:
        add_args: list[str] | None = ["--", *files]
    elif stage_all:
        add_args = ["-A"]
    else:
        stdout, stderr, rc = _git(["diff", "--cached", "--quiet"], cwd)
        if rc == 0:
            return False, "no files specified and nothing staged"
        add_args = None

    findings, err = _staged_secrets(cwd, add_args)
    if err:
        return False, err
    if findings:
        return False, format_refusal(findings)
    if add_args is not None:
        stdout, stderr, rc = _git(["add", *add_args], cwd, timeout=60)
        if rc != 0:
            return False, f"staging failed: {stderr.strip()}"

    stdout, stderr, rc = _git(["commit", "-m", message], cwd)
    if rc != 0:
        return False, f"commit failed: {stderr.strip()}"
    branch = get_branch(cwd)
    return True, f"Committed on branch {branch}: {message}\n\n{stdout.strip()}"


@register_executor("git_add_commit", read_only=False, concurrent_safe=False)
def _exec_git_add_commit(tool_input, transcript, current_attachments):
    """Emit an approval request, the actual commit only runs once the
    user clicks Yes (or the session has pre-approved 'cli'). Mirrors how
    ws_write_file routes through the approval system."""
    import json

    session_id = tool_input.pop("__session_id__", "")
    message = tool_input.get("message", "")
    files = tool_input.get("files", []) or []
    stage_all = tool_input.get("all", False)
    if not message:
        return "Error: commit message is required."
    payload = json.dumps(
        {
            "action": "git_add_commit",
            "message": message,
            "files": files,
            "all": stage_all,
            "session_id": session_id,
        }
    )
    return approval_request(payload)


def do_git_push(payload: dict) -> tuple[bool, str]:
    cwd, err = _get_git_cwd()
    if err:
        return False, err
    branch = payload.get("branch") or get_branch(cwd)
    set_upstream = payload.get("set_upstream", True)
    args = ["push"]
    if set_upstream:
        args.extend(["-u", "origin", branch])
    else:
        args.extend(["origin", branch])
    stdout, stderr, rc = _git(args, cwd, timeout=30)
    if rc != 0:
        return False, f"push failed: {stderr.strip()}"
    return True, f"Pushed to origin/{branch}\n\n{(stdout + stderr).strip()}"


@register_executor("git_push", read_only=False, concurrent_safe=False)
def _exec_git_push(tool_input, transcript, current_attachments):
    import json

    session_id = tool_input.pop("__session_id__", "")
    branch = tool_input.get("branch") or ""
    set_upstream = tool_input.get("set_upstream", True)
    payload = json.dumps(
        {
            "action": "git_push",
            "branch": branch,
            "set_upstream": set_upstream,
            "session_id": session_id,
        }
    )
    return approval_request(payload)


def do_git_pull(payload: dict) -> tuple[bool, str]:
    cwd, err = _get_git_cwd()
    if err:
        return False, err
    remote = str(payload.get("remote") or "origin")
    branch = str(payload.get("branch") or get_branch(cwd) or "")
    if not is_safe_ref_name(remote) or (branch and not is_safe_ref_name(branch)):
        return False, "invalid remote or branch name"
    args = ["pull", "--rebase" if payload.get("rebase") else "--ff-only", remote]
    if branch:
        args.append(branch)
    stdout, stderr, rc = _git(args, cwd, timeout=60)
    if rc != 0:
        hint = ""
        if not payload.get("rebase") and "fast-forward" in (stderr + stdout).lower():
            hint = (
                "\n\nLocal commits diverge from the remote: pull again with rebase=true, "
                "or merge origin/<branch> with Bash (`git merge`)."
            )
        return False, f"pull failed: {stderr.strip()}\n\n{stdout.strip()}".rstrip() + hint
    return True, f"Pulled {remote}/{branch or '(current)'}.\n\n{(stdout + stderr).strip()}"


@register_executor("git_pull", read_only=False, concurrent_safe=False)
def _exec_git_pull(tool_input, transcript, current_attachments):
    import json

    session_id = tool_input.pop("__session_id__", "")
    payload = json.dumps(
        {
            "action": "git_pull",
            "remote": str(tool_input.get("remote") or "origin"),
            "branch": str(tool_input.get("branch") or ""),
            "rebase": bool(tool_input.get("rebase", False)),
            "session_id": session_id,
        }
    )
    return approval_request(payload)


def do_git_push_pr(payload: dict) -> tuple[bool, str]:
    cwd, err = _get_git_cwd()
    if err:
        return False, err
    title = payload.get("title", "")
    body = payload.get("body", "")
    base = payload.get("base")
    if not title:
        return False, "PR title is required"

    branch = get_branch(cwd)
    default_branch = get_default_branch(cwd)
    if branch == default_branch:
        return False, (
            f"on default branch '{default_branch}': create a new branch first with Bash (`git switch -c`) before pushing a PR"
        )

    stdout, stderr, rc = _git(["push", "-u", "origin", branch], cwd, timeout=30)
    push_output = (stdout + stderr).strip()
    if rc != 0:
        return False, f"push failed: {stderr.strip()}"

    from server.git.gh_common import run_gh

    gh_args = ["pr", "create", "--title", title]
    if body:
        gh_args.extend(["--body", body])
    if base:
        gh_args.extend(["--base", base])
    rc, pr_output = run_gh(gh_args, cwd=cwd, timeout=30, approved=True)
    if rc != 0:
        return False, (
            f"Pushed to origin/{branch}, but the PR was not created: {pr_output}\n\n{push_output}"
        )
    return True, f"Pushed to origin/{branch} and created PR:\n\n{pr_output}"


@register_executor("git_push_pr", read_only=False, concurrent_safe=False)
def _exec_git_push_pr(tool_input, transcript, current_attachments):
    import json

    session_id = tool_input.pop("__session_id__", "")
    title = tool_input.get("title", "")
    body = tool_input.get("body", "")
    base = tool_input.get("base")
    if not title:
        return "Error: PR title is required."
    payload = json.dumps(
        {
            "action": "git_push_pr",
            "title": title,
            "body": body,
            "base": base,
            "session_id": session_id,
        }
    )
    return approval_request(payload)
