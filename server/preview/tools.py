"""The definitions of the live-preview jobs.

Preview.start, stop, list and logs are the jobs of the Preview tool. Each
Browser definition is one step of a Browser call: a model sends a list of
steps (server/tool_surface.py) and server/preview/batch.py checks each step
against its definition here.

Split into read-only (no approval) and approval-gated groups, see
server/executors/preview.py for the executor registrations that back this
split, and server/approval/bootstrap.py for the ApprovalSpecs.
"""

_SESSION_NAME = {
    "type": "string",
    "description": "The preview session's name (from Preview (action start) / Preview (action list)).",
}

READ_ONLY_TOOLS: list[dict] = [
    {
        "name": "Preview.list",
        "description": (
            "List running preview sessions (dev server + browser) with their status: this "
            "chat's own, and other chats' as metadata you may inspect but not control."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "Preview.logs",
        "description": "Read the dev server's stdout/stderr for a preview session.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "stream": {
                    "type": "string",
                    "enum": ["stdout", "stderr", "both"],
                    "description": "Which stream to read. Defaults to both.",
                },
                "tail_bytes": {
                    "type": "integer",
                    "description": "How many trailing bytes to return. Defaults to 8192.",
                },
            },
            "required": ["session_name"],
        },
    },
    {
        "name": "Browser.screenshot",
        "description": "Capture a screenshot of the preview session's current page. Returns an actual image you can see, downscaled and compressed. Prefer Browser (action console)/Browser (action network)/Browser (action snapshot) for precise checks; use this for visual judgment.",
        "input_schema": {
            "type": "object",
            "properties": {"session_name": _SESSION_NAME},
            "required": ["session_name"],
        },
    },
    {
        "name": "Browser.console",
        "description": "Read the browser console output (console.log/warn/error) for a preview session.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "level": {
                    "type": "string",
                    "description": "Filter to one console level (e.g. 'error', 'warning', 'log').",
                },
                "lines": {
                    "type": "integer",
                    "description": "Max trailing entries to return. Defaults to 100.",
                },
            },
            "required": ["session_name"],
        },
    },
    {
        "name": "Browser.network",
        "description": "Read network requests made by the preview session's page (method, url, status).",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "filter": {
                    "type": "string",
                    "enum": ["all", "failed"],
                    "description": "Show all requests, or only failed/4xx/5xx ones.",
                },
                "lines": {
                    "type": "integer",
                    "description": "Max trailing entries to return. Defaults to 100.",
                },
            },
            "required": ["session_name"],
        },
    },
    {
        "name": "Browser.snapshot",
        "description": "Get the accessibility tree of the current page as text: roles, names, and structure. Usually more reliable than a screenshot for confirming layout/content.",
        "input_schema": {
            "type": "object",
            "properties": {"session_name": _SESSION_NAME},
            "required": ["session_name"],
        },
    },
    {
        "name": "Browser.inspect",
        "description": "Inspect a single element by CSS selector: computed styles, bounding box, text content. Best tool for verifying exact colors, sizes, and spacing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "selector": {
                    "type": "string",
                    "description": "CSS selector for the element to inspect.",
                },
                "styles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "CSS properties to return. Defaults to a common set.",
                },
            },
            "required": ["session_name", "selector"],
        },
    },
]

APPROVAL_GATED_TOOLS: list[dict] = [
    {
        "name": "Preview.start",
        "description": (
            "Start a dev server for a preview session, by name (resolved against "
            ".whisper/launch.json) or with an ad-hoc command. This is how the user SEES a "
            "running app, site, or dev server: it renders in the right-side Live pane. Use it "
            "instead of Terminal (action run) for anything that serves a page, and never just print a "
            "localhost URL for the user to open themselves. Terminal (action run) cannot do this: its "
            "hidden mode kills the server on timeout and either mode is invisible to the Live "
            "pane. Does not load a page yet: call Browser (action navigate) next, then "
            "Browser (action screenshot) / Browser (action snapshot) / Browser (action console) to inspect it. Reuse a "
            "running session this chat started rather than starting a duplicate, and "
            "Preview (action stop) it when done; a preview another chat started can be inspected but "
            "never stopped, replaced or driven from here. Prefer a named config in "
            ".whisper/launch.json (same shape as .claude/launch.json): the first start of a new "
            "or changed config's command follows the permission mode, and once the user approves "
            "that card, starting it by name (cwd omitted or inside the workspace) needs no "
            "approval in any permission mode. An ad-hoc runtimeExecutable/runtimeArgs command "
            "follows the permission mode every time, like any other command. If the project has "
            "no config, add one (an ordinary file edit) and start it by name from then on."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "runtimeExecutable": {
                    "type": "string",
                    "description": "Command to run, e.g. 'npm'. Omit to resolve session_name against .whisper/launch.json instead.",
                },
                "runtimeArgs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Arguments for runtimeExecutable, e.g. ['run', 'dev'].",
                },
                "cwd": {
                    "type": "string",
                    "description": "Working directory. Defaults to the connected workspace.",
                },
                "port": {
                    "type": "integer",
                    "description": "Port the server listens on, for informational display.",
                },
                "url": {
                    "type": "string",
                    "description": "Base URL to associate with this session, for informational display.",
                },
            },
            "required": ["session_name"],
        },
    },
    {
        "name": "Preview.stop",
        "description": (
            "Stop a preview session's dev server and close its browser. Only a preview this "
            "chat started can be stopped."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"session_name": _SESSION_NAME},
            "required": ["session_name"],
        },
    },
    {
        "name": "Browser.navigate",
        "description": "Navigate the preview session's browser to a URL. Only http:// and https:// are allowed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "url": {"type": "string", "description": "URL to navigate to."},
            },
            "required": ["session_name", "url"],
        },
    },
    {
        "name": "Browser.click",
        "description": "Click an element on the preview session's current page, by CSS selector.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "selector": {
                    "type": "string",
                    "description": "CSS selector for the element to click.",
                },
                "doubleClick": {
                    "type": "boolean",
                    "description": "Perform a double-click instead of a single click.",
                },
            },
            "required": ["session_name", "selector"],
        },
    },
    {
        "name": "Browser.fill",
        "description": "Fill an input/textarea, or choose an option of a dropdown (select), on the preview session's current page, by CSS selector.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "selector": {
                    "type": "string",
                    "description": "CSS selector for the input or select element.",
                },
                "value": {
                    "type": "string",
                    "description": "Value to fill. For a select: the value or the label of the option.",
                },
            },
            "required": ["session_name", "selector", "value"],
        },
    },
    {
        "name": "Browser.eval",
        "description": "Execute JavaScript in the preview session's page context and return the result. Use for debugging/inspection only; prefer Browser (action click)/Browser (action fill) for interactions.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "expression": {
                    "type": "string",
                    "description": (
                        "JavaScript expression to evaluate. `await` works inside one "
                        "expression; for several statements pass an async arrow function "
                        "that returns the value. Objects come back as JSON."
                    ),
                },
            },
            "required": ["session_name", "expression"],
        },
    },
    {
        "name": "Browser.resize",
        "description": "Resize the preview session's browser viewport, for responsive/dark-mode testing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "session_name": _SESSION_NAME,
                "preset": {
                    "type": "string",
                    "enum": ["mobile", "tablet", "desktop"],
                    "description": "Device preset. Overrides width/height if provided.",
                },
                "width": {"type": "integer"},
                "height": {"type": "integer"},
                "colorScheme": {
                    "type": "string",
                    "enum": ["light", "dark"],
                    "description": "Emulate prefers-color-scheme.",
                },
            },
            "required": ["session_name"],
        },
    },
]

PREVIEW_TOOLS: list[dict] = READ_ONLY_TOOLS + APPROVAL_GATED_TOOLS
PREVIEW_TOOL_NAMES: set[str] = {t["name"] for t in PREVIEW_TOOLS}
