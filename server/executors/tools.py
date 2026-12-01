"""Native tool schemas for the executor-backed core tools.

Pure data: no imports, no side effects (mirrors server/agent_tools/schemas.py).
The implementations live in sibling modules (code.py, content.py, web.py,
terminal_run.py, tool_script.py) and are dispatched by name through the
bare-executor fallthrough in server/skills.execute_tool.
"""

# The ``secret_access`` property of the command tools (run_python,
# terminal_run, ws_run_command): one text, so the three never drift. The
# policy behind it lives in server/security/secret_reads.py.
SECRET_ACCESS_SCHEMA = {
    "type": "boolean",
    "description": (
        "Set true only when the command must read the macOS Keychain or a "
        "credential store (security, codesign, notarytool, ~/.ssh, ~/.aws and "
        "similar). The sandbox hides them otherwise. In Bypass mode they are "
        "readable anyway; in other modes the user approves this exact command "
        "first, and Don't ask mode refuses it. Writes to them stay blocked."
    ),
}

AWS_BOTO3_TOOL = {
    "name": "aws_boto3",
    "description": (
        "Runs one read-only AWS API call via boto3 and returns the JSON response. Only "
        "client methods whose snake_case names start with list, get, describe, head, "
        "query, search, lookup, batch_get, scan, or select are allowed; anything else is "
        "rejected with an explanation. Use for every AWS read, including inventories, "
        "resource status, configuration, CloudWatch data, Bedrock model ids, and caller "
        "identity. Do not use for writes (create, update, delete, put, tag), for methods "
        "outside the allowlist such as check_*, simulate_*, or generate_presigned_url, "
        "or for high-level CLI features like s3 sync; route those to aws_cli, which asks "
        "the user for approval. Runs instantly with no approval prompt. Output has "
        "ResponseMetadata removed. Region "
        "defaults to us-east-1."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "service": {
                "type": "string",
                "description": (
                    "AWS service name for boto3.client(), e.g. s3, ec2, bedrock, iam, "
                    "lambda, dynamodb, ecs, rds, cloudwatch, logs, sns, sqs, sts."
                ),
            },
            "method": {
                "type": "string",
                "description": (
                    "Read-only boto3 client method in snake_case. Must start with list, "
                    "get, describe, head, query, search, lookup, batch_get, scan, or "
                    "select (e.g. list_buckets, describe_instances, "
                    "list_foundation_models, get_caller_identity)."
                ),
            },
            "params": {
                "type": "object",
                "description": (
                    "Keyword arguments for the method, as a JSON object with exact "
                    "PascalCase boto3 parameter names. Example: {'Filters': [{'Name': "
                    "'instance-state-name', 'Values': ['running']}]} or {'Bucket': "
                    "'my-bucket', 'MaxKeys': 20}. Use MaxResults / NextToken to paginate."
                ),
            },
            "region": {
                "type": "string",
                "description": "AWS region. Optional; defaults to us-east-1.",
            },
        },
        "required": ["service", "method"],
    },
}

AWS_CLI_TOOL = {
    "name": "aws_cli",
    "description": (
        "Builds and runs AWS CLI commands for write and modify operations (create, "
        "delete, update, put, deploy, tag, terminate) and for operations aws_boto3 "
        "rejects, such as s3 sync or cp, presigned URLs, and check_* or simulate_* "
        "methods. The command runs in a sandbox with the user's AWS credentials and is "
        "shown on an approval card before it executes, so route mutations here rather "
        'than through terminal_run. It must start with "aws ", has a 30s default '
        "timeout, and output is truncated at 10,000 characters. It runs one aws "
        "command with no shell: pipes, redirects, ;, &&, $VARIABLES and $() do not "
        "work, so send one command per call with literal values (run a read via "
        "aws_boto3 first to get them). Quote arguments as in a shell, and wrap "
        "--query JMESPath filters in single quotes. When a mutating command is "
        "missing a required parameter, set "
        "mode to check_params to return a parameter checklist for the user instead of "
        "running. For ordinary reads (list, describe, get) use aws_boto3 instead; it is "
        "faster and needs no approval."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": (
                    "Full AWS CLI command starting with 'aws ' (e.g. aws s3api "
                    "create-bucket --bucket my-bucket --region eu-west-1). One aws "
                    "command, no shell: no pipes, redirects, ;, && or $() "
                    "substitution; single-quote any --query JMESPath. In "
                    "check_params mode this field instead carries the plain-text "
                    "parameter checklist to show the user."
                ),
            },
            "mode": {
                "type": "string",
                "description": (
                    "Closed set: 'execute' or empty requests user approval and runs the "
                    "command; 'check_params' skips approval and execution and returns "
                    "the checklist text in `command` so it can be presented to the user."
                ),
            },
        },
        "required": ["command"],
    },
}

RUN_PYTHON_TOOL = {
    "name": "run_python",
    "description": (
        "Executes a self-contained Python 3 script in an OS-sandboxed subprocess and "
        "returns combined stdout and stderr. The interpreter is this app's own, with "
        "pandas, numpy, openpyxl, python-docx, python-pptx, lxml, Pillow and boto3 "
        "installed: use it as is instead of checking other Python installations. A "
        "call may ask the user for approval, depending on the permission mode. "
        "Use for calculations, data analysis, text "
        "processing, parsing, and quick prototyping when no shell is needed. The cwd "
        "is the connected workspace. With no workspace the script starts in /tmp, not "
        "in the scratch folder, so give files there by the scratch folder's absolute "
        "path. WRITES are OS-confined to the workspace "
        "plus this session's scratch folder, temp and ~/.aws (workspace-write); "
        "when the script genuinely must "
        "write elsewhere, retry with sandbox_permissions='danger-full-access' plus a "
        "one-line justification, which always asks the user per call. Limits are a 90 "
        "second timeout, no stdin, and no state between calls; credential stores "
        "like the Keychain and ~/.ssh are hidden unless secret_access is set (~/.aws "
        "is always readable), and AWS write operations are "
        "blocked in-process (only read-shaped boto3 calls pass). Results appear only "
        "if printed; bare expressions are not echoed. Do not use for shell commands "
        "(use terminal_run) or for read-only AWS queries (prefer aws_boto3, which "
        "needs no approval)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "Complete Python 3 script. Print anything that should be returned; "
                    "bare expressions are not echoed. No state persists between calls, "
                    "stdin is unavailable, 90 second limit, network access is allowed."
                ),
            },
            "sandbox_permissions": {
                "type": "string",
                "enum": ["workspace-write", "read-only", "danger-full-access"],
                "description": (
                    "Filesystem confinement. Omit for the default workspace-write "
                    "(writes limited to the workspace, this session's scratch folder, "
                    "temp, and ~/.aws). read-only "
                    "denies all writes. danger-full-access lifts the write limits but "
                    "still runs inside the OS sandbox (setuid programs such as ps and a "
                    "nested sandbox-exec still fail), requires justification, and "
                    "always triggers a per-call approval prompt."
                ),
            },
            "justification": {
                "type": "string",
                "description": (
                    "One line explaining why writes outside the workspace are needed. "
                    "Required with sandbox_permissions='danger-full-access'; shown "
                    "verbatim on the user's approval card."
                ),
            },
            "secret_access": SECRET_ACCESS_SCHEMA,
        },
        "required": ["code"],
    },
}

TERMINAL_RUN_TOOL = {
    "name": "terminal_run",
    "description": (
        "Runs a one-shot, non-interactive shell command and returns the exit code plus "
        "combined stdout/stderr. Prefer this over asking the user to run something "
        "themselves; asking is friction, this is one approval click. mode=sandbox "
        "(default) uses a hidden ephemeral PTY with a minimal rc-free shell, sandboxed "
        "away from secrets, with WRITES confined by the OS to the connected workspace "
        "plus this session's scratch folder and temp (workspace-write), wherever the "
        "command starts; with no workspace, only the scratch folder and temp. npm, pip "
        "and uv keep their caches in that scratch folder. When a command genuinely must "
        "write elsewhere, retry it with sandbox_permissions='danger-full-access' plus a one-line "
        "justification; that always asks the user to approve that exact command, even "
        "when commands are otherwise session-approved. mode=visible types the command "
        "into the user's terminal panel so they can watch: it opens the panel, and a "
        "new terminal (in cwd, else the workspace) when none is open or the open one "
        "is busy. A visible run that timed out keeps running there, and further visible "
        "runs are refused until it ends. It runs in that terminal's current folder with no "
        "write confinement, "
        "so it asks the user to approve in every permission mode except Bypass. "
        "Use it only when the user asks to see it run. A sandbox call may ask for "
        "approval, depending on the permission mode, and every call is "
        "validated first; dangerous commands and interactive ones that wait for "
        "stdin (vim, less, top, watch, ssh without BatchMode=yes, sudo without -n) are "
        "refused before running. Default timeout 30s, max 300s; on timeout partial "
        "output is returned. Works without a connected workspace, but prefer "
        "ws_run_command for project commands when a workspace is connected. Not for "
        "long-running servers or watch loops; use preview_start for anything that "
        "serves a page."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": (
                    "The shell command to execute, single line; compose with && ; or "
                    "pipes. Must be non-interactive."
                ),
            },
            "mode": {
                "type": "string",
                "description": (
                    "Either sandbox (default; hidden ephemeral PTY, invisible to the "
                    "user) or visible (types into the user's terminal panel, opening "
                    "one if needed; asks the user to approve except in Bypass)."
                ),
            },
            "timeout": {
                "type": "number",
                "description": (
                    "Seconds before the command is killed. Default 30, max 300. Pass it "
                    "explicitly when the command is expected to be slow, such as a "
                    "large install."
                ),
            },
            "cwd": {
                "type": "string",
                "description": (
                    "Working directory for sandbox mode. Defaults to the workspace path "
                    "if connected. With no workspace it defaults to $HOME, where a sandboxed "
                    "command cannot write: pass the scratch folder's absolute path to work "
                    "there. A relative path is resolved against the "
                    "workspace. Supports ~ expansion; a nonexistent path falls back "
                    "silently. Visible mode ignores it and runs in the terminal's "
                    "current folder."
                ),
            },
            "sandbox_permissions": {
                "type": "string",
                "enum": ["workspace-write", "read-only", "danger-full-access"],
                "description": (
                    "Filesystem confinement for sandbox mode. Omit for the default "
                    "workspace-write (writes limited to the workspace, this session's "
                    "scratch folder and temp, not to cwd). read-only denies "
                    "all writes. danger-full-access lifts the write limits but still "
                    "runs inside the OS sandbox (setuid programs such as ps and a "
                    "nested sandbox-exec still fail), requires justification, and "
                    "always triggers a per-call approval prompt; "
                    "use it only after a workspace-write run was blocked by the "
                    "sandbox, or when the task clearly requires writing outside the "
                    "workspace and the scratch folder."
                ),
            },
            "justification": {
                "type": "string",
                "description": (
                    "One line explaining why writes outside the workspace are needed. "
                    "Required with sandbox_permissions='danger-full-access'; shown "
                    "verbatim on the user's approval card."
                ),
            },
            "secret_access": SECRET_ACCESS_SCHEMA,
        },
        "required": ["command"],
    },
}

TERMINAL_SEND_TOOL = {
    "name": "terminal_send",
    "description": (
        "Sends input to a PERSISTENT interactive terminal for this chat and returns "
        "as soon as the program is ready for more input, with a readiness verdict. "
        "Use this to drive REPLs and programs that prompt for input (python3, a "
        "database shell, an installer that asks yes/no), where terminal_run's "
        "one-shot model does not fit. The terminal opens automatically on first use "
        "and keeps its state (variables, cwd, shell history) between calls. The "
        "result starts with wait_reason: inferred_idle (output went quiet and the "
        "program appears to be waiting for input, so send the next line), timeout (still producing output past the budget; call again to "
        "keep reading), or session_exit (the shell exited). Send an empty string to "
        "just read pending output without typing. A call may ask for approval, "
        "depending on the permission mode, and "
        "the first command line is validated. Default read budget 10s, max 300s. "
        "Writes are confined to the workspace, this session's scratch folder and "
        "temp; a new workspace opens a fresh terminal. Call terminal_close when done. "
        "With target='visible' it sends only Ctrl-C to the user's visible terminal, and "
        "only to stop your own terminal_run mode='visible' that timed out and still runs "
        "there."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "input": {
                "type": "string",
                "description": (
                    "Text to type into the terminal. A trailing newline is added if "
                    "absent so a line-reading REPL sees a complete line. Use '' to "
                    "read pending output without sending input. Send \\x03 (Ctrl-C), "
                    "\\x04 (Ctrl-D/EOF) or \\x11 (Ctrl-Q) on its own, with no other "
                    "text; other control bytes are refused."
                ),
            },
            "timeout": {
                "type": "number",
                "description": (
                    "Seconds to wait for the program to settle before returning. "
                    "Default 10, max 300."
                ),
            },
            "target": {
                "type": "string",
                "enum": ["interactive", "visible"],
                "description": (
                    "interactive (default): this chat's persistent terminal. visible: "
                    "the user's visible terminal, for Ctrl-C only (\\x03 with no other "
                    "text) while your own timed-out visible run still runs there."
                ),
            },
            "cwd": {
                "type": "string",
                "description": (
                    "Working directory for the terminal when it is first opened. "
                    "Ignored on later sends (the session persists). Defaults to the "
                    "workspace path if connected, else $HOME. A relative path is "
                    "resolved against the workspace."
                ),
            },
        },
        "required": ["input"],
    },
}

TERMINAL_CLOSE_TOOL = {
    "name": "terminal_close",
    "description": (
        "Closes this chat's persistent interactive terminal (opened by terminal_send) "
        "and kills its process tree. Call it when finished with an interactive "
        "session to free the PTY; a later terminal_send just opens a fresh one."
    ),
    "input_schema": {"type": "object", "properties": {}},
}

RUN_TOOL_SCRIPT_TOOL = {
    "name": "run_tool_script",
    "description": (
        "Runs a short JavaScript program that orchestrates READ-ONLY tools and "
        "returns one final value, so a tool-heavy task (read many files, grep, run "
        "several searches, then combine) happens in ONE turn instead of a round trip "
        "per tool call. Every intermediate result stays in the program's variables "
        "and never enters the conversation, which is a large token saving on "
        "multi-step reads. Inside the script, call tools as `await tools.NAME(args)` "
        "(e.g. `await tools.ws_read_file({path:'x.py'})`, `await tools.ws_glob("
        "{pattern:'**/*.ts'})`, `await tools.ws_grep({pattern:'TODO'})`, "
        "`await tools.web_fetch({url})`, `await tools.aws_boto3({service,method})`); "
        "each returns the tool's output as a string. Only read-only tools are "
        "allowed, MCP tools included when their server or the user marks them "
        "read-only. A write, run, or approval-requiring tool throws, so do those as "
        "normal tool calls instead. Standard JS is available (JSON, Array, Promise, "
        "await, Promise.all); no fs, network, or process access. End the program "
        "with `return <value>` (a string or a JSON-serializable object); that value "
        "is the result. Use log('...') for progress notes. Every call is approval-"
        "gated (the script is approved once, not each inner tool call). Prefer this "
        "over many separate read tool calls when the reads feed one answer."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "code": {
                "type": "string",
                "description": (
                    "The JavaScript program body. Use `await tools.NAME(args)` for "
                    "each read-only tool call and finish with `return <value>`. Top-"
                    "level await and return are supported."
                ),
            },
        },
        "required": ["code"],
    },
}

WEB_FETCH_TOOL = {
    "name": "web_fetch",
    "description": (
        "Fetches a single public web page over HTTP(S) and returns its text as a "
        "header (URL, HTTP status, title) plus the content converted from HTML to "
        "plain text with heading and list markers, truncated at 30,000 characters. Use "
        "when the user provides a URL or a specific known page must be read. Use "
        "web_search first when the page must be found. Limits are a 15 second timeout "
        "and no JavaScript rendering, so script-heavy pages may return little text; "
        "localhost, private, and cloud-metadata addresses are blocked; https is "
        "assumed when the scheme is missing; HTTP errors are reported in the Status "
        "line instead of failing. Not for local files (use ws_read_file) or "
        "interactive pages."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "The full URL to fetch. https:// is assumed if no scheme is given.",
            },
        },
        "required": ["url"],
    },
}

WEB_SEARCH_TOOL = {
    "name": "web_search",
    "description": (
        "Searches the web via the Tavily API and returns up to 5 results, each with "
        "title, URL, and a short content snippet. Use for current events, prices, "
        "versions, docs, and any fact that may postdate training. Results are snippets "
        "only; follow up with web_fetch on the most promising URL when full page "
        "content is needed. Requires a Tavily API key (app Settings or the "
        "TAVILY_API_KEY environment variable); without one the tool explains the "
        "fallback options instead of returning results, so a non-result response means "
        "setup is needed, not that nothing was found. Do not use when the user already "
        "supplied the exact URL (use web_fetch) or for questions answerable from the "
        "conversation."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The search query.",
            },
        },
        "required": ["query"],
    },
}

SUMMARIZE_TRANSCRIPT_TOOL = {
    "name": "summarize_transcript",
    "description": (
        "Summarizes the live or recorded session transcript captured by this app in "
        "one of four fixed styles. Takes no text input; the server supplies the "
        "current transcript automatically and returns it with formatting instructions "
        "for the chosen style, from which the assistant writes the summary. Use when "
        "the user wants quick action items, key points, a short brief, or basic "
        "meeting notes of what was said in the current session. Do not use for notes "
        "or text the user pasted into chat. Not for attached files (use "
        "analyze_document). Returns a no-transcript message when nothing has been "
        "transcribed yet."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "style": {
                "type": "string",
                "description": (
                    "One of action_items (tasks and commitments with owners when "
                    "mentioned), meeting_notes (attendees if identifiable, topics, "
                    "decisions, actions), key_points (bulleted takeaways), or brief "
                    "(2-3 sentences)."
                ),
                "enum": ["action_items", "meeting_notes", "key_points", "brief"],
            },
        },
        "required": ["style"],
    },
}

ANALYZE_DOCUMENT_TOOL = {
    "name": "analyze_document",
    "description": (
        "Retrieves the content of a file the user attached to the chat so the "
        "assistant can answer a question from it. Returns the whole document capped "
        "at 150,000 characters, or one section in full when section is set to a "
        "number from the attachment's outline. Use when an attached document's inline "
        "preview was truncated (the message shows an outline plus a first slice) or a "
        "specific section is needed in full. Do not use for small attachments already "
        "fully visible in the conversation, for images (already visible, analyze "
        "directly), for workspace files (use ws_read_file), or for the live session "
        "transcript (use summarize_transcript). Prefer section fetches for large "
        "documents. An unmatched filename returns "
        "the list of available attachments."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "filename": {
                "type": "string",
                "description": (
                    "Exact filename of the attachment as shown in the conversation; "
                    "matching is exact and case-sensitive, and a mismatch returns the "
                    "available filenames."
                ),
            },
            "question": {
                "type": "string",
                "description": (
                    "The analysis question or task. It is echoed back with the "
                    "content and does not affect what is retrieved."
                ),
            },
            "section": {
                "type": "string",
                "description": (
                    'Section number from the attachment outline, as a string like "3". '
                    "Returns that section in full. Only works for documents with "
                    "headings."
                ),
            },
        },
        "required": ["filename", "question"],
    },
}

# The always-on native pool contribution, added unconditionally by
# server/chat/tool_pool.assemble_full_catalog.
CORE_EXECUTOR_TOOLS = [
    ANALYZE_DOCUMENT_TOOL,
    AWS_BOTO3_TOOL,
    AWS_CLI_TOOL,
    RUN_PYTHON_TOOL,
    RUN_TOOL_SCRIPT_TOOL,
    SUMMARIZE_TRANSCRIPT_TOOL,
    TERMINAL_CLOSE_TOOL,
    TERMINAL_RUN_TOOL,
    TERMINAL_SEND_TOOL,
    WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
]
