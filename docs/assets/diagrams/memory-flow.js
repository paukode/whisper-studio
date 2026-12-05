/* Tutorial - how memory flows across chat turns */
WSDiagram.mount("memory-flow-diagram", {
  title: "Memory across sessions",
  grid: { nodeW: 168, nodeH: 62, gapX: 56, gapY: 46 },
  groups: {
    browser: { label: "You" },
    server: { label: "Chat pipeline" },
    persist: { label: "On disk" }
  },
  nodes: [
    { id: "chat", group: "browser", col: 0, row: 0, label: "You chat", sub: "a turn", desc: "You send messages and Claude answers. You do not do a manual step for memory." },
    { id: "extract", group: "server", col: 1, row: 0, label: "Claude saves a fact", sub: "Write and Edit", desc: "During the turn, Claude writes a fact file with the Write tool and adds one line to the MEMORY.md index with the Edit tool. These writes need no approval card. No job in the background writes memory." },
    { id: "files", group: "persist", kind: "store", col: 2, row: 0, label: "Memory files", sub: "memory/ + projects/<project>/memory/", desc: "Plain Markdown files in two folders of the data folder: global memory in memory/, and project memory in projects/&lt;project&gt;/memory/. Each folder has one file for each fact and the MEMORY.md index. The data folder is ~/.whisper/data for the Mac app, and data/ in the checkout for a source install." },
    { id: "whmd", group: "persist", kind: "store", col: 2, row: 1, label: "WHISPER.md", sub: "projects/&lt;project&gt;/", desc: "The project instructions in projects/&lt;project&gt;/WHISPER.md in the user folder (~/.whisper for the Mac app), not in the workspace. Open it from More, Project memory. The app adds it to each chat turn, as CLAUDE.md for the Claude Code CLI." },
    { id: "inject", group: "server", col: 3, row: 0.5, label: "Added to the prompt", sub: "next turns", desc: "On the next turns, the app adds the MEMORY.md indexes and WHISPER.md to the prompt. Claude reads a fact file when a line of an index applies to the task." }
  ],
  edges: [
    { from: "chat", to: "extract" },
    { from: "extract", to: "files", label: "write" },
    { from: "files", to: "inject", label: "indexes" },
    { from: "whmd", to: "inject", label: "always" },
    { from: "inject", to: "chat", label: "next turn" }
  ]
});
