/* Architecture - sandbox & security: the path of a shell command */
WSDiagram.mount("sandbox-diagram", {
  title: "How a shell command runs",
  grid: { nodeW: 162, nodeH: 62, gapX: 46, gapY: 46 },
  groups: {
    server: { label: "Entry" },
    security: { label: "Limits" },
    tools: { label: "Execution" },
    external: { label: "Left open" }
  },
  nodes: [
    { id: "cmd", group: "server", col: 0, row: 0, label: "Shell / code / terminal", sub: "Bash · Python · Terminal · AwsCli", desc: "Each tool that starts a command uses server/sandbox.py. A Python script is code, not a shell command, so the command rules do not read it. The AWS read-only guard applies to it." },
    { id: "appr", group: "security", col: 1, row: 0, label: "Mode and approval", sub: "server-side pause", desc: "The permission mode decides if the command runs with no card, shows an approval card, or is refused. A card pauses the turn in paused_sessions. No action runs until the client posts the answer to /api/approval/execute." },
    { id: "val", group: "security", col: 2, row: 0, label: "Command rules", sub: "validate_command()", desc: "validate_command() divides a compound command and applies each rule to each part: deletes of a protected folder, mkfs, dd of=/dev/..., substitution, obfuscation, sed -i, and credential paths. The rules run again on an approved command." },
    { id: "secret", group: "security", col: 2, row: 1, label: "Credential stores", sub: "card outside Bypass", desc: "A command can list a credential folder, and a program can use its own credentials. A command or a file read that shows the content of a credential store runs with no card in Bypass and needs an approval card in each other permission mode. Don't ask mode and unattended runs refuse it." },
    { id: "proc", group: "tools", col: 3, row: 0, label: "/bin/sh -c", sub: "no OS sandbox", desc: "The command runs with your own rights and with no OS sandbox, so git, ssh, aws and snow find their credentials. The GitHub token variables are removed from its environment." },
    { id: "sbox", group: "security", col: 3, row: 1, label: "sandbox-exec", sub: "read-only scope only", desc: "Plan mode and read-only agents run a command under a sandbox-exec profile. The profile denies each write except /dev, and denies reads of the credential stores. When sandbox-exec is not available, the command does not run." },
    { id: "net", group: "external", kind: "external", col: 4, row: 0, label: "Network (open)", sub: "no limit", desc: "The network is open: git, pip, npm and aws need it." }
  ],
  edges: [
    { from: "cmd", to: "appr" },
    { from: "appr", to: "val", label: "permitted" },
    { from: "val", to: "proc", label: "passes" },
    { from: "val", to: "secret", label: "credential path" },
    { from: "sbox", to: "proc", label: "profile" },
    { from: "proc", to: "net" }
  ]
});
