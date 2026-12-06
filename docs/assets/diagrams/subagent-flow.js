/* Tutorial - how several agents run and report back over the event bus */
WSDiagram.mount("subagent-flow-diagram", {
  title: "Start agents, follow their reports",
  grid: { nodeW: 168, nodeH: 60, gapX: 56, gapY: 44 },
  groups: {
    browser: { label: "Chat" }, agents: { label: "Agents" },
    server: { label: "Runtime" }
  },
  nodes: [
    { id: "task", group: "browser", col: 0, row: 0.5, label: "Big task", sub: "one prompt", desc: "You describe work that has independent parts. Or you type @agent- and a type, for example @agent-explore, to give the task to one agent of that type." },
    { id: "spawn", group: "agents", col: 1, row: 0.5, label: "Agent", sub: "from chat", desc: "The assistant can run the parts at the same time: it calls Agent one time for each part, with background true. The app runs 2 background agents at the same time. The others wait as pending." },
    { id: "a1", group: "agents", col: 2, row: 0, label: "Agent A", sub: "explore", desc: "A read-only agent that searches and reads to get the facts, and then returns short findings." },
    { id: "a2", group: "agents", col: 2, row: 1, label: "Agent B", sub: "verify", desc: "Runs its own tool loop, examines the work, and ends with VERDICT: PASS, FAIL, or PARTIAL." },
    { id: "bus", group: "server", kind: "store", col: 3, row: 0.5, label: "Event bus", sub: "team_progress", desc: "Each agent sends the started, turn_start, tool_call, tool_result, and completed (or killed, or failed) events to a channel for each session." },
    { id: "report", group: "browser", col: 4, row: 0.5, label: "Agent rows", sub: "live + final", desc: "Each agent has a row. The rows change during the run. Click a row to see the full feed and the report of that agent in the agent pane of the dock." }
  ],
  edges: [
    { from: "task", to: "spawn" },
    { from: "spawn", to: "a1", label: "background" },
    { from: "spawn", to: "a2" },
    { from: "a1", to: "bus", label: "publish" },
    { from: "a2", to: "bus" },
    { from: "bus", to: "report", label: "team_progress" }
  ]
});
