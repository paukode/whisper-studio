/* Architecture - the blocking-hooks engine: the tool gates, the prompt
   context events and the Stop gate, evaluated in-process then as
   shell hooks. */
WSDiagram.mount("hooks-diagram", {
  title: "How a hook gates a tool call",
  grid: { nodeW: 176, nodeH: 60, gapX: 56, gapY: 46 },
  groups: {
    server: { label: "Tool pipeline" }, security: { label: "Hooks engine" },
    external: { label: "Shell hooks" }, browser: { label: "SPA" }
  },
  nodes: [
    { id: "executor", group: "server", col: 0, row: 1, label: "Tool executor", sub: "execute_tool_batch", desc: "Before running a tool, the executor calls the hooks engine for PreToolUse; after, for PostToolUse, or PostToolUseFailure when the tool raised. Sub-agents, cron runs, and headless turns share this same executor." },
    { id: "pre", group: "security", col: 1, row: 0, label: "PreToolUse gate", sub: "deny · rewrite", desc: "run_hooks('PreToolUse', payload). A hook may DENY the call (a security_blocked / hook_blocked frame with the reason, and the model gets [Hook denied] in place of a result) or REWRITE its input, which needs decision:'rewrite' alongside updatedInput. This is the only event where a rewrite applies." },
    { id: "engine", group: "security", col: 2, row: 1, label: "hooks engine", sub: "run_hooks(event, payload)", desc: "server/hooks/engine.py evaluates every hook for one of eight events (SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PostToolUseFailure, Stop, SubagentStart, SubagentStop) in two phases: first in-process (Python plugins), then shell hooks, user hooks then trusted project hooks, filtered by the hook's matcher. The first deny wins." },
    { id: "plugins", group: "security", col: 3, row: 0, label: "in-process phase", sub: "Python plugins", desc: "Python plugin hooks run first; a control dict can short-circuit the whole event before any shell runs." },
    { id: "shell", group: "external", col: 3, row: 1, kind: "external", label: "shell phase", sub: "/bin/sh -c · JSON stdin", desc: "A matched shell hook runs through run_shell with the event payload on stdin (input_data), with no OS sandbox outside a read-only scope. Exit 0 = pass, exit 2 = block (stderr is the reason), other/timeout honors the hook's on_error (ignore|block). Structured stdout {decision, reason, updatedInput, additionalContext} is parsed; plain stdout becomes context only on PostToolUse, SessionStart, UserPromptSubmit and SubagentStart. The command runs in the workspace (or the data dir) with the payload on stdin and no hook-specific variables." },
    { id: "run", group: "server", col: 1, row: 2, label: "tool runs", sub: "if allowed", desc: "Only if no PreToolUse hook denied does the tool execute, with the possibly-rewritten input." },
    { id: "post", group: "security", col: 2, row: 2, label: "PostToolUse", sub: "additionalContext", desc: "run_hooks('PostToolUse', payload) after the tool returned, or PostToolUseFailure when it raised. A hook's additionalContext is folded into the tool result the model sees next, prefixed [Hook]. Rewrites are disabled on these events." },
    { id: "stop", group: "security", col: 0, row: 0, label: "Stop gate", sub: "check_stop_hooks", desc: "At end of turn, via the completion gate on interactive chat (every cloud turn, and an on-device turn while a goal is active), check_stop_hooks() can refuse to end the turn (a stop_hook_block frame), bounded by goal_max_consecutive_blocks (default 8) so it can't loop forever. The completion gate CALLS this event, it does not register one, and its verification check and quality gates emit the same frame. Sub-agents, cron and headless turns run with the gate off (cron verifies its runs separately). An agent run calls its SubagentStop hooks instead (server/agents/agent_hooks.py), with the same bound." },
    { id: "panel", group: "browser", col: 3, row: 2, label: "HooksPanel", sub: "CRUD · Test · trust", desc: "The Settings panel manages hooks (/api/hooks CRUD + /test dry-run) and shows a project-trust banner: project hooks stay inert until SHA-256-approved." }
  ],
  edges: [
    { from: "executor", to: "pre" },
    { from: "pre", to: "engine" },
    { from: "engine", to: "plugins" },
    { from: "engine", to: "shell" },
    { from: "pre", to: "run", label: "allow" },
    { from: "run", to: "post" },
    { from: "post", to: "engine" },
    { from: "stop", to: "engine", label: "Stop" },
    { from: "panel", to: "engine", label: "manages" }
  ]
});
