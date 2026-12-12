/* Tutorial: model mode selects the chat models and where the one-shot writer runs */
WSDiagram.mount("modes-flow-diagram", {
  title: "Model mode selects the chat models and the one-shot writer",
  grid: { nodeW: 168, nodeH: 62, gapX: 66, gapY: 34 },
  groups: {
    browser: { label: "You" },
    external: { label: "Cloud (Bedrock)" },
    server: { label: "Hybrid" },
    local: { label: "On-device" },
    model: { label: "One-shot writer" }
  },
  nodes: [
    { id: "pick", group: "browser", col: 0, row: 1, label: "Pick a mode", sub: "Settings > Model mode", desc: "One list selects which chat models you can use: Cloud shows cloud models, Local only on-device models, Hybrid both. It also selects where the one-shot writer runs." },
    { id: "cloud", group: "external", kind: "external", col: 1, row: 0, label: "Cloud", sub: "Claude Haiku on Bedrock", desc: "Claude Haiku on Amazon Bedrock is the one-shot writer. There are no on-device weights, so the install stays small. Chat uses cloud models." },
    { id: "hybrid", group: "server", col: 1, row: 1, label: "Hybrid", sub: "select the writer", desc: "Select the backend of the one-shot writer (summary_llm): Claude Haiku, an installed on-device model, the active local model, or Off. A value that is not set uses the cloud backend. Chat can use cloud and on-device models." },
    { id: "local", group: "local", col: 1, row: 2, label: "Local", sub: "active local model", desc: "The default of a new install. The one-shot writer is the active on-device model. Chat runs only on an on-device model, which you install from Discover. No call goes to Bedrock." },
    { id: "writer", group: "model", col: 2, row: 1, label: "Long summaries", sub: "map step", desc: "When a transcript is too long for the chat model, the one-shot writer condenses it part by part. Then the chat model writes the summary." }
  ],
  edges: [
    { from: "pick", to: "cloud" },
    { from: "pick", to: "hybrid" },
    { from: "pick", to: "local" },
    { from: "cloud", to: "writer" },
    { from: "hybrid", to: "writer" },
    { from: "local", to: "writer" }
  ]
});
