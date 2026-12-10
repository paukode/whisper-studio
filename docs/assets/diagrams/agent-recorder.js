/* Architecture - what an agent run leaves behind, and how it gets read */
WSDiagram.mount("agent-recorder-diagram", {
  title: "One agent run, from first round to the parent's answer",
  grid: { nodeW: 168, nodeH: 60, gapX: 54, gapY: 44 },
  groups: {
    agents: { label: "Agent runtime" },
    persist: { label: "On disk" },
    transport: { label: "Delivery" },
    browser: { label: "Chat" }
  },
  nodes: [
    { id: "start", group: "agents", col: 0, row: 0.5, label: "run_agent", sub: "record opens first", desc: "The journal folder and the background-task row exist before the first model call. Thus, a run that is cancelled, that crashes, or that continues after its parent turn still has a record." },
    { id: "round", group: "agents", col: 1, row: 0, label: "Every round", sub: "events + checkpoint", desc: "Each progress event goes at the end of events.jsonl. At each round start, the app writes the full API message list to messages.json again." },
    { id: "final", group: "agents", col: 1, row: 1, label: "Final round", sub: "report template", desc: "The last round is for the report. The round limit, 90 percent of the time limit, 90 percent of the cost cap, or three refused calls in a row start it, with the report template. At 100 percent of the time limit, the runtime cancels the run and writes a salvage report." },
    { id: "journal", group: "persist", kind: "store", col: 2, row: 0.5, label: "Journal folder", sub: "meta, events, messages, report", desc: "The subagents/&lt;agent-id&gt;/ folder in the folder of the session: meta.json, events.jsonl, messages.json, report.md. Job with the action output reads it during the run or after it." },
    { id: "live", group: "transport", col: 3, row: 0, label: "Tool result", sub: "a turn is waiting", desc: "Usually, the report comes back as the tool result of Agent. The relay note tells the assistant that the user did not see the report." },
    { id: "row", group: "transport", col: 3, row: 1, label: "Report row", sub: "no turn to read it", desc: "You pushed Stop, or the agent ran in the background, or a message resumed it. The app writes the report into the session as an agent report row, with a notification. Only background and resumed runs wake the parent. The reports of a stopped turn wait for your next message." },
    { id: "wake", group: "transport", col: 4, row: 1, label: "Wake the parent", sub: "mid-turn or one round", desc: "A live turn gets the reports in its mid-turn inbox. When no turn runs, one round with no tools on a cloud model answers from them. In Local mode, or for on-device agents, a notification says that the reports are in the chat." },
    { id: "chat", group: "browser", col: 5, row: 0.5, label: "Report card + answer", sub: "in the conversation", desc: "The report card shows the report of each agent. The reply of the wake turn shows as an assistant message with the label Answered from the agents' reports." }
  ],
  edges: [
    { from: "start", to: "round" },
    { from: "round", to: "final", label: "near a limit" },
    { from: "round", to: "journal", label: "append" },
    { from: "final", to: "journal", label: "report.md" },
    { from: "journal", to: "live" },
    { from: "journal", to: "row" },
    { from: "row", to: "wake", label: "background / resumed" },
    { from: "live", to: "chat" },
    { from: "wake", to: "chat" }
  ]
});
