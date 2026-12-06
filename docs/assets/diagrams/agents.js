/* Architecture - the agent runtime, the inbox, and the per-session event bus */
WSDiagram.mount("agents-diagram", {
  title: "Agent runtime and the event bus",
  grid: { nodeW: 172, nodeH: 60, gapX: 56, gapY: 46 },
  groups: {
    server: { label: "Chat turn" }, agents: { label: "Agent runtime" },
    tools: { label: "Tools" }, transport: { label: "Transport" }, browser: { label: "SPA" }
  },
  nodes: [
    { id: "chat", group: "server", col: 0, row: 0, label: "Chat turn", sub: "Agent", desc: "An Agent call in the main /api/chat loop starts an agent in the runtime. The agent uses the model of the chat. Several Agent calls with background true run at the same time." },
    { id: "runtime", group: "agents", col: 1, row: 0, label: "Agent runtime", sub: "run_turn under a TurnPolicy", desc: "_run_agent_loop runs the same turn engine as the chat (run_turn) under a TurnPolicy for each run: the round and time limits from Settings, and completion_gate off. Each agent has an agent ID, and each run has a run ID." },
    { id: "tools", group: "tools", col: 2, row: 0, label: "execute_tool_batch", sub: "same path as chat", desc: "Tool calls go through the same tool_router and executors as the chat. A foreground agent approves its own gated calls. A background agent of the chat asks you with a card." },
    { id: "mail", group: "agents", col: 1, row: 1, label: "Inbox", sub: "messages to an agent", desc: "Each running agent has a mailbox in memory on the MessageBus. SendMessage.agent and a broadcast add messages to it. The agent reads its inbox at the start of each round." },
    { id: "bus", group: "agents", col: 2, row: 1, kind: "store", label: "Event bus", sub: "per-session queue", desc: "A bounded asyncio queue for each session (approximately 512 events). publish is thread-safe through call_soon_threadsafe." },
    { id: "sse", group: "transport", col: 3, row: 1, label: "SSE team_progress", sub: "read during the batch", desc: "The tool round of the engine (tool_rounds.py) subscribes to the session channel and sends each event again as a team_progress frame." },
    { id: "spa", group: "browser", col: 4, row: 1, label: "SPA agent rows", sub: "live agent log", desc: "The React SPA groups team_progress events by team_id (the card ID) and agent_id into live agent rows." }
  ],
  edges: [
    { from: "chat", to: "runtime" },
    { from: "runtime", to: "tools" },
    { from: "runtime", to: "mail" },
    { from: "mail", to: "runtime", label: "read each round" },
    { from: "runtime", to: "bus", label: "publish" },
    { from: "bus", to: "sse" },
    { from: "sse", to: "spa" }
  ]
});
