"""
Git tool definitions: the git steps that carry an approval card or a secret
scan (clone, commit, push, pull, push and open a pull request). Every other
git command runs through the shell (server/tool_surface.py).

Tool schemas follow Whisper's existing tool_pool pattern: each tool is a dict
with name, description, and input_schema. Executor functions are registered
separately in executor.py via @register_executor.
"""

GIT_TOOLS = [
    {
        "name": "git_clone",
        "description": (
            "[Git] Clone a remote repository and (by default) open it as the workspace. "
            "This is the ONLY git tool that does NOT require a connected workspace: "
            "use it when the user says 'clone X', 'pull this repo', 'open https://github.com/...', "
            "or 'set up <repo>'. Refuses overwriting an existing non-empty directory. "
            "Fails fast on missing credentials (no hanging on prompts)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Remote repository URL. Accepts https://, ssh://, or git@host:path form.",
                },
                "dest": {
                    "type": "string",
                    "description": "Local destination directory. Optional; defaults to ~/Documents/<repo-name>. Must not exist or must be empty.",
                },
                "open": {
                    "type": "boolean",
                    "description": "After cloning, connect the cloned directory as the workspace. Default true.",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "git_add_commit",
        "description": (
            "[Git] Stage files and create a git commit. Specify files to stage "
            "or set 'all' to stage every change, new files included. Never "
            "amends. Refuses a commit whose staged changes contain a real secret "
            "(a key or password value, reported by file and line); file names "
            "never block it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Files to stage (relative paths). If empty and 'all' is true, stages all changes.",
                },
                "message": {
                    "type": "string",
                    "description": "Commit message.",
                },
                "all": {
                    "type": "boolean",
                    "description": "Stage every change, new (untracked, not ignored) files included. Default false.",
                },
            },
            "required": ["message"],
        },
    },
    {
        "name": "git_push",
        "description": (
            "[Git] Push commits to the remote repository. Sets upstream tracking on first push."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "branch": {
                    "type": "string",
                    "description": "Branch to push. Defaults to current branch.",
                },
                "set_upstream": {
                    "type": "boolean",
                    "description": "Set upstream tracking (-u flag). Default true for new branches.",
                },
            },
        },
    },
    {
        "name": "git_pull",
        "description": (
            "[Git] Pull a branch from its remote into the working tree, fast-forward only "
            "unless rebase is set. Needs the user's approval. If the branch has diverged "
            "the pull is refused with the reason instead of creating a merge commit."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "remote": {
                    "type": "string",
                    "description": "Remote to pull from. Defaults to origin.",
                },
                "branch": {
                    "type": "string",
                    "description": "Branch to pull. Defaults to the current branch.",
                },
                "rebase": {
                    "type": "boolean",
                    "description": "Rebase local commits on top of the remote instead of "
                    "requiring a fast-forward.",
                },
            },
        },
    },
    {
        "name": "git_push_pr",
        "description": (
            "[Git] Push current branch and create a GitHub pull request. "
            "Requires the 'gh' CLI to be installed and authenticated. "
            "Will suggest creating a new branch if on the default branch."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "PR title (short, under 70 chars).",
                },
                "body": {
                    "type": "string",
                    "description": "PR body/description in markdown.",
                },
                "base": {
                    "type": "string",
                    "description": "Base branch for the PR. Defaults to repo default branch.",
                },
            },
            "required": ["title"],
        },
    },
]


def get_git_tools() -> list[dict]:
    """Return all git tool definitions for the tool pool."""
    return GIT_TOOLS
