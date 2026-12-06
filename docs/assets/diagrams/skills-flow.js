/* Tutorial - how a skill runs, from your message to the answer */
WSDiagram.mount("skills-flow-diagram", {
  title: "How a skill runs",
  grid: { nodeW: 168, nodeH: 60, gapX: 54, gapY: 40 },
  groups: {
    browser: { label: "Chat" }, server: { label: "Selection" }, tools: { label: "Skill" }
  },
  nodes: [
    { id: "msg", group: "browser", col: 0, row: 0, label: "Your message", sub: "plain English", desc: "You type a request in the chat. You do not name a skill." },
    { id: "match", group: "server", col: 1, row: 0, label: "Relevant skill loads", sub: "auto", desc: "The app gives each enabled skill to the model as a tool, in a short index. Claude selects the skill whose description and triggers match your request." },
    { id: "invoke", group: "tools", col: 2, row: 0, label: "Skill", sub: "inline or fork", desc: "Claude calls the Skill tool with the name of the skill (the ID Skill.run), or calls the skill by its name. Usually the skill runs inline: its Markdown body and your request come back as the tool result, and Claude obeys the instructions in this conversation. A skill with context: fork runs in an agent of its agent: type, and the agent's report is the result. An executor skill runs its backend code." },
    { id: "tools", group: "tools", col: 3, row: 0, label: "Uses tools", sub: "web · python · docs", desc: "Claude uses other tools to do the steps of the skill, for example web search, Python scripts, and document analysis. The tools that the skill lists in allowed-tools need no approval card for the rest of the turn." },
    { id: "result", group: "browser", col: 4, row: 0, label: "Result in chat", sub: "inline trace", desc: "The answer comes into the chat. A small skill indicator shows in the message. Click it to open the trace." }
  ],
  edges: [
    { from: "msg", to: "match" },
    { from: "match", to: "invoke" },
    { from: "invoke", to: "tools" },
    { from: "tools", to: "result" }
  ]
});
