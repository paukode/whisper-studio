/* Architecture - git wrappers, the .git watcher, and the LSP proxy */
WSDiagram.mount("gitlsp-diagram", {
  title: "Git integration and LSP proxy",
  grid: { nodeW: 168, nodeH: 62, gapX: 54, gapY: 42 },
  groups: {
    tools: { label: "Model" }, server: { label: "Git layer" }, security: { label: "Approval" },
    persist: { label: "Repository" }, local: { label: "Language servers" }, browser: { label: "SPA" }
  },
  nodes: [
    { id: "tool", group: "tools", col: 0, row: 0, label: "Bash", sub: "git and gh commands", desc: "The model runs git and gh as commands with Bash. There is no Git tool and no GitHub tool. The git rules of the prompt tell the model to commit or push only when the user asks." },
    { id: "prompt", group: "server", col: 0, row: 1.4, label: "Git prompt", sub: "status + rules", desc: "server/git/prompts.py gives the model the git status block (branch, changed files, last 5 commits) and the git and GitHub rules." },
    { id: "core", group: "server", col: 1, row: 1.4, label: "git core", sub: "find_git_root (cached)", desc: "server/git/core.py: find_git_root walks up to .git and is cached (50 entries, oldest evicted); state queries read the loose ref files directly." },
    { id: "run", group: "server", col: 2, row: 1.4, label: "_run_git", sub: "creds off, 15s", desc: "The app's own git reads (status, diff, branch) run via subprocess with stdin closed and credential prompts disabled (GIT_TERMINAL_PROMPT=0), and a 15s timeout." },
    { id: "appr", group: "security", col: 2, row: 0, label: "Permission mode", sub: "each command", desc: "A command that the read-only classifier accepts runs with no card. Each other git or gh command follows the permission mode, in the cli category. Bypass runs it with no card." },
    { id: "repo", group: "persist", kind: "store", col: 4, row: 0, label: "Git repo", sub: ".git/", desc: "The workspace repository. A git command that the mode permits writes here. The app reads it for the Git panel and for the git status block." },
    { id: "watch", group: "server", col: 3, row: 1.4, label: "Watcher", sub: "SSE on HEAD change", desc: "GitFileWatcher polls .git/HEAD, config, and the current branch ref once a second and pushes a git-changed SSE event." },
    { id: "lsp", group: "local", kind: "external", col: 3, row: 2.4, label: "LSP proxy", sub: "pylsp / typescript-language-server", desc: "A WebSocket-to-stdio tunnel that spawns python-lsp-server or typescript-language-server per connection." },
    { id: "spa", group: "browser", col: 4, row: 1.9, label: "SPA panels", sub: "git panel + editor", desc: "The React workspace: the Git changes panel refetches on each SSE event, and Monaco talks JSON-RPC through the LSP proxy." }
  ],
  edges: [
    { from: "tool", to: "appr", label: "command" },
    { from: "appr", to: "repo", label: "allowed" },
    { from: "prompt", to: "core" },
    { from: "core", to: "run" },
    { from: "run", to: "repo", label: "read" },
    { from: "repo", to: "watch" },
    { from: "watch", to: "spa" },
    { from: "lsp", to: "spa" }
  ]
});
