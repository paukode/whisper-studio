"""Tool schemas advertised to the model.

Four schema groups, ALL returned unconditionally: the tool catalog is
byte-stable across workspace connect/disconnect so the prompt-prefix cache
survives the flip (register always, refuse at execution):
- get_global_workspace_tools(): ws_open_folder, so the model can connect a
  workspace mid-conversation.
- get_workspace_write_tools(): the five file-write tools. With no workspace,
  the write tools and ws_create_file work in the session's own scratch
  folder (server.workspace.state.work_root); save_file saves to ~/Documents
  (or the path the user named) through the save approval.
- get_workspace_tools(): read/list/grep/glob, the write tools and
  ws_run_command, which runs in the scratch folder when no workspace is
  connected; the search tools answer "No workspace connected."
- get_worktree_tools(): executors refuse when the workspace is not a git repo.
"""

from server.executors.tools import SECRET_ACCESS_SCHEMA


def get_global_workspace_tools() -> list[dict]:
    """Tools always available regardless of whether a workspace is connected."""
    return [
        {
            "name": "ws_open_folder",
            "description": (
                "[Workspace] Open (connect) a folder as the workspace when the user asks to open, "
                "connect or switch to a folder or project. Give the path as said (~ and absolute "
                "paths work) or just the folder name: a name is looked up case-insensitively and "
                "spelling-tolerantly under its parent, the usual roots (~, ~/Documents, ~/Desktop, "
                "~/Downloads, ~/Developer, ~/Projects) and recent workspaces. One confident match "
                "opens; several matches come back as candidates for you to confirm with the user "
                "(ask_user_question) before calling again with the chosen path. When a DIFFERENT "
                "workspace is already connected, pass switch=true if the user explicitly asked to "
                "open or switch to this folder; otherwise keep using the connected one. Pass "
                "create=true only when the user asked for a NEW folder. Opening a folder outside "
                "the connected workspace follows the permission mode, which can ask the user."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "Folder path or name, e.g. '~/Documents/ml-ops', 'ml-ops', or the "
                            "user's words 'the ml-ops folder in Documents'"
                        ),
                    },
                    "switch": {
                        "type": "boolean",
                        "description": (
                            "true when the user explicitly asked to open or switch to this folder "
                            "while another workspace is connected"
                        ),
                    },
                    "create": {
                        "type": "boolean",
                        "description": "true only when the user asked to create a new folder",
                    },
                },
                "required": ["path"],
            },
        },
    ]


def get_workspace_tools() -> list[dict]:
    # Deliberately NOT gated on a connected workspace: the tool catalog must be
    # byte-stable across connect/disconnect so the prompt-prefix cache
    # survives the flip. Every executor behind these schemas answers
    # "No workspace connected." at execution when there is none.
    read_tools = [
        {
            "name": "ws_read_file",
            "description": (
                "[Workspace] Read a file from the connected codebase, or any other readable file "
                "on this Mac by absolute path. Returns the content with line numbers: the whole "
                "file by default. When you already know which part you need, read only that part "
                "with offset and limit. A large file (over about 25,000 tokens or 256 KB) is not "
                "returned whole: the call returns its size, and you then read a range or find "
                "the part with ws_grep. A repeat of a read whose result is still in this "
                "conversation returns one sentence while the file is unchanged, so use the "
                "earlier result."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path within the workspace (e.g. 'src/main.py'), or an absolute path anywhere (the scratch folder, a file elsewhere on this Mac; ~ is expanded). Reading never asks, except a credential store such as ~/.ssh or ~/.aws, which follows the permission mode (Bypass reads it, other modes ask first).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Start line (1-based). Give it with limit to read one part of the file.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max lines to return, from offset (or from the first line).",
                    },
                },
                "required": ["path"],
            },
        },
        {
            "name": "ws_list_directory",
            "description": "[Workspace] List files and directories in a workspace directory, or in any other readable folder on this Mac by absolute path.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path ('' or '.' for the workspace root), or an absolute path anywhere (~ is expanded). Reading never asks, except a credential store, which follows the permission mode (Bypass reads it, other modes ask first).",
                    }
                },
                "required": ["path"],
            },
        },
        {
            "name": "ws_grep",
            "description": (
                "[Workspace] Search file contents with regex powered by ripgrep. "
                "Default mode (files_with_matches) returns only file paths for minimal token usage. "
                "Use output_mode='content' for matching lines, 'count' for per-file match counts."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex pattern to search for"},
                    "output_mode": {
                        "type": "string",
                        "enum": ["files_with_matches", "content", "count"],
                        "description": "Output format. files_with_matches (default): file paths only. content: matching lines. count: per-file counts.",
                    },
                    "glob": {
                        "type": "string",
                        "description": "File glob filter. Supports comma-separated (*.js,*.ts), brace-expanded (*.{ts,tsx}), or space-separated patterns.",
                    },
                    "type": {
                        "type": "string",
                        "description": "File type filter using ripgrep types, e.g. 'py', 'js', 'rust'. More efficient than glob for standard types.",
                    },
                    "case_sensitive": {
                        "type": "boolean",
                        "description": "Case-sensitive search. Default false (case-insensitive).",
                    },
                    "context": {
                        "type": "integer",
                        "description": "Lines of context before and after each match (content mode only). Supersedes context_before/context_after.",
                    },
                    "context_before": {
                        "type": "integer",
                        "description": "Lines before each match (content mode only).",
                    },
                    "context_after": {
                        "type": "integer",
                        "description": "Lines after each match (content mode only).",
                    },
                    "show_line_numbers": {
                        "type": "boolean",
                        "description": "Show line numbers in content mode. Default true.",
                    },
                    "max_columns": {
                        "type": "integer",
                        "description": "Max characters per line in content mode (default 600). Set 0 to disable.",
                    },
                    "multiline": {
                        "type": "boolean",
                        "description": "Enable multiline mode where . matches newlines and patterns can span lines. Default false.",
                    },
                    "head_limit": {
                        "type": "integer",
                        "description": "Max results to return (default 200). Set 0 for unlimited.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Skip this many results for pagination. Default 0.",
                    },
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "ws_glob",
            "description": (
                "[Workspace] Find files by glob pattern. Returns file paths sorted by modification time (most recent first)."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Glob pattern, e.g. '**/*.py' or 'src/**/test_*.js'",
                    },
                    "head_limit": {
                        "type": "integer",
                        "description": "Max files to return (default 500). Set 0 for unlimited.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Skip this many results for pagination. Default 0.",
                    },
                },
                "required": ["pattern"],
            },
        },
        {
            "name": "workspace_semantic_search",
            "description": (
                "[Workspace] Semantic search over the indexed workspace by meaning, not keywords. "
                "Covers ALL indexed files (code, PDFs, Word docs, spreadsheets, and scanned/"
                "image documents OCR'd at index time), so it sees content ws_grep cannot. "
                "Embeds your natural-language query and returns the most relevant passages "
                "(file paths + line ranges + snippets) plus passages linked through shared "
                "entities (a knowledge-graph hop). PREFER THIS for any question about what the "
                "workspace's files or documents say, or when you don't know the exact term to "
                "grep for. ALWAYS cite the source files it returns, copying the markdown "
                "[path:lines](#wsfile=...&L=start-end) links from the results exactly so the "
                "user can open them at the cited lines in the side panel, and end your answer "
                "with a 'Sources' section listing those links. "
                "Requires the workspace to be indexed; returns a notice if it isn't."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Natural-language description of what you're looking for, e.g. 'where are uploads cancelled' or 'retry/backoff logic'",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max matches to return (default 8, max 25).",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "workspace_graph_query",
            "description": (
                "[Workspace] Look up TYPED RELATIONSHIPS about a specific entity (person, "
                "organization, project, product…) in the indexed knowledge graph: who they "
                "work with, what they own or contributed to, where they are located, and so "
                "on, aggregated across all indexed files with a confidence and source "
                "citation for each fact. PREFER THIS over semantic search for direct "
                "relationship questions ('who works at X', 'what does Y depend on', 'who are "
                "the parties to Z'). Cite the [path:lines](#wsfile=...&L=start-end) links it "
                "returns exactly and end with a 'Sources' section. Requires the workspace to "
                "be indexed with typed relations enabled; returns a notice otherwise."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "entity": {
                        "type": "string",
                        "description": "The entity to look up, e.g. a person or organization name.",
                    },
                    "predicate": {
                        "type": "string",
                        "description": "Optional: restrict to one relationship type, e.g. works_at, owns, located_in.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max facts to return (default 15, max 40).",
                    },
                },
                "required": ["entity"],
            },
        },
    ]
    return read_tools + get_workspace_write_tools() + _run_command_tool()


def get_workspace_write_tools() -> list[dict]:
    """The file-write tools, advertised with or without a connected workspace.

    With no workspace, ws_write_file, ws_edit_file, ws_delete_file and
    ws_create_file work in the session's own scratch folder
    (server.workspace.state.work_root). save_file saves to ~/Documents (or a
    path the user named) through the save approval.

    ws_run_command is not here: it is advertised by get_workspace_tools and
    runs in the scratch folder without a workspace.
    """
    return [
        {
            "name": "ws_write_file",
            "description": (
                "[Workspace] Replace the whole content of an existing file. Provide the full new "
                "content. Use it only for a real complete rewrite: to change part of a file, "
                "prefer ws_edit_file, which sends only the changed text. The result is one line "
                "with the path, and you then know the file as you wrote it: do not read it "
                "again to check. May ask the user for approval, depending on the permission mode. "
                "If no workspace is "
                "connected, a relative path is in this session's scratch folder."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path of the file to modify, or the absolute path of a scratch file",
                    },
                    "content": {"type": "string", "description": "The complete new file content"},
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "ws_create_file",
            "description": (
                "[Workspace] Create a new file (to change an existing one, prefer "
                "ws_edit_file). May ask the user for approval, depending on the permission "
                "mode. "
                "Parent directories are created automatically, so never create them "
                "as a separate step. Do not read the file first; it does not exist yet. "
                "If a workspace is connected, `path` is workspace-relative; the scratch folder is "
                "reachable by its absolute path, and any other absolute path is saved there once "
                "the user confirms it on the approval card. If none is "
                "connected, `path` is relative to this session's scratch folder, your working "
                "folder. Make a result file only for a file the user asked for (otherwise the "
                "content belongs in your reply); the helper files of the work go there too. "
                "When the user named a place, pass destination_path "
                "resolved from their own words ('in Downloads' -> '~/Downloads/notes.txt'); "
                "the user confirms that exact path on the approval card."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path for the new file, or the absolute path of a scratch file. Used as the default filename when no workspace is connected.",
                    },
                    "content": {"type": "string", "description": "File content"},
                    "destination_path": {
                        "type": "string",
                        "description": "Full destination path resolved from the user's words, e.g. '~/Downloads/notes.txt' (~ allowed), for a file that belongs outside the connected workspace. Omit it for workspace files and when the user named no location (without a workspace the file is made in the session's scratch folder).",
                    },
                },
                "required": ["path", "content"],
            },
        },
        {
            "name": "save_file",
            "description": (
                "[Workspace] Save a file the user asked for directly to their disk: they said "
                "save, export or download, or named a file, a format or a folder. Without such "
                "a request the content belongs in your reply. Save it in ONE call and never "
                "ask the user where: if they named a location ('in Downloads', 'on my "
                "Desktop', a full path), resolve it yourself and pass destination_path (~ is "
                "allowed, e.g. '~/Downloads/report.pdf'); if they named none, omit "
                "destination_path and the file is made in this session's scratch folder: link "
                "it in your reply and offer to open it or to save it where the user wants. "
                "For a place outside the scratch folder the user confirms the exact path on an "
                "approval card; your reply must tell the user the full path the file was "
                "saved to. Use ws_create_file instead for files that belong in the "
                "connected workspace."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Filename including extension, e.g. 'report.pdf'",
                    },
                    "content": {
                        "type": "string",
                        "description": "File content: plain text, or base64 if content_encoding is 'base64'",
                    },
                    "content_encoding": {
                        "type": "string",
                        "enum": ["utf-8", "base64"],
                        "description": "Encoding of `content`. Default 'utf-8'. Use 'base64' for binary files.",
                    },
                    "suggested_location": {
                        "type": "string",
                        "enum": ["Documents", "Downloads"],
                        "description": "Only when the user named this folder and no full path. Omit it when they named no place.",
                    },
                    "destination_path": {
                        "type": "string",
                        "description": "Full destination path resolved from the user's words, e.g. '~/Downloads/report.pdf'. Omit only when the user named no location.",
                    },
                },
                "required": ["filename", "content"],
            },
        },
        {
            "name": "ws_edit_file",
            "description": (
                "[Workspace] Edit an existing file by replacing a specific string. "
                "Prefer it over ws_write_file for every change that is not a complete rewrite: "
                "it sends only the changed text. The result is one line with the path and the "
                "number of replacements, so do not read the file again to check the edit. "
                "The old_string must match EXACTLY (including indentation). "
                "The old_string must be unique in the file. "
                "No ws_read_file is needed first when you already know the exact text. "
                "Set replace_all=true to replace every occurrence. "
                "Handles typographic quote normalization automatically."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path of the file to edit, or the absolute path of a scratch file",
                    },
                    "old_string": {
                        "type": "string",
                        "description": "The exact text to find and replace. Must be unique in the file unless replace_all is true.",
                    },
                    "new_string": {
                        "type": "string",
                        "description": "The replacement text. Must differ from old_string.",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace all occurrences of old_string. Default false (replace first unique match only).",
                    },
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
        {
            "name": "ws_delete_file",
            "description": (
                "[Workspace] Delete a file. Requires user approval. "
                "If no workspace is connected, a relative path is in this session's scratch folder."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path of the file to delete, or the absolute path of a scratch file",
                    }
                },
                "required": ["path"],
            },
        },
    ]


def _run_command_tool() -> list[dict]:
    """ws_run_command: needs a real workspace, so it is never advertised without one."""
    return [
        {
            "name": "ws_run_command",
            "description": (
                "[Workspace] Run a shell command. It starts where the previous command "
                "ended (a `cd` carries over to later calls), in the workspace folder at "
                "first; the ws_* file tools always resolve relative paths from the "
                "workspace folder. "
                "A write command may ask the user for approval, depending on the permission "
                "mode. Read-only commands run directly. "
                "Its python3 is the system one and lacks this app's libraries, so prefer "
                "run_python for Python and office_script for documents; do not reuse other "
                "projects' virtualenvs or look for interpreters, and put any package a shell "
                "task needs into a fresh virtualenv in this session's scratch folder, not in "
                "the workspace. "
                "Commands that take longer than 30s keep running as a background task (the "
                "same process is handed off, not restarted). Set run_in_background=true to "
                "start in background immediately for known long-running commands. In a "
                "chat, a finished background command's result comes back to you on its own, "
                "so do not poll it; task_status and task_output read a task earlier. ps "
                "cannot run here (macOS refuses setuid programs in the sandbox): use "
                "pgrep -fl <pattern> to find processes."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"},
                    "run_in_background": {
                        "type": "boolean",
                        "description": "Start the command in background immediately. Use for commands you know will take a long time (builds, large tests). Default false.",
                    },
                    "secret_access": SECRET_ACCESS_SCHEMA,
                },
                "required": ["command"],
            },
        },
    ]


def get_worktree_tools() -> list[dict]:
    """The worktree tools. Unconditional for catalog stability (see
    get_workspace_tools), their executors refuse at execution when no
    workspace is connected or the workspace is not a git repo."""
    return [
        {
            "name": "ws_create_worktree",
            "description": (
                "[Workspace] Create an isolated git worktree branch for multi-file changes. "
                "Changes are sandboxed until merged. Returns the worktree name and branch."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Worktree name (e.g. 'feature-auth'). Auto-generated if omitted.",
                    },
                },
            },
        },
        {
            "name": "ws_diff_worktree",
            "description": "[Workspace] Show the diff between the worktree branch and the main branch.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Worktree name"},
                },
                "required": ["name"],
            },
        },
        {
            "name": "ws_merge_worktree",
            "description": (
                "[Workspace] Merge a worktree branch back into the current branch "
                "(git merge --no-ff). Follows the permission mode: Bypass merges with no "
                "card, Don't ask and unattended runs refuse, the other modes show an "
                "approval card naming the branch and the target."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Worktree name to merge"},
                },
                "required": ["name"],
            },
        },
    ]
