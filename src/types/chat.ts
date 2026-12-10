/** An inline visual rendered in chat: a hand-authored SVG diagram
 *  (Visual.diagram) or a Vega-Lite chart spec (Visual.chart). Persisted with
 *  the message, so the picture is still there on session resume. */
export interface VizArtifact {
  kind: 'svg' | 'chart';
  title: string;
  description: string;
  /** SVG markup for `svg`, a JSON Vega-Lite spec for `chart`. */
  source: string;
}

/** The size a user dragged a picture in the chat to, in CSS pixels. A diagram
 *  or a screenshot keeps its aspect ratio, so its width alone sizes it; only
 *  a chart carries a height of its own. */
export interface MediaSize {
  w: number;
  h?: number;
}

/** Inline cron card payload. Persisted as a ChatMessage row with
 *  role='cron_event' so it shows up both live (via SSE) and on
 *  session resume. Never enters Claude's prompt — the backend's
 *  visible_chat_history() filter drops cron_event rows before
 *  building the Bedrock messages array. */
export interface CronEventPayload {
  event_type: 'cron_created' | 'cron_fired' | 'cron_deleted' | 'cron_updated';
  cron_id: string;
  cron_name: string;
  run_id?: string;
  status?: 'ok' | 'failed';
  text?: string;
  /** Human-readable schedule, e.g. "every day at 09:00 · Europe/Warsaw". */
  schedule_label?: string;
  /** ISO of the next scheduled fire (absent/irrelevant for deleted). */
  next_run?: string;
  /** How long a fired run took, in ms. */
  duration_ms?: number;
  timestamp: string;
}

/** Inline cross-session message payload. Persisted as a ChatMessage row with
 *  role='session_message' (UI-only in storage, same contract as cron_event)
 *  so it shows up both live (via SSE) and on session resume.
 *  Unlike cron_event, this one IS meant to reach the model: the backend's
 *  visible_chat_history() relabels it as a user turn instead of dropping it,
 *  naming the sender inline, rather than passing 'session_message' through
 *  as a literal (invalid) API role. Emitted by
 *  server/agent_tools/cross_session.py via SendMessage.session. */
export interface SessionMessagePayload {
  from_session_id: string;
  from_title: string;
  content: string;
  timestamp: string;
}

/** The per-turn model settings every /api/chat body carries (see
 *  hooks/chatStream/turnSettings). */
export interface TurnModelSettings {
  model: string;
  effort_level: string;
  /** Workflow orchestration for this turn. Required, so every continuation
   *  of a paused turn replays the recorded value and one turn cannot change
   *  mode halfway. */
  ultracode: boolean;
}

/** A workspace file or folder picked from the composer's @ menu. It uploads
 *  when the message is sent (chatStream/workspaceFileTurn.ts). */
export interface WorkspaceRef {
  path: string;
  folder?: boolean;
}

/** The `/init` command a user row ran (hooks/initCommand.ts). The row shows
 *  what the user typed, and the model got a longer instruction built from
 *  these fields: the note after the command and the instructions file of the
 *  project that was connected. */
export interface InitCommand {
  name: 'init';
  note: string;
  path: string;
}

/** The tokens of one turn (or one leg of it), summed over every model call
 *  it sent, saved with the message.
 *
 *  `input_tokens` is the whole prompt, the part read from the cache included.
 *  `cache_read_tokens` is that cached part and `cache_write_tokens` the part
 *  written to the cache. Both are absent on a message saved before they were
 *  recorded: absent means not known, never zero (src/utils/usageLine.ts). */
export interface MessageUsage {
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
}

export interface ChatMessage {
  /** The row's stable id. The chat store stamps one on every row that enters
   *  it without one (chatStore withRowIds), and the server stamps the rows it
   *  writes. Message versions key their forks by it. */
  id?: string;
  /** The row's stored version: how many times a save changed the row in
   *  place (none: never). The server gives it, and a save sends the version
   *  it knows the server to hold (sessionStore saveBody): the server takes
   *  a change of a stored row only from a save with the row's version
   *  (server/infrastructure/sessions.py _with_stored_versions). */
  rev?: number;
  role:
    | 'user'
    | 'assistant'
    | 'cron_event'
    | 'session_message'
    | 'agent_report'
    | 'agent_answer'
    | 'task_report'
    | 'compact_summary';
  content: string;
  timestamp: string;
  /** Populated when role === 'cron_event'. Renders as a CronEventCard
   *  instead of normal message bubble. */
  cronEvent?: CronEventPayload;
  /** role='agent_report' (UI-only in storage, relabeled as a user turn for the
   *  model): agent reports delivered outside a live turn, so the work of a
   *  cancelled team, a background agent or a resumed agent still reaches
   *  both the user and the next turn. */
  agentReport?: AgentReportPayload;
  /** role='agent_answer': the assistant's answer written by the wake turn
   *  after agent reports landed with no turn running. Backend-owned row so
   *  it survives saves; rendered as an assistant bubble. */
  agentAnswer?: AgentAnswerPayload;
  /** role='task_report' (UI-only in storage, relabeled as a user turn for the
   *  model): the result of a background command this chat started, which
   *  finished after the turn that started it (server/tasks/wake.py). */
  taskReport?: TaskReportPayload;
  /** role='compact_summary' (backend-owned): a /compact summary that stands in
   *  for every row above it in what the model reads. `content` is the summary
   *  the model gets. */
  compactSummary?: CompactSummaryPayload;
  /** Populated when role === 'session_message'. Renders as a
   *  SessionMessageCard. */
  sessionMessage?: SessionMessagePayload;
  attachments?: Attachment[];
  attachmentNames?: string[];
  /** Backend attachment ids for this message. Shipped with every turn's
   *  history so the backend re-injects the files' content at this message's
   *  position (attachments are session state), and reused by
   *  regenerate/edit-resend to re-attach the same files. */
  attachmentIds?: string[];
  toolUse?: ToolUseEvent[];
  skills?: string[];
  traces?: SkillTrace[];
  /** Live + final progress of each blocking Agent call's card, keyed by its
   *  card id (team_id in the frame). Populated by team_progress SSE events;
   *  consumed by the agent rows (AgentRows.tsx) rendered alongside the Agent
   *  tool_use row. */
  teamReports?: Record<string, TeamReportData>;
  _thinkingMs?: number;
  _thinkingText?: string;
  /** The user opened this row's thinking box. Absent means closed: a box
   *  opens only when the user opens it, and the choice is saved with the
   *  session. */
  _thinkingOpen?: boolean;
  _usage?: MessageUsage;
  /** Index-grounding summary for this turn: how many indexed folders were
   *  searched and how many passages were injected. `searched: 0` renders as
   *  "no index searched", so a silent no-grounding can't masquerade as the
   *  model failing to find data. Set from the `grounding` SSE event. `id`
   *  keys the persisted passages behind this answer
   *  (GET /api/sessions/{sid}/grounding/{id}) — when present, the chip is a
   *  button that opens them. */
  grounding?: { searched: number; passages: number; id?: string };
  /** Set when the user cut this turn short (Stop button or ESC). The
   *  content ends in "(Stopped)" and any toolUse entry that was still
   *  running carries status 'stopped'. */
  stopped?: true;
  /** An assistant row appended outside the chat stream, while a turn may be
   *  streaming: a slash command's card or intro (/workflow, /ci)
   *  rows. It draws as a bubble of its own and no
   *  later row joins it (turnEntries), so a running turn's rows and live
   *  reply never land in it. */
  standalone?: true;
  /** Interactive user question from ask_user tool.
   *
   * Single-question rounds populate `userQuestion`. When the assistant emits
   * MULTIPLE AskUser tool calls in one streaming round, we collapse
   * them into `userQuestions` (a list) on a single message. The card renders
   * a single question as clean answer chips (picking one submits immediately)
   * and 2+ questions stacked into one form with a single submit. Both fields
   * can coexist for back-compat — the renderer prefers `userQuestions` when it
   * has at least one entry. `answered` is persisted on submit so a re-render
   * or session restore keeps the card disabled (no duplicate continuation),
   * and `answer` holds what the user answered: later turns send the model
   * each question with its answer (chatStream/history.ts), so it does not
   * ask again.
   */
  /** The workspace files and folders this message attached from the @ menu.
   *  A resend whose uploads never finished uploads them again
   *  (chatStream/resend.ts). */
  workspaceRefs?: WorkspaceRef[];
  /** The command this user row ran, when the model got more than the row
   *  shows. Saved with the session, so a Regenerate or an edit of the row
   *  builds the request again (chatStream/resend.ts). */
  command?: InitCommand;
  userQuestion?: {
    question: string;
    options: string[];
    toolUseId: string;
    answered?: boolean;
    answer?: string;
    /** Closed unanswered: the user sent a message instead (chatStream/waitingCards). */
    skipped?: boolean;
  };
  userQuestions?: Array<{
    question: string;
    options: string[];
    toolUseId: string;
    answered?: boolean;
    answer?: string;
    /** Closed unanswered: the user sent a message instead (chatStream/waitingCards). */
    skipped?: boolean;
  }>;
  /** On the message that carries a question card or a workspace-folder
   *  prompt: the settings of the turn that paused on it. The answer resumes
   *  that turn on exactly these, whatever the window-wide picker shows by
   *  the time the user answers. */
  turnSettings?: TurnModelSettings;
  /** Diagrams and charts from Visual.diagram / Visual.chart. A list: one
   *  turn can emit several (e.g. three layout options to choose between). */
  visuals?: VizArtifact[];
  /** Sizes the user dragged this message's pictures to, keyed `viz-<index>`
   *  for a visual and `shot-<tool index>` for a preview screenshot. A missing
   *  key is the natural size. UI-only: the prompt never reads it. */
  mediaSizes?: Record<string, MediaSize>;
  /** Inline artifact from the Artifact.create tool */
  programArtifact?: {
    title: string;
    html: string;
    description: string;
  };
  /** Summary + link card for a plan saved via the Plan tool. The full
   *  markdown lives in data/plans/ and opens in the dock's plan panel. */
  plan?: {
    id: string;
    title: string;
    summary: string;
  };
}

/** What the server measured about one tool call's result. Every key may be
 *  null: a tool that has no such number says so, and the row renders a
 *  number-based chip only when the field is a number. */
export interface ToolMeta {
  durationMs: number | null;
  outputChars: number | null;
  truncated: boolean | null;
  lines: number | null;
  bytes: number | null;
  added: number | null;
  removed: number | null;
}

/** One screenshot of a Browser call. */
export interface PreviewShot {
  media_type: string;
  data: string;
  caption?: string;
}

/** One step of a Browser call: its id (Browser.click), its place in the
 *  call and its own arguments. */
export interface ToolStep {
  name: string;
  step: number;
  total: number;
  input?: Record<string, unknown>;
}

export interface ToolUseEvent {
  /** The provider's tool_use id when the frame carried one, else the tool
   *  name: a row from an older transcript, a slash command's synthetic card,
   *  or a frame a provider could not tag. Two parallel same-named calls
   *  therefore have distinct ids and each takes its own input and result. */
  toolId: string;
  /** The card whose decision patches this row. A later call can reuse toolId. */
  approvalCardId?: string;
  toolName: string;
  input: Record<string, unknown>;
  result?: string;
  /** 'stopped' is client-only: the kill switch (Stop / ESC) stamps it on
   *  every step that was still running or pending so the committed
   *  transcript shows a terminal glyph instead of a spinner. */
  status: 'pending' | 'running' | 'complete' | 'error' | 'stopped';
  /** Characters of tool arguments received so far while the call is still
   *  streaming (a whole HTML app can take minutes); shown next to the spinner. */
  progressChars?: number;
  /** True from the first size report until the whole arguments arrive: the
   *  model still writes this call. The headline of the live reply names it
   *  ("Writing report.html… 48 KB"). */
  argsStreaming?: boolean;
  /** The screenshots of a Browser call, in step order: the base64 JPEGs the
   *  model also received as image content blocks, so the human sees exactly
   *  what the model saw. */
  previewImages?: PreviewShot[];
  /** Live only: the step of a Browser call that runs now (the tool_step
   *  frame). */
  step?: ToolStep;
  /** The server's verdict on the result (skill_result.is_error): what made
   *  `status` 'error'. Absent until the result lands. */
  isError?: boolean;
  /** The command's exit code (skill_result.exit_code); null for a tool that
   *  has none. Absent until the result lands. */
  exitCode?: number | null;
  /** Set by the server's skill_result frame; absent on rows from older
   *  transcripts and slash commands. */
  meta?: ToolMeta;
  /** The model round that issued the call, from its skill frame, counted
   *  across the legs of one turn: a leg that resumes the turn counts on from
   *  the leg that paused (sseStream.nextRoundBase). Absent on older rows and
   *  slash-command rows. The activity groups split where
   *  it changes (AgentCard.groupForActivity). */
  round?: number;
  /** When the call's skill frame arrived (Date.now()), on a live row only:
   *  the running group's elapsed chip counts from it, so the count survives
   *  a remount of the row. Never committed (sseStream.committedToolUse,
   *  streamControl.stoppedToolUse). */
  startedAt?: number;
}

export interface SkillTrace {
  /** The provider's tool_use id, '' when the skill frame carried none. */
  id: string;
  /** See ToolUseEvent.approvalCardId. */
  approvalCardId?: string;
  name: string;
  input: Record<string, unknown>;
  output: string;
  /** 'running' until the skill_result lands, then the server's verdict
   *  (is_error). A commit maps a trace with no result to 'stopped' (it never
   *  ran, or its result is still to come and patches the row), except the
   *  call an approval card waits on. */
  status: 'running' | 'complete' | 'error';
  /** See ToolUseEvent.exitCode. */
  exitCode?: number | null;
  /** See ToolUseEvent.meta. */
  meta?: ToolMeta;
  /** Set once this trace has received its skill_result. Lets repeated
   *  same-named tool calls (e.g. three Cron.create) each claim their own
   *  result instead of all matching the first trace by name. */
  resolved?: boolean;
  /** See ToolUseEvent.previewImages. */
  previewImages?: PreviewShot[];
  /** See ToolUseEvent.round. */
  round?: number;
  /** The call the stream paused on for an approval card: the server sends
   *  no result for it, and the card's answer patches its committed row
   *  (approvalLeg). */
  paused?: boolean;
}

/** One progress event emitted by an agent runtime turn. Shaped to mirror
 *  the backend payload in server/agents/runtime.py (_emit). */
export interface TeamProgressEvent {
  /** The event's line number in the agent's journal; the agent pane merges
   *  its live feed on it. Absent on scaffold events and runtime notices. */
  seq?: number;
  agent_id?: string;
  agent_name?: string | null;
  agent_type?: string;
  team_id?: string | null;
  /** Set on every event of a Agent child so the card can badge the
   *  row as a spawned child of another agent. */
  parent_agent_id?: string | null;
  phase:
    | 'team_started'
    | 'team_completed'
    | 'started'
    | 'turn_start'
    | 'text'
    | 'tool_call'
    | 'tool_result'
    | 'completed'
    | 'failed'
    // A limit or a cancel ended the run (server/agents/outcome.py); its
    // stop_reason names which.
    | 'killed'
    | 'finished';
  // payload, phase-dependent
  task?: string;
  model?: string | null;
  max_turns?: number;
  turn?: number;
  turns_used?: number;
  /** Budget readout carried on turn_start events (and max_turns on started). */
  elapsed_s?: number | null;
  deadline_s?: number | null;
  cost_usd?: number | null;
  budget_state?: string;
  stop_reason?: string;
  text?: string;
  tool_name?: string;
  tool_input_preview?: string;
  output_preview?: string;
  /** Full (capped ~4KB) tool input/output for the click-to-expand view.
   *  The *_preview fields stay short for the collapsed log line. */
  tool_input_full?: string;
  output_full?: string;
  status?: string;
  error?: string;
  // team_started
  team_name?: string;
  description?: string;
  agents?: Array<{
    name: string;
    task: string;
    agent_type: string;
    role?: 'team';
  }>;
  agents_completed?: number;
}

/** One agent's report row as delivered by the backend (team results,
 *  agent_report session rows). */
export interface AgentReportRow {
  name?: string;
  agent_id?: string;
  agent_type: string;
  task: string;
  result: string;
  status: string;
  /** completed | round_limit | deadline | cost_cap | refused_calls | cancelled | failed */
  stop_reason?: string;
  turns_used?: number;
}

export interface AgentAnswerPayload {
  text: string;
  team_id?: string;
  team_name?: string;
  model?: string | null;
  timestamp?: string;
}

/** What a /compact run (server/chat/compact_route.py) or a background
 *  summary at the end of a long turn (server/chat/turn_end_compaction.py)
 *  did. */
export interface CompactSummaryPayload {
  /** What the user asked the summary to keep; '' when no note was given. */
  note: string;
  /** Prompt messages the summary replaced. */
  messages: number;
  before_chars: number;
  after_chars: number;
  /** True when the app made the summary on its own, after a turn that ended
   *  above the turn-end limit. */
  background?: boolean;
  /** The real prompt size (tokens) of that turn's last model call. */
  before_tokens?: number;
  /** A background summary: when the history it holds ended (the start of
   *  that turn's last model call, ISO 8601). The row's own timestamp is the
   *  time of its position in the chat. */
  through?: string;
  /** A background summary: the ids of the rows before `through` that it does
   *  not hold (a message or a report that came while the turn ran and that
   *  the turn did not read). They stay below the row. */
  unread?: string[];
  /** A background summary: the ids of the rows below it that it holds all
   *  the same (a row the turn read that came after an unread one). The next
   *  request leaves them out (chatStream/history.ts). */
  held?: string[];
}

/** A finished background command's result (server/tasks/wake.py). */
export interface TaskReportPayload {
  task_id: string;
  command: string;
  /** completed | failed | killed */
  status: string;
  exit_code?: number | null;
  started_at?: string;
  duration_ms?: number | null;
  output_tail?: string;
  timestamp?: string;
}

export interface AgentReportPayload {
  team_id: string;
  team_name: string;
  description?: string;
  /** Why the reports arrive as a row rather than inside a turn. */
  reason?: string;
  timestamp?: string;
  agents: AgentReportRow[];
}

export interface TeamAgentReport {
  agent_id?: string;
  name: string;
  task: string;
  agent_type: string;
  role: 'team';
  /** See utils/agentOutcome: a killed run shows 'stopped', its stop_reason names why. */
  status: 'pending' | 'running' | 'completed' | 'failed' | 'stopped';
  model?: string | null;
  /** Set when this row is a Agent child of another agent. */
  parent_agent_id?: string | null;
  turns_used?: number;
  /** Why the run ended, when the backend named it (round_limit, deadline, cost_cap, refused_calls, cancelled). */
  stop_reason?: string;
}

export interface TeamReportData {
  team_id: string;
  team_name: string;
  description?: string;
  status: 'running' | 'completed';
  /** Client-side receipt times (ms epoch) for the elapsed display. */
  started_at?: number;
  completed_at?: number;
  agents: Record<string, TeamAgentReport>; // keyed by agent name (or agent_id if name missing)
  agentOrder: string[];                    // preserves insertion order
}

/**
 * Generic approval request emitted by the backend. The frontend reads
 * `preview` to pick a renderer. Categories come from the backend's
 * ApprovalSpec registry and are open-ended strings, not a literal union.
 */
export type PreviewKind = 'diff' | 'command' | 'text';
export type RiskHint = 'low' | 'medium' | 'high';

export interface ApprovalRequest {
  /** The server's id for the card (server/approval/cards.py). */
  card_id: string;
  tool_use_id: string;
  action: string;
  /** The name the model calls this tool by (server/tool_surface.py). */
  tool?: string;
  category: string;
  preview: PreviewKind;
  summary: string;
  payload: Record<string, unknown>;
  risk_hint?: RiskHint | null;
  explanation?: string | Record<string, unknown> | null;
  /** The server asks for this call every time (a hard floor), so a
   *  remember-for-session choice on its card would be ignored. */
  always_asks?: boolean;
}

export interface Attachment {
  id: string;
  name: string;
  type: string;
  size: number;
  url?: string;
}

/** Approval category — extensible string (backend registry decides values). */
export type ApprovalCategory = string;

/** A goal_eval verdict. 'not_checked' is not a judgment: the judge could not
 *  run or could not be understood, and the feedback says why. The goal stays
 *  active and the check is neither a pass nor a block. */
export type GoalVerdict = 'achieved' | 'not_achieved' | 'blocked' | 'not_checked';

/** All SSE event types from the server */
export interface SSEEventData {
  // Text streaming
  text?: string;
  thinking?: string;
  thinking_start?: boolean;
  thinking_stop?: boolean;
  /** Turn phase: 'preparing' | 'searching' | 'connecting' during setup, or a
   *  free-text mid-turn phase ("Compacting conversation context...",
   *  continuation after an output-limit cut). */
  status?: string;
  error_code?: string;

  // Skill/tool traces
  skill?: string;
  skill_input?: string;
  input?: Record<string, unknown>;
  skill_result?: string;
  output?: string;
  /** On skill, skill_input and skill_result frames: the provider's tool_use
   *  id of the call, empty for a frame a provider could not tag. */
  tool_use_id?: string;
  /** On skill frames: the model round that issued the call, counted from 0
   *  in each request, a continuation's too (server/chat/engine/runner.py). */
  round?: number;
  /** On skill_result frames: the server judged the output an error. */
  is_error?: boolean;
  /** On skill_result frames: the command's exit code, null for a tool that
   *  has none. */
  exit_code?: number | null;
  /** On skill_result frames: what the server measured about the call
   *  (server/tool_meta.py). The server sends every key, null when unknown;
   *  the client reads it as a ToolMeta (chatStream/toolMeta.ts). */
  meta?: {
    duration_ms?: number | null;
    output_chars?: number | null;
    truncated?: boolean | null;
    lines?: number | null;
    bytes?: number | null;
    added?: number | null;
    removed?: number | null;
  };
  /** On the skill_result of a Browser call that took screenshots. */
  preview_images?: PreviewShot[];

  // Approvals (new generic shape)
  approval_request?: ApprovalRequest;

  // Workspace integration
  ws_auto_applied?: {
    path?: string;
    original?: string;
    content?: string;
    /** The root the write was bound to; null when none was connected. */
    workspace_root?: string | null;
  };
  ws_workspace_prompt?: Record<string, unknown>;
  ws_folder_opened?: string;

  // Special cards
  plan_blocked?: Record<string, unknown>;
  security_blocked?: Record<string, unknown>;
  hook_blocked?: { tool_name?: string; reason?: string };
  /** Auto-mode's classifier circuit breaker tripped for the rest of this
   *  turn (server.security.permissions.record_classifier_verdict). */
  auto_mode_breaker?: { reason?: string };
  /** The turn changed these code files (absolute paths) and the Code tools
   *  switch is on (server/code_tools/turn_checks.py). */
  code_checks_offer?: { files: string[] };
  goal_eval?: { verdict?: GoalVerdict; feedback?: string; confidence?: number; attempt?: number; cap?: number };
  stop_hook_block?: { reason?: string; attempt?: number };
  goal_cap_reached?: { attempt?: number; cap?: number; source?: string };
  workflow_preview?: { script: string; name?: string; description?: string; phases?: unknown[]; budget_tokens?: number | null; args?: unknown; model_id?: string; effort_label?: string; workspace_path?: string; resume_from_run_id?: string };
  workflow_started?: { run_id: string; name?: string; resumed_from?: string };
  user_question?: Record<string, unknown>;
  program_artifact?: Record<string, unknown>;
  skill_progress?: { name: string; chars: number; tool_use_id?: string; input?: Record<string, string> };
  /** The step of a Browser call that starts now (server/preview/batch.py). */
  tool_step?: ToolStep & { tool_use_id: string };
  viz_artifact?: Record<string, unknown>;
  plan_generated?: Record<string, unknown>;
  notify?: Record<string, unknown>;
  /** Live per-agent progress emitted by server/agents/event_bus.py.
   *  Dispatched by useChatStream into the owning message's `teamReports`
   *  map and rendered as agent rows (AgentRows.tsx). */
  team_progress?: TeamProgressEvent;
  /** Inline cron card emitted by server/cron_scheduler.py — both when a
   *  cron is created/deleted (via the chat-driven tool) and when a cron
   *  fires in the background. Dispatched by useChatStream as a fresh
   *  ChatMessage with role='cron_event' so it appears live and is
   *  already in chat_history for replay on session resume. */
  cron_event?: CronEventPayload;
  /** Cross-session message emitted by server/agent_tools/cross_session.py's
   *  SendMessage.session, delivered via the same emit_session_event path as
   *  cron_event. Dispatched as a fresh ChatMessage with role='session_message'. */
  session_message?: SessionMessagePayload;

  // Usage/tokens
  usage?: {
    input_tokens?: number;
    output_tokens?: number;
    total_input?: number;
    total_output: number;
    /** Prompt tokens actually sent this turn, cumulative and normalized across
     *  the providers' two cache conventions. The number a reader means by
     *  "tokens in" — unlike total_input, which counts only the uncached
     *  remainder and reads as ~0 whenever prompt caching is working. */
    total_prompt: number;
    /** The part of total_prompt read from the prompt cache, and the part
     *  written to it, cumulative over the turn's model calls. */
    total_cache_read?: number;
    total_cache_creation?: number;
    estimated_cost_usd: number;
    context_used?: number;
    context_max?: number;
  };

  // Session
  error?: string;
  /** Emitted once at the head of a turn: how many indexed folders were searched
   *  and how many passages were injected as grounding for this question, plus
   *  the persisted answer-sources id when passages were injected. */
  grounding?: { searched: number; passages: number; id?: string };
  /** Emitted at the head of a turn that is NOT running what the composer
   *  shows: a budget fallback swapped the model, the resolved model could not
   *  honour the requested effort, and/or the turn asked for Ultracode and the
   *  model it runs on cannot orchestrate. */
  turn_downgrade?: {
    requested_model: string;
    effective_model: string;
    requested_effort: string;
    effective_effort: string;
    model_changed: boolean;
    effort_changed: boolean;
    /** True when the turn asked for Ultracode and runs without it. */
    ultracode_dropped?: boolean;
    reason: string;
  };

  /** The model read a message the user sent into this running turn, at this
   *  point of the stream: what streamed before it is the reply it had
   *  written, and what follows answers the message. */
  midturn_read?: { text: string };
  /** The round streaming now stopped before it started its answer, to read a
   *  message the user sent into the turn: its thinking is dropped, and the
   *  next round answers with the message in it. */
  round_discarded?: { reason: string };

  // Tasks
  todo_update?: unknown;
}
