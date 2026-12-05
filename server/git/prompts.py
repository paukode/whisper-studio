"""
Git prompts: inject git context into system prompts.

Generates the git status block and the git rules block.
"""

import subprocess

from server.git.core import (
    _run_git,
    find_git_root,
    get_branch,
    get_default_branch,
    get_file_status,
)


def build_git_status_prompt(workspace_path: str) -> str:
    """Generate git context block for system prompt.

    Includes current branch, clean/dirty status, and recent commits.
    Returns empty string if not a git repo.
    """
    git_root = find_git_root(workspace_path)
    if not git_root:
        return ""

    branch = get_branch(workspace_path)
    default = get_default_branch(workspace_path)

    lines = [
        "# Git Status",
        f"Current branch: {branch}",
        f"Main branch (for PRs): {default}",
    ]

    try:
        status = get_file_status(workspace_path)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        first = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
        lines.append(f"Status: unavailable ({first})")
    else:
        tracked = len(status["tracked"])
        untracked = len(status["untracked"])
        parts = []
        if tracked:
            parts.append(f"{tracked} files modified")
        if untracked:
            parts.append(f"{untracked} untracked")
        lines.append(f"Status: {', '.join(parts)}" if parts else "Status: (clean)")

    # Recent commits (a repository with no commit yet has none to show).
    # Whether a commit exists is read from rev-parse's exit code (0 yes,
    # 1 no), never from git's message text, which a localized git translates.
    try:
        head = _run_git(
            ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], cwd=git_root, timeout=5
        )
        if head.returncode == 1:
            return "\n".join(lines) + "\n"
        if head.returncode != 0:
            lines.append(f"Recent commits: unavailable ({head.stderr.strip()})")
            return "\n".join(lines) + "\n"
        result = _run_git(["log", "-5", "--oneline"], cwd=git_root, timeout=5)
    except subprocess.TimeoutExpired:
        lines.append("Recent commits: unavailable (git log timed out)")
        return "\n".join(lines) + "\n"
    if result.returncode == 0 and result.stdout.strip():
        lines.append("Recent commits:")
        for commit_line in result.stdout.strip().split("\n"):
            lines.append(f"  {commit_line}")
    elif result.returncode != 0:
        lines.append(f"Recent commits: unavailable ({result.stderr.strip()})")

    return "\n".join(lines) + "\n"


def build_git_instructions_prompt() -> str:
    """Static git and GitHub rules for the system prompt.

    Static (no dynamic git state), so it is registered on the cached
    WORKSPACE layer, NOT alongside build_git_status_prompt on the dynamic
    layer. git and gh have no tool of their own: both run through Bash, so
    the permission mode decides each command and these rules say when one is
    wanted.
    """
    return """# Git and GitHub

git and gh run through Bash with the user's own credentials. There is no
separate git or GitHub tool.

- Commit or push only when the user asks. A request to write or draft a
  commit message or a pull request text is a request for the text only.
- If the current branch is the default branch, make a new branch before you
  commit work for a pull request.
- Do not commit files that likely hold secrets (.env, credentials, key
  files). If the user asks for one of them by name, warn the user first.
- Stage the files you changed, not everything. Match the style of the
  repository's recent commit messages (`git log`) and say why the change
  was made.
- Never force-push, rewrite published history, skip hooks (--no-verify) or
  change git config unless the user asks for that exact step.
- Use `gh` for pull requests, issues, releases, checks and the GitHub API.
  Never close, merge or delete a pull request, an issue, a branch, a
  release or a repository unless the user asks for that exact step.
- Report a git or gh step as done only after its command succeeded.

Pull request title: short, under 70 characters. Body:
## Summary
<1-3 bullet points>

## Files changed
<bullet points on files created/deleted/modified>

## Test plan
<bulleted checklist>

Whisper's dev server watches the workspace tree, so a git command that
rewrites files across it (`git switch`, `git checkout`, `git merge`,
`git rebase`, `git reset --hard`, `git stash pop` or `apply`) can trigger a
reload that ends the chat session. Confirm with the user before you run one.

Never ask the user to run a fetch or pull for you.
"""
