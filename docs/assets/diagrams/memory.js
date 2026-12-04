/* Architecture: the memory system (global and project memory as plain files, WHISPER.md and rules) */
WSDiagram.mount("memory-diagram", {
  title: "How memory is written and read",
  grid: { nodeW: 168, nodeH: 62, gapX: 54, gapY: 42 },
  groups: {
    server: { label: "Chat turn" }, persist: { label: "Files on disk" }
  },
  nodes: [
    { id: "turn", group: "server", col: 0, row: 0, label: "Chat turn", sub: "one request", desc: "The model works on the request. The memory instructions tell it when to save a fact and how." },
    { id: "tools", group: "server", col: 1, row: 0, label: "File tools", sub: "Read, Write, Edit, DeleteFile", desc: "The model writes a fact file with Write and adds its line to MEMORY.md with Edit. A write or a delete in a memory folder needs no approval card and also works in plan mode. There is no memory tool and no background writer." },
    { id: "scan", group: "server", col: 2, row: 0, label: "Secret scan", sub: "secret_scanner.py", desc: "A write to a memory folder that contains a password, a key or a token is refused. The message gives the rule and the line, not the value." },
    { id: "wsmem", group: "persist", kind: "store", col: 3, row: 0, label: "Global + project memory", sub: "MEMORY.md + fact files", desc: "Two folders with the same layout: data/memory/ (in each turn, also with no workspace) and data/projects/&lt;project&gt;/memory/ (one for each workspace). Each holds one markdown file for each fact, with a header (name, description, type), and the MEMORY.md index." },
    { id: "whmd", group: "persist", kind: "store", col: 3, row: 2, label: "WHISPER.md + rules", sub: "~/.whisper", desc: "The project WHISPER.md and rule files in ~/.whisper/data/projects/&lt;project&gt;/, the global ~/.whisper/WHISPER.md and rules/global/ layer, and AGENTS.md read from the workspace root. Editable in the app. The Remember tool writes the rules that the user states." },
    { id: "index", group: "server", col: 4, row: 0, label: "Indexes in the turn state", sub: "user message", desc: "While the Memory switch is on, the two MEMORY.md indexes go into the turn state of the user message. Only the indexes go in. The model reads a fact file with Read when a line applies to the task." },
    { id: "inject", group: "server", col: 4, row: 1, label: "System prompt", sub: "before the model call", desc: "The memory instructions (dynamic layer, only while the Memory switch is on), the project WHISPER.md and rules (cached workspace layer), and the global profile and rules (cached static prefix)." }
  ],
  edges: [
    { from: "turn", to: "tools" },
    { from: "tools", to: "scan", label: "write" },
    { from: "scan", to: "wsmem", label: "clean" },
    { from: "wsmem", to: "index", label: "MEMORY.md" },
    { from: "whmd", to: "inject" },
    { from: "index", to: "turn", label: "next turn" },
    { from: "inject", to: "turn", label: "next turn" }
  ]
});
