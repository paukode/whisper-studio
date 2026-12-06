import { createStore, type StoreApi } from 'zustand/vanilla';
import type { ForksIndex } from '@/types/versions';
import type { ChatMessage, ApprovalCategory, ToolUseEvent, PreviewKind, RiskHint, TeamProgressEvent, TeamReportData, TurnModelSettings } from '@/types/chat';
import { foldTeamProgressIntoMap, foldTeamResultsInto } from '@/hooks/chatStream/teamProgress';
import { activeMs, beginWait, endAllWaits, endWait, waitKindOfTool, type WaitSpan, type WaitKind } from '@/hooks/chatStream/waitClock';
import { compactSummaryIndex } from '@/utils/compactSummaryPlace';

/** One wait reason per tool row. An untagged frame's row carries the tool
 *  name as its id, so two parallel untagged sleeps share an id; the sequence
 *  number keeps their waits apart. */
let toolWaitSeq = 0;
const toolWaitReason = (toolId: string) => `tool:${toolId}#${++toolWaitSeq}`;

/** The oldest open wait reason of a tool id. Untagged rows complete in
 *  order, so the oldest one is the call a result belongs to. Object keys
 *  keep their insertion order. */
function firstToolWaitReason(reasons: Record<string, WaitKind>, toolId: string): string | undefined {
  const prefix = `tool:${toolId}#`;
  return Object.keys(reasons).find((r) => r.startsWith(prefix));
}

/** A new row id. */
export const newRowId = (): string => crypto.randomUUID();

/** The row with an id: the same object when it has one. */
export function withRowId(message: ChatMessage): ChatMessage {
  return message.id ? message : { ...message, id: newRowId() };
}

/** The rows with ids: the same array when every row has one, so a store
 *  update that adds no row keeps the identity that saves and memos compare. */
export function withRowIds(messages: ChatMessage[]): ChatMessage[] {
  return messages.every((m) => m.id) ? messages : messages.map(withRowId);
}

/**
 * Where a session's turn is. ONE field, written only by `startTurn` and
 * `finishStream`; `isStreaming` is derived from it in the same update.
 *
 * - `idle`: nothing runs. A card may still wait on the user (currentApproval),
 *   whichever leg of the turn raised it.
 * - `starting`: a send is getting ready (a /file upload) and opens its stream
 *   next. The code that started it either starts the stream or finishes it.
 * - `approvedAction`: an action the user approved runs; its continuation
 *   streams next (hooks/chatStream/approvalLeg).
 * - `streaming`: a stream is open.
 */
export type TurnPhase = 'idle' | 'starting' | 'approvedAction' | 'streaming';

/**
 * Generic pending approval. The shape is the same regardless of action —
 * `preview` tells the banner which renderer to use, `payload` carries
 * preview-specific fields (e.g. {path, original, content} for diff,
 * {command} for command, {paths} for list).
 */

export interface PendingApproval {
  /** The server's id for this card (server/approval/cards.py): the Yes runs
   *  what the server recorded under it, once. */
  cardId: string;
  toolUseId: string;
  action: string;
  /** The name the model calls this tool by. Text the model reads uses it
   *  (approvalName); the action stays the id the app works with. */
  tool?: string;
  category: string;
  preview: PreviewKind;
  summary: string;
  payload: Record<string, unknown>;
  riskHint?: RiskHint | null;
  explanation?: string | Record<string, unknown> | null;
  /** A hard floor the server asks for every time: the card offers no
   *  "Yes, all" / "Block", since the server would ignore that choice. */
  alwaysAsks: boolean;
  sessionId: string;
  /** Model, effort and response length of the turn that paused here. The
   *  continuation resumes on exactly these, whatever the (window-wide)
   *  picker shows by the time the user answers. */
  turnSettings: TurnModelSettings;
}

/** Session approval/denial memory per category */
export type SessionApprovalMode = 'allow' | 'deny' | 'ask';
export type SessionApprovals = Record<string, SessionApprovalMode>;

/**
 * Auto-mode circuit breaker notification (server.security.permissions).
 * Set once when the backend's rolling denial counter trips for this turn
 * and auto mode falls back to asking for every remaining approval-gated
 * call; cleared when the user resumes auto mode or a genuinely new turn
 * starts. `sessionId` is the owning session — same reasoning as
 * PendingApproval.sessionId, so the resume action always targets the
 * right store even if the user has switched sessions since it fired.
 */
export interface AutoModeBreaker {
  reason: string;
  sessionId: string;
}

/**
 * The offer to run the code checks on the files the last turn changed
 * (server/code_tools/turn_checks.py). Shown by CodeChecksBanner until the user
 * answers or the next turn starts. `sessionId` is the owning session.
 */
export interface CodeChecksOffer {
  files: string[];
  sessionId: string;
}

export interface ChatState {
  messages: ChatMessage[];
  /** See TurnPhase. */
  turnPhase: TurnPhase;
  /** Counts startTurn calls, so a leg that awaited something can tell that
   *  its turn was stopped or replaced meanwhile. */
  turnSeq: number;
  /** turnPhase !== 'idle'. Derived: never written on its own. */
  isStreaming: boolean;
  currentStreamContent: string;
  currentThinkingContent: string;
  /** The live thinking box is open: only the user opens it (it starts closed
   *  every round), and the round's committed row keeps the choice
   *  (ChatMessage._thinkingOpen). */
  thinkingOpen: boolean;
  /** Tool traces shown in real-time during streaming */
  currentStreamToolUse: ToolUseEvent[];
  /** Turn-local team reports, folded live from team_progress / team_results
   *  SSE events WHILE the assistant message does not exist yet. Rendered by
   *  StreamingMessage; taken (and cleared) at commit time so the report ends
   *  up on the final assistant message and persists with chat_history. */
  liveTeamReports: Record<string, TeamReportData>;
  /** Messages the user sent into the running turn that the model has not read
   *  yet. They render below the live reply. The stream's `midturn_read` frame
   *  moves each one into the transcript at the point the model read it, so
   *  the answer to it starts a reply of its own; any still held when the
   *  stream ends follow its last row. */
  pendingMidTurn: ChatMessage[];

  /** The version switchers of the active path, by head row id (from the
   *  session load and from every versions operation). */
  forks: ForksIndex;
  /** The server's version count of this chat history. Every save sends it
   *  (sessionStore saveBody). */
  historyRev: number;
  /** A versions operation (edit, regenerate, delete, switch) runs in this
   *  session (hooks/chatStream/versions). */
  versionsBusy: boolean;

  /** Queue of pending approvals (FIFO) */
  approvalQueue: PendingApproval[];
  /** Currently displayed approval */
  currentApproval: PendingApproval | null;
  /** tool_use_ids of cards the user closed by sending a message instead of
   *  answering them (chatStream/waitingCards). The next request names them,
   *  so the server resumes their paused turn with them closed. */
  skippedCards: string[];

  /** Session approval memory — per-category allow/deny/ask */
  sessionApprovals: SessionApprovals;
  sessionDenials: Record<string, boolean>;

  /** Auto-mode circuit breaker notification, or null while it hasn't
   *  tripped (the common case). See AutoModeBreaker above. */
  autoModeBreaker: AutoModeBreaker | null;

  /** The code checks offer of the last turn, or null. */
  codeChecksOffer: CodeChecksOffer | null;

  /** Thinking timer state */
  thinkingStartTime: number | null;
  thinkingElapsedMs: number;
  /** The waits of this stream (an approval card, a question, a sleep tool):
   *  the thinking timer skips them and shows them apart (waitClock.ts). */
  waitSpans: WaitSpan[];
  /** The waits open now, by reason id. */
  waitReasons: Record<string, WaitKind>;
  inputTokens: number;
  outputTokens: number;
  /** The part of inputTokens read from the prompt cache, or null while the
   *  turn has not reported it: the token line then shows the whole prompt
   *  as one number (src/utils/usageLine.ts). */
  cacheReadTokens: number | null;
  estimatedCost: number;
  /** Session-cumulative counterparts: every turn's tokens and cost added up,
   *  which is what the composer readout shows. The per-turn fields above reset
   *  at the head of each turn (each message's meta line reads them); these keep
   *  counting, and are rehydrated from /api/costs/session/{id} when a session is
   *  reopened so they cover the whole conversation, not just this page load. */
  sessionInputTokens: number;
  sessionOutputTokens: number;
  /** The cached part of sessionInputTokens, null until it is known. */
  sessionCacheReadTokens: number | null;
  sessionCost: number;
  /** The recorded session's pricing note (the dated GPT list-rate note when
   *  any round ran on GPT, '' otherwise) and how many of its rounds had
   *  estimated token counts. From /api/costs/session/{id}, refreshed when a
   *  session is opened and after each turn. */
  sessionCostNote: string;
  sessionEstimatedRounds: number;
  /** Live context-window usage for the turn, from the usage SSE frame's
   *  context_used/context_max (real per-round token counts). Drives the
   *  composer readout's context meter. 0 = not yet reported this session. */
  contextUsed: number;
  contextMax: number;

  /** SSE diagnostics */
  sseEventCount: number;

  /** Last tool info for empty-bubble fallback */
  lastToolName: string | null;
  lastToolOutput: string | null;
  lastToolError: string | null;

  // Actions
  addMessage: (message: ChatMessage) => void;
  /** Put a compact_summary row from the session channel at its place
   *  (utils/compactSummaryPlace), once: a row already here with the same id,
   *  or a summary with the same timestamp, is not added again. */
  placeCompactSummary: (row: ChatMessage) => void;
  setMessages: (messages: ChatMessage[]) => void;
  appendStreamToken: (token: string) => void;
  appendThinkingToken: (token: string) => void;
  /** Show `text` as the live thinking, in place of what streamed: a round
   *  that stopped before its answer takes its thinking back. */
  replaceLiveThinking: (text: string) => void;
  addStreamToolUse: (trace: ToolUseEvent) => void;
  /** Update the first still-running live row whose toolId equals `key`: the
   *  provider's tool_use id when the frame carried one, else the tool name. */
  updateStreamToolUse: (key: string, updates: Partial<ToolUseEvent>) => void;
  /** Fold one live team_progress event into the turn-local report. */
  foldTeamEvent: (ev: TeamProgressEvent) => void;
  /** Fold the final team_results payload into the turn-local report. */
  foldTeamResults: (payload: unknown) => void;
  /** Return the turn-local reports (undefined when empty) and clear them.
   *  Called exactly once per commit site so the report lands on the message
   *  being committed and never leaks into a later turn. */
  takeTeamReports: () => Record<string, TeamReportData> | undefined;
  /** Enter a turn phase other than idle, with fresh per-turn live state.
   *  Returns the new turnSeq. */
  startTurn: (phase: Exclude<TurnPhase, 'idle'>) => number;
  /** Back to idle, adding the final message in the same render pass. The
   *  only way out of a turn phase. `leg` is the
   *  turnSeq the caller's startTurn returned: when a newer leg started since,
   *  only the message is added. Stop passes none: it always ends the turn. */
  finishStream: (message?: ChatMessage, leg?: number) => void;
  /** Commit what the turn has streamed SO FAR as its own assistant message and
   *  reset the live accumulators, WITHOUT ending the turn. Used right before a
   *  standalone card (workflow approval, workspace picker) is
   *  appended mid-turn, so the card lands below the prose that introduced it
   *  and whatever the model says next lands below the card. */
  flushStreamSegment: (message: ChatMessage) => void;
  /** Hold a message sent into the running turn until the model reads it.
   *  The caller gives it an id (newRowId), so the store holds the caller's
   *  own object and dropMidTurnNote finds it. */
  queueMidTurnNote: (message: ChatMessage) => void;
  /** Take the held message the model just read: the one with this text, else
   *  the oldest. Undefined when none is held (it was already committed, at a
   *  card the turn paused on). */
  takeMidTurnNote: (text: string) => ChatMessage | undefined;
  /** Remove a held message whose delivery failed, wherever it is by now: still
   *  held, or already in the transcript after the stream ended. */
  dropMidTurnNote: (message: ChatMessage) => void;
  /** Take every held message out of the store, so the end of the stream
   *  does not add them to the transcript. A cut of the chat's versions
   *  removes the turn they were sent into (hooks/chatStream/versions). */
  takePendingNotes: () => ChatMessage[];
  clearMessages: () => void;

  // Message versions
  /** Put the chat history the server holds in place, with its version
   *  switchers and version count: a session load, or the answer of a
   *  versions operation. */
  setHistory: (messages: ChatMessage[], forks: ForksIndex, historyRev: number) => void;
  setVersionsBusy: (busy: boolean) => void;

  // Approval actions
  enqueueApproval: (approval: PendingApproval) => void;
  showNextApproval: () => void;
  clearCurrentApproval: () => void;
  /** Drop every approval card of the session, the one on screen and the
   *  queued ones: their turn is gone (Clear, Reset session) or a new message
   *  answered them. */
  dropApprovals: () => void;
  addSkippedCards: (ids: readonly string[]) => void;
  /** Forget these closed cards: a request carrying them was accepted. */
  clearSkippedCards: (ids: readonly string[]) => void;
  setSessionApproval: (category: ApprovalCategory, mode: SessionApprovalMode) => void;
  resetSessionApprovals: () => void;

  // Auto-mode circuit breaker
  setAutoModeBreaker: (breaker: AutoModeBreaker) => void;
  clearAutoModeBreaker: () => void;

  // Code checks offer
  setCodeChecksOffer: (offer: CodeChecksOffer | null) => void;

  // Thinking/usage
  setThinkingStart: () => void;
  /** Turn phase streamed by the server: 'preparing' | 'searching' |
   *  'connecting' during setup, or a free-text mid-turn phase (compaction,
   *  continuation after an output-limit cut); null once real output
   *  (thinking/text) arrives or the stream ends. */
  streamStatus: string | null;
  setStreamStatus: (status: string | null) => void;
  setThinkingOpen: (open: boolean) => void;
  setThinkingStop: () => void;
  setUsage: (
    input: number,
    output: number,
    cost?: number,
    contextUsed?: number,
    contextMax?: number,
    cacheRead?: number,
  ) => void;
  /** Seed the session-cumulative totals from the server's recorded spend
   *  (session hydration). Never lowers a running total, so it can't undo a
   *  turn that streamed while the fetch was in flight. */
  hydrateSessionUsage: (
    input: number,
    output: number,
    cost: number,
    marks?: { note: string; estimatedRounds: number },
    cacheRead?: number,
  ) => void;
  setThinkingElapsed: (ms: number) => void;

  // Tool tracking
  setLastTool: (name: string, output: string, isError: boolean) => void;

  // SSE diagnostics
  incrementSseCount: () => void;
}

const DEFAULT_SESSION_APPROVALS: SessionApprovals = {
  write: 'ask',
  delete: 'ask',
  cli: 'ask',
};

/** Accessor passed into long-lived stream pipelines (sseStream, team
 *  progress): always resolves the SAME session's state, bound at send
 *  time. Never wire this to the active session — that is exactly the
 *  token-bleed bug parallel sessions exist to fix. */
export type StoreGetter = () => ChatState;

/** The transcript followed by the held mid-turn messages (the same array
 *  when there are none). */
function withPendingNotes(messages: ChatMessage[], pending: ChatMessage[]): ChatMessage[] {
  return pending.length === 0 ? messages : [...messages, ...pending];
}

type ChatSet = (partial: Partial<ChatState> | ((state: ChatState) => Partial<ChatState>)) => void;

/** The update with an id on every row it puts in the transcript or holds as
 *  a mid-turn note: the same object when there is nothing to stamp. */
function stampRows(update: Partial<ChatState>): Partial<ChatState> {
  let next = update;
  if (update.messages) {
    const messages = withRowIds(update.messages);
    if (messages !== update.messages) next = { ...next, messages };
  }
  if (update.pendingMidTurn) {
    const pendingMidTurn = withRowIds(update.pendingMidTurn);
    if (pendingMidTurn !== update.pendingMidTurn) next = { ...next, pendingMidTurn };
  }
  return next;
}

/** The store's set, through stampRows: the one place a row gets its id,
 *  whichever action adds it. */
function stampingSet(rawSet: StoreApi<ChatState>['setState']): ChatSet {
  return (partial) => rawSet((state) => stampRows(typeof partial === 'function' ? partial(state) : partial));
}

/**
 * Per-session chat store factory. Each live session owns one instance,
 * created and tracked by the runtime registry (sessionRuntimes.ts).
 * There is deliberately no module-level singleton export anymore: UI
 * components bind to the active session via useActiveChatStore, and
 * background pipelines bind to their owning session via getChatStore.
 */
export const createChatStore = () => createStore<ChatState>()((rawSet, get) => {
  const set = stampingSet(rawSet);
  return {
  messages: [],
  turnPhase: 'idle',
  turnSeq: 0,
  isStreaming: false,
  currentStreamContent: '',
  currentThinkingContent: '',
  thinkingOpen: false,
  streamStatus: null,
  currentStreamToolUse: [],
  liveTeamReports: {},
  pendingMidTurn: [],
  forks: {},
  historyRev: 0,
  versionsBusy: false,
  approvalQueue: [],
  currentApproval: null,
  skippedCards: [],
  sessionApprovals: { ...DEFAULT_SESSION_APPROVALS },
  sessionDenials: {},
  autoModeBreaker: null,
  codeChecksOffer: null,
  thinkingStartTime: null,
  thinkingElapsedMs: 0,
  waitSpans: [],
  waitReasons: {},
  inputTokens: 0,
  outputTokens: 0,
  cacheReadTokens: null,
  estimatedCost: 0,
  sessionInputTokens: 0,
  sessionCacheReadTokens: null,
  sessionOutputTokens: 0,
  sessionCost: 0,
  sessionCostNote: '',
  sessionEstimatedRounds: 0,
  contextUsed: 0,
  contextMax: 0,
  sseEventCount: 0,
  lastToolName: null,
  lastToolOutput: null,
  lastToolError: null,

  addMessage: (message: ChatMessage) => {
    set((state) => ({
      messages: [...state.messages, message],
    }));
  },

  placeCompactSummary: (row: ChatMessage) => {
    set((state) => {
      const known = state.messages.some(
        (m) =>
          (row.id !== undefined && m.id === row.id) ||
          (m.role === 'compact_summary' && m.timestamp === row.timestamp),
      );
      if (known) return {};
      const at = compactSummaryIndex(state.messages, row.timestamp);
      return { messages: [...state.messages.slice(0, at), row, ...state.messages.slice(at)] };
    });
  },

  setMessages: (messages: ChatMessage[]) => {
    set({ messages });
  },

  appendStreamToken: (token: string) => {
    set((state) => ({
      currentStreamContent: state.currentStreamContent + token,
    }));
  },

  appendThinkingToken: (token: string) => {
    set((state) => ({
      currentThinkingContent: state.currentThinkingContent + token,
    }));
  },

  replaceLiveThinking: (text: string) => {
    set({ currentThinkingContent: text });
  },

  addStreamToolUse: (trace: ToolUseEvent) => {
    set((state) => {
      const kind = trace.status === 'running' ? waitKindOfTool(trace.toolName) : null;
      return {
        currentStreamToolUse: [...state.currentStreamToolUse, trace],
        ...(kind ? beginWait(state, toolWaitReason(trace.toolId), kind, performance.now()) : {}),
      };
    });
  },

  updateStreamToolUse: (key: string, updates: Partial<ToolUseEvent>) => {
    // Update only the FIRST still-running row whose toolId is the key. A row
    // from a tagged frame carries the provider's tool_use id, so two parallel
    // same-named calls each take their own input and result. A row from an
    // untagged frame carries the tool name; those complete in order, so the
    // first running one is the call the event belongs to (updating every
    // same-named row made three Cron.create calls share the last result).
    set((state) => {
      const idx = state.currentStreamToolUse.findIndex(
        (t) => t.toolId === key && t.status === 'running',
      );
      // A wait tool (sleep, a question) that leaves 'running' ends its wait,
      // also when a segment flush already committed its row: the wait must
      // not stay open until the stream ends.
      const ended = updates.status !== undefined && updates.status !== 'running';
      const reason = ended ? firstToolWaitReason(state.waitReasons, key) : undefined;
      const waits = reason ? endWait(state, reason, performance.now()) : {};
      if (idx === -1) return reason ? waits : state;
      const next = state.currentStreamToolUse.slice();
      next[idx] = { ...next[idx], ...updates };
      return { currentStreamToolUse: next, ...waits };
    });
  },

  foldTeamEvent: (ev: TeamProgressEvent) => {
    set((state) => {
      const folded = foldTeamProgressIntoMap(state.liveTeamReports, ev);
      return folded ? { liveTeamReports: folded } : state;
    });
  },

  foldTeamResults: (payload: unknown) => {
    set((state) => ({
      liveTeamReports: foldTeamResultsInto(state.liveTeamReports, payload),
    }));
  },

  takeTeamReports: () => {
    const reports = get().liveTeamReports;
    if (Object.keys(reports).length === 0) return undefined;
    set({ liveTeamReports: {} });
    return reports;
  },

  startTurn: (phase: Exclude<TurnPhase, 'idle'>) => {
    // Messages the model never read were still sent: they follow the
    // stream's last row.
    const { messages, pendingMidTurn, turnSeq } = get();
    const seq = turnSeq + 1;
    set({
      messages: withPendingNotes(messages, pendingMidTurn),
      pendingMidTurn: [],
      turnPhase: phase,
      turnSeq: seq,
      isStreaming: true,
      currentStreamContent: '',
      currentThinkingContent: '',
      thinkingOpen: false,
      streamStatus: null,
      currentStreamToolUse: [],
      // A fresh turn starts with a clean live report: a prior turn that
      // errored before its commit site could take them must not leak here.
      liveTeamReports: {},
      thinkingStartTime: performance.now(),
      thinkingElapsedMs: 0,
      // A card still on screen from the last stream keeps waiting.
      ...(get().currentApproval
        ? beginWait({ waitSpans: [], waitReasons: {} }, 'approval', 'user', performance.now())
        : { waitSpans: [], waitReasons: {} }),
      inputTokens: 0,
      outputTokens: 0,
      cacheReadTokens: null,
      estimatedCost: 0,
      contextUsed: 0,
      contextMax: 0,
      sseEventCount: 0,
      lastToolName: null,
      lastToolOutput: null,
      lastToolError: null,
    });
    return seq;
  },

  finishStream: (message?: ChatMessage, leg?: number) => {
    set((state) => {
      // A newer leg took the session over (a re-send replaced this stream):
      // this leg's final message still lands, the newer leg keeps its phase
      // and live state.
      if (leg !== undefined && leg !== state.turnSeq) {
        return message ? { messages: [...state.messages, message] } : {};
      }
      return {
        turnPhase: 'idle',
        isStreaming: false,
        streamStatus: null,
        currentStreamContent: '',
        currentThinkingContent: '',
        thinkingOpen: false,
        currentStreamToolUse: [],
        thinkingStartTime: null,
        ...endAllWaits(state, performance.now()),
        pendingMidTurn: [],
        messages: withPendingNotes(
          message ? [...state.messages, message] : state.messages,
          state.pendingMidTurn,
        ),
      };
    });
  },

  flushStreamSegment: (message: ChatMessage) => {
    // Same single-update discipline as finishStream: append the segment and
    // clear the live accumulators in one set() so no render frame shows the
    // text twice (once committed, once still in the streaming bubble).
    // `isStreaming` stays true — the turn is still running, this only closes
    // one segment of it. The thinking clock restarts with the new segment so
    // its live timer reads the wait since the card, not since the top of a
    // turn whose earlier thinking is already committed above.
    set((state) => ({
      messages: [...state.messages, message],
      currentStreamContent: '',
      currentThinkingContent: '',
      thinkingOpen: false,
      currentStreamToolUse: [],
      thinkingStartTime: performance.now(),
      thinkingElapsedMs: 0,
    }));
  },

  queueMidTurnNote: (message: ChatMessage) => {
    set((state) => ({ pendingMidTurn: [...state.pendingMidTurn, message] }));
  },

  takeMidTurnNote: (text: string) => {
    const pending = get().pendingMidTurn;
    if (pending.length === 0) return undefined;
    const want = text.trim();
    const at = Math.max(0, pending.findIndex((m) => m.content.trim() === want));
    set({ pendingMidTurn: pending.filter((_, i) => i !== at) });
    return pending[at];
  },

  dropMidTurnNote: (message: ChatMessage) => {
    set((state) => ({
      pendingMidTurn: state.pendingMidTurn.filter((m) => m !== message),
      messages: state.messages.includes(message)
        ? state.messages.filter((m) => m !== message)
        : state.messages,
    }));
  },

  takePendingNotes: () => {
    const pending = get().pendingMidTurn;
    if (pending.length > 0) set({ pendingMidTurn: [] });
    return pending;
  },

  clearMessages: () => {
    set({
      messages: [],
      pendingMidTurn: [],
      skippedCards: [],
      currentStreamContent: '',
      currentThinkingContent: '',
      thinkingOpen: false,
      turnPhase: 'idle',
      isStreaming: false,
      forks: {},
    });
  },

  // ── Message versions ──

  setHistory: (messages: ChatMessage[], forks: ForksIndex, historyRev: number) => {
    set({ messages, forks, historyRev });
  },

  setVersionsBusy: (busy: boolean) => {
    set({ versionsBusy: busy });
  },

  // ── Approval queue ──

  /**
   * Show this approval, or queue it behind the one already on screen.
   *
   * ALWAYS one of the two — never a silent drop. Routing on session memory
   * (allow → execute, deny → refuse) belongs to the server, which applies it
   * before it ever asks; this used to re-check `sessionApprovals` and return
   * early for those modes, so a caller that skipped the check (or a category
   * whose mode changed in between) lost the approval with no card, no queue
   * entry and no trace. Showing a card the user did not strictly need is the
   * safe failure; dropping the only prompt to resume a paused turn is not.
   */
  enqueueApproval: (approval: PendingApproval) => {
    const { currentApproval } = get();
    if (!currentApproval) {
      set((state) => ({ currentApproval: approval, ...beginWait(state, 'approval', 'user', performance.now()) }));
    } else {
      set((state) => ({
        approvalQueue: [...state.approvalQueue, approval],
      }));
    }
  },

  showNextApproval: () => {
    const { approvalQueue } = get();
    if (approvalQueue.length > 0) {
      const [next, ...rest] = approvalQueue;
      set({ currentApproval: next, approvalQueue: rest });
    } else {
      set((state) => ({ currentApproval: null, ...endWait(state, 'approval', performance.now()) }));
    }
  },

  clearCurrentApproval: () => {
    set((state) => ({ currentApproval: null, ...endWait(state, 'approval', performance.now()) }));
  },

  dropApprovals: () => {
    set((state) => ({
      currentApproval: null,
      approvalQueue: [],
      ...endWait(state, 'approval', performance.now()),
    }));
  },

  addSkippedCards: (ids: readonly string[]) => {
    set((state) => ({ skippedCards: [...state.skippedCards, ...ids.filter((id) => !state.skippedCards.includes(id))] }));
  },

  clearSkippedCards: (ids: readonly string[]) => {
    set((state) => ({ skippedCards: state.skippedCards.filter((id) => !ids.includes(id)) }));
  },

  setSessionApproval: (category: ApprovalCategory, mode: SessionApprovalMode) => {
    set((state) => ({
      sessionApprovals: { ...state.sessionApprovals, [category]: mode },
    }));
  },

  resetSessionApprovals: () => {
    set({ sessionApprovals: { ...DEFAULT_SESSION_APPROVALS } });
  },

  // ── Auto-mode circuit breaker ──

  setAutoModeBreaker: (breaker: AutoModeBreaker) => {
    set({ autoModeBreaker: breaker });
  },

  clearAutoModeBreaker: () => {
    set({ autoModeBreaker: null });
  },

  // ── Code checks offer ──

  setCodeChecksOffer: (offer: CodeChecksOffer | null) => {
    set({ codeChecksOffer: offer });
  },

  // ── Thinking/usage ──

  setThinkingOpen: (open: boolean) => {
    set({ thinkingOpen: open });
  },

  setStreamStatus: (status: string | null) => {
    set({ streamStatus: status });
  },

  setThinkingStart: () => {
    set({ thinkingStartTime: performance.now() });
  },

  setThinkingStop: () => {
    const { thinkingStartTime, waitSpans } = get();
    if (thinkingStartTime) {
      set({ thinkingElapsedMs: activeMs(thinkingStartTime, performance.now(), waitSpans) });
    }
  },

  setUsage: (input, output, cost, contextUsed, contextMax, cacheRead) => {
    // Usage frames carry running totals for the CURRENT turn, and every stream
    // start resets the per-turn fields (see startTurn), so the growth since
    // the last frame is what the session totals accrue. Clamped at 0: a turn
    // that ends and restarts (approval resume, retry) begins its own count
    // again, and that must never subtract from the session.
    const prev = get();
    const dIn = Math.max(0, input - prev.inputTokens);
    const dOut = Math.max(0, output - prev.outputTokens);
    const dCost = cost !== undefined ? Math.max(0, cost - prev.estimatedCost) : 0;
    const dRead = cacheRead !== undefined ? Math.max(0, cacheRead - (prev.cacheReadTokens ?? 0)) : 0;
    set({
      inputTokens: input,
      outputTokens: output,
      sessionInputTokens: prev.sessionInputTokens + dIn,
      sessionOutputTokens: prev.sessionOutputTokens + dOut,
      sessionCost: prev.sessionCost + dCost,
      ...(cost !== undefined ? { estimatedCost: cost } : {}),
      ...(cacheRead !== undefined
        ? {
            cacheReadTokens: cacheRead,
            sessionCacheReadTokens: (prev.sessionCacheReadTokens ?? 0) + dRead,
          }
        : {}),
      ...(contextUsed !== undefined ? { contextUsed } : {}),
      ...(contextMax !== undefined ? { contextMax } : {}),
    });
  },

  hydrateSessionUsage: (input, output, cost, marks, cacheRead) => {
    const prev = get();
    set({
      sessionInputTokens: Math.max(prev.sessionInputTokens, input),
      sessionOutputTokens: Math.max(prev.sessionOutputTokens, output),
      sessionCost: Math.max(prev.sessionCost, cost),
      ...(cacheRead !== undefined
        ? { sessionCacheReadTokens: Math.max(prev.sessionCacheReadTokens ?? 0, cacheRead) }
        : {}),
      ...(marks
        ? { sessionCostNote: marks.note, sessionEstimatedRounds: marks.estimatedRounds }
        : {}),
    });
  },

  setThinkingElapsed: (ms: number) => {
    set({ thinkingElapsedMs: ms });
  },

  // ── Tool tracking ──

  setLastTool: (name: string, output: string, isError: boolean) => {
    set({
      lastToolName: name,
      lastToolOutput: output,
      ...(isError ? { lastToolError: output } : {}),
    });
  },

  // ── SSE diagnostics ──

  incrementSseCount: () => {
    set((state) => ({ sseEventCount: state.sseEventCount + 1 }));
  },
  };
});
