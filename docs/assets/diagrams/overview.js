/* Architecture - full system overview (interactive). The complete whole-system
   map from the overall-system architecture page: individual FastAPI routers, executors, and
   persistence stores. Click a box to trace its downstream path. */
WSDiagram.mount("overview-diagram", {
  title: "Whisper Studio system overview",
  grid: { nodeW: 150, nodeH: 58, gapX: 42, gapY: 34 },
  groups: {
    browser: { label: "Browser" }, transport: { label: "Transport" },
    server: { label: "Routers" }, tools: { label: "Tools" }, agents: { label: "Agents" },
    security: { label: "Security" }, local: { label: "On-device" }, index: { label: "Index" },
    persist: { label: "Storage" }, external: { label: "Cloud" }
  },
  zones: [
    { label: "Browser (React SPA)", group: "browser", col: 0, row: 0, cols: 1, rows: 3 },
    { label: "Same origin", group: "transport", col: 1, row: 0, cols: 1, rows: 3 },
    { label: "FastAPI routers", group: "server", col: 2, row: 0, cols: 2, rows: 3 },
    { label: "Tool loop", group: "tools", col: 4, row: 0, cols: 1, rows: 4 },
    { label: "Executors", group: "tools", col: 5, row: 0, cols: 1, rows: 5 },
    { label: "Security", group: "security", col: 6, row: 0, cols: 1, rows: 3 },
    { label: "Local runtime", group: "local", col: 6, row: 3, cols: 1, rows: 5 },
    { label: "Persistence", group: "persist", col: 7, row: 0, cols: 1, rows: 4 },
    { label: "External", group: "external", col: 7, row: 4, cols: 1, rows: 3 }
  ],
  nodes: [
    { id: "spa", group: "browser", col: 0, row: 0, label: "React 19 SPA", sub: "components + hooks", desc: "Chat, live transcript, and the workspace IDE. Streams over hooks like useChatStream and useChatInputMic." },
    { id: "stores", group: "browser", col: 0, row: 1, label: "Zustand stores", sub: "per-session runtimes", desc: "Client state: chat, session, workspace, recording, settings. Three session runtimes stay in memory; a busy session is never evicted, so more can stream at once." },
    { id: "sanitize", group: "browser", col: 0, row: 2, label: "sanitizeHtml", sub: "marked + DOMPurify", desc: "Every Markdown render is sanitized before it reaches the DOM, so a prompt-injected page cannot run script in the SPA origin." },

    { id: "rest", group: "transport", col: 1, row: 0, label: "REST", sub: "/api JSON", desc: "Request/response endpoints for chat, sessions, workspace, git, config, and more." },
    { id: "sse", group: "transport", col: 1, row: 1, label: "SSE", sub: "tokens + events", desc: "Server-Sent Events carry streamed chat tokens and per-session agent/cron events." },
    { id: "ws", group: "transport", col: 1, row: 2, label: "WebSocket", sub: "audio · PTY · LSP", desc: "Binary PCM16 recording audio in (/ws), the terminal PTY, the LSP proxy, the Live preview screencast, and the capture helper of a source install (/ws/capture-helper)." },

    { id: "chatR", group: "server", col: 2, row: 0, label: "chat", sub: "chat/routes.py", desc: "The streaming state machine: builds the prompt, invokes the model, and drives the agentic tool loop. It also owns the session busy slot, so a message sent while the turn runs is queued into that turn instead of starting a second one." },
    { id: "sessR", group: "server", col: 3, row: 0, label: "sessions", sub: "infrastructure/sessions.py", desc: "List, load, rename, delete, and persist sessions (routes in sessions_routes.py); the per-session UPSERT with merge." },
    { id: "wsR", group: "server", col: 2, row: 1, label: "workspace", sub: "workspace/routes/", desc: "Connect a folder and serve the file tree, reads, and validated writes." },
    { id: "gitR", group: "server", col: 3, row: 1, label: "git", sub: "git/router.py", desc: "Status, diff, log, blame, branches, and PR helpers over the connected repo." },
    { id: "apprR", group: "server", col: 2, row: 2, label: "approval", sub: "approval/router.py", desc: "The consent endpoint, POST /api/approval/execute: looks up the approved action's ApprovalSpec by name and runs its executor with the payload." },
    { id: "cronR", group: "server", col: 3, row: 2, label: "cron + tasks", sub: "schedulers", desc: "Cron scheduling and the background task tracker. config, plugins, and the LSP proxy mount here too." },

    { id: "trouter", group: "tools", col: 4, row: 0, label: "tool_router", sub: "dispatch", desc: "Pure dispatch: maps each tool call to its executor." },
    { id: "texec", group: "tools", col: 4, row: 1, label: "tool_executor", sub: "SSE + result shaping", desc: "Runs the batch (read-safe tools in parallel, writes serialized), applies permissions, hooks and the loop guard, emits side-effect events, and shapes results." },
    { id: "agents", group: "agents", col: 4, row: 2, label: "agent runtime", sub: "Agent · fork · inbox", desc: "The Agent tool starts sub-agents in the foreground or the background. Each agent has its own tool loop." },
    { id: "ebus", group: "agents", col: 4, row: 3, label: "event bus", sub: "per-session pub/sub", desc: "Sends the activity of sub-agents to the browser over SSE." },

    { id: "ex_web", group: "tools", col: 5, row: 0, label: "web", sub: "search · fetch", desc: "Web search and fetch executors; reach Tavily when a key is configured." },
    { id: "ex_code", group: "tools", col: 5, row: 1, label: "code", sub: "Python", desc: "Runs a Python script for calculation, parsing, and Office or PDF files. The script runs with no OS sandbox outside a read-only scope." },
    { id: "ex_term", group: "tools", col: 5, row: 2, label: "terminal", sub: "PTY run", desc: "The hidden Terminal.run path: a real PTY. The command rules examine the command before it runs." },
    { id: "ex_git", group: "tools", col: 5, row: 3, label: "shell", sub: "Bash · git · gh", desc: "Bash runs shell commands. git and gh run here too, with your own credentials: there is no Git tool and no GitHub tool. The permission mode decides each command." },
    { id: "ex_mem", group: "tools", col: 5, row: 4, label: "files", sub: "Read · Write · Edit", desc: "The file tools read and change the workspace files. They also read and write the memory fact files: there is no memory tool. content, search, and other executors sit alongside these." },

    { id: "validator", group: "security", col: 6, row: 0, label: "command validator", sub: "deny-list", desc: "The command rules, applied before a command starts: they find rm -rf /, mkfs, sensitive reads, hidden command substitution and in-place edits. A command that deletes outside the workspace and the app's own folders always raises an approval card; a delete inside them follows the permission mode." },
    { id: "apprReg", group: "security", col: 6, row: 1, label: "approval registry", sub: "action to executor", desc: "Maps each approval action name to its ApprovalSpec and executor. The executor re-validates the payload at execute time, since the endpoint could in principle be POSTed directly." },
    { id: "sandbox", group: "security", col: 6, row: 2, label: "command start", sub: "sandbox.py", desc: "server/sandbox.py starts each command as /bin/sh -c with your own rights and with no OS sandbox. Only a read-only scope (plan mode, a read-only agent) adds a sandbox-exec profile that denies each write. That scope fails closed: when sandbox-exec is not available, the command does not run." },

    { id: "whisper", group: "local", col: 6, row: 3, label: "On-device ASR", sub: "2 engines + Canary translate", desc: "Whisper or Parakeet transcribes on-device, with optional live translation (Canary, or Apple Translation in the Mac app). Audio bytes never leave the machine." },
    { id: "diarize", group: "local", col: 6, row: 4, label: "Speaker encoder", sub: "ReDimNet2 / ECAPA", desc: "Speaker embeddings and clustering on-device (server/diarization/embedder.py). speaker_embedder picks the encoder: ReDimNet2 by default, ECAPA when selected. Named voices are remembered across sessions only when speaker_voiceprints is on (off by default)." },
    { id: "index", group: "index", col: 6, row: 5, label: "index + search", sub: "embeddings · GraphRAG", desc: "Workspace embeddings, reranking, entities, and retrieval grounding. On-device in Local mode, on Bedrock (Cohere, Haiku) in Cloud mode, per capability in Hybrid mode." },
    { id: "sched", group: "local", col: 6, row: 6, label: "APScheduler", sub: "cron jobs", desc: "Fires scheduled jobs, which run a chat turn in the background." },
    { id: "localchat", group: "local", col: 6, row: 7, label: "On-device chat model", sub: "llama-server / MLX", desc: "In local mode, chat runs entirely on your machine through the same turn engine: GGUF weights through llama-server, or an MLX model through mlx-lm. No Bedrock call at all." },

    { id: "db", group: "persist", kind: "store", col: 7, row: 0, label: "SQLite (WAL)", sub: "index · costs · cron", desc: "sessions.db holds the index of the session files, the search mirror, the cost log, and cron runs. The sessions are .jsonl files in project folders under the data root. Each indexed workspace has its own index database." },
    { id: "wsfs", group: "persist", kind: "store", col: 7, row: 1, label: "Workspace files", sub: "+ WHISPER.md", desc: "Your connected project files and the project WHISPER.md." },
    { id: "cfg", group: "persist", kind: "store", col: 7, row: 2, label: "config.user.json", sub: "+ env overlay", desc: "Your settings, over the shipped config.example.json defaults: in ~/.whisper for the Mac app, at the checkout root for a source install, with the TAVILY_API_KEY env overlay on top." },
    { id: "memdir", group: "persist", kind: "store", col: 7, row: 3, label: "memory files", sub: "memory/ + projects/*/memory/", desc: "Memory as plain files: global memory in data/memory, project memory in data/projects/&lt;project&gt;/memory. Each folder has one file for each fact and the MEMORY.md index. Only the indexes go into later prompts." },

    { id: "bedrock", group: "external", kind: "external", col: 7, row: 4, label: "Amazon Bedrock", sub: "Claude · GPT", desc: "The only cloud LLM. Called for chat turns on cloud models and for background work (titles, captions, the goal judge, cron runs, cloud-mode indexing), never in Local mode. Bedrock hosts the Claude and GPT models in the picker." },
    { id: "mcp", group: "external", kind: "external", col: 7, row: 5, label: "MCP servers", sub: "stdio or HTTP, optional", desc: "External tool providers: local child processes over stdio, or remote HTTP servers you explicitly configure (URL plus optional bearer-token env var). Per-server approval_mode and tool allow/deny lists gate what they expose." },
    { id: "tavily", group: "external", kind: "external", col: 7, row: 6, label: "Tavily", sub: "web search", desc: "Optional web-search provider for the research tools." }
  ],
  edges: [
    { from: "spa", to: "rest" },
    { from: "spa", to: "ws", label: "audio" },
    { from: "spa", to: "sanitize", label: "render" },
    { from: "rest", to: "chatR" },
    { from: "rest", to: "sessR" },
    { from: "rest", to: "wsR" },
    { from: "rest", to: "gitR" },
    { from: "chatR", to: "sse", label: "stream" },
    { from: "sse", to: "stores" },
    { from: "chatR", to: "bedrock", label: "invoke, cloud mode" },
    { from: "chatR", to: "localchat", label: "invoke, local mode" },
    { from: "chatR", to: "trouter" },
    { from: "chatR", to: "agents" },
    { from: "sessR", to: "db", label: "persist" },
    { from: "chatR", to: "index", label: "grounding" },
    { from: "trouter", to: "texec" },
    { from: "texec", to: "ex_web" },
    { from: "texec", to: "ex_code" },
    { from: "texec", to: "ex_term" },
    { from: "texec", to: "ex_git" },
    { from: "texec", to: "ex_mem" },
    { from: "texec", to: "mcp" },
    { from: "agents", to: "ebus" },
    { from: "ebus", to: "sse", label: "events" },
    { from: "apprR", to: "apprReg" },
    { from: "apprReg", to: "sandbox", label: "approved" },
    { from: "ex_code", to: "validator" },
    { from: "ex_term", to: "validator" },
    { from: "ex_git", to: "validator" },
    { from: "validator", to: "sandbox" },
    { from: "ws", to: "whisper", label: "audio" },
    { from: "whisper", to: "diarize" },
    { from: "whisper", to: "db" },
    { from: "wsR", to: "wsfs" },
    { from: "gitR", to: "wsfs" },
    { from: "cronR", to: "sched" },
    { from: "sched", to: "chatR", label: "fire" },
    { from: "ex_web", to: "tavily" },
    { from: "ex_mem", to: "memdir" }
  ]
});
