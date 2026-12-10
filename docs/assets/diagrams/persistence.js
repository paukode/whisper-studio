/* Architecture: persistence: startup migrations, the session files, the SQLite index, and the session latch */
WSDiagram.mount("persistence-diagram", {
  title: "Persistence: startup, session files, the index, and the session latch",
  grid: { nodeW: 172, nodeH: 62, gapX: 56, gapY: 40 },
  groups: {
    server: { label: "Server" }, persist: { label: "On disk" }
  },
  nodes: [
    { id: "app", group: "server", col: 0, row: 0, label: "App startup", sub: "lifespan", desc: "The FastAPI lifespan runs once on boot, before any request is served." },
    { id: "mig", group: "server", col: 1, row: 0, label: "Run migrations", sub: "migrations/runner.py", desc: "Numbered migration modules are discovered and applied in order; the schema_version table tracks what has already run. Migration 028 moved the sessions from the database to files in project folders. After the migrations, sync_index makes the index agree with the files on disk." },
    { id: "files", group: "persist", kind: "store", col: 2, row: 0, label: "Session files", sub: "projects/<project>/<id>.jsonl", desc: "The source of truth. One .jsonl file for each session (metadata line, segment lines, chat rows) in the folder of its project, or in sessions/ with no workspace. Next to it, the folder of the session: scratch/, subagents/, tool-results/, requests/, goal.json and tasks.json." },
    { id: "db", group: "persist", kind: "store", col: 2, row: 1, label: "SQLite (WAL)", sub: "storage/sessions.db", desc: "One database file in WAL mode: busy_timeout=5000, synchronous=NORMAL. Readers and a single writer proceed concurrently. It holds the index of the session files and the companion tables, not the sessions." },
    { id: "sess", group: "persist", kind: "store", col: 3, row: 0, label: "sessions", sub: "index of the files", desc: "Only an index for the session list and the search: id, title and its flags, timestamps, workspace_path, pinned, archived, segment_count, chat_count. The app can build it again from the files." },
    { id: "cost", group: "persist", kind: "store", col: 3, row: 1, label: "session_costs", sub: "per-call token counts", desc: "One row per billed model call: token counts, cache reads and writes, source and count provenance, and API duration; priced at read time. Backs the Costs tab and the spend caps." },
    { id: "cron", group: "persist", kind: "store", col: 3, row: 2, label: "cron_runs", sub: "run history", desc: "Per-job scheduled-task run history with a status lease (running / ok / failed) so a fire interrupted by a restart can be reconciled." },
    { id: "latch", group: "server", col: 4, row: 0, label: "Session latch", sub: "freeze config", desc: "On a session's first turn, model, chat_models, effort, the Ultracode switch, permission mode and region are snapshotted in memory and reused for the rest of the session. A restart drops the snapshot." }
  ],
  edges: [
    { from: "app", to: "mig", label: "boot" },
    { from: "mig", to: "db", label: "apply" },
    { from: "mig", to: "files", label: "sync index" },
    { from: "files", to: "sess", label: "indexed" },
    { from: "db", to: "sess" },
    { from: "db", to: "cost" },
    { from: "db", to: "cron" },
    { from: "sess", to: "latch", label: "per session" }
  ]
});
