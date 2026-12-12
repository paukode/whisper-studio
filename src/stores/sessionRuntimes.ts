/**
 * Session runtime registry — the core of parallel sessions.
 *
 * Each live session owns a RuntimeEntry: its own chat store, its own
 * transcription store, its own cron EventSource, its own in-flight chat
 * AbortController, and self-saving subscriptions. The UI binds to the
 * ACTIVE session's stores through the wrapper hooks below and simply
 * re-points on switch; streams and recordings bind to their OWNING
 * session's stores at start time and never notice switches at all.
 *
 * Nothing is cleared on switch. Background sessions keep streaming,
 * keep receiving cron events, and keep saving themselves. The registry
 * is soft-capped: beyond MAX_LIVE_RUNTIMES, idle hydrated sessions are
 * evicted LRU (never the current one, never one that is busy (streaming,
 * running an approved action, or mid-approval), recording, or has an
 * unflushed save).
 */
import { SocketEventSource } from '@/api/streamSocket';
import { create, useStore } from 'zustand';
import type { StoreApi } from 'zustand/vanilla';
import { createChatStore, type ChatState } from './chatStore';
import { createTranscriptionStore, type TranscriptionState } from './transcriptionStore';
import { applyStoredRows, reloadHistory, useSessionStore } from './sessionStore';
import { forgetRecovery, markChannelDown, recoverOnReconnect } from './reconnectRecovery';
import { useRecordingStore } from './recordingStore';
import { useCronUnreadStore } from './cronUnreadStore';
import { agentApprovalFromWire, useAgentApprovalStore } from './agentApprovalStore';
import type { AgentApprovalWire } from '@/api/approval';
import type {
  ChatMessage,
  CronEventPayload,
  SessionMessagePayload,
  TaskReportPayload,
  TeamProgressEvent, AgentReportPayload, AgentAnswerPayload } from '@/types/chat';
import type { TaskEventPayload } from '@/types/backgroundTasks';
import type { AgentProgressEvent } from './agentFeedStore';

/** Backs `currentSessionId === null` (welcome screen, pre-first-session).
 *  Never saved, never evicted, never event-sourced. */
export const DRAFT_SESSION = '__draft__';

/** How many idle session runtimes stay in memory. It does not limit how
 *  many sessions run (MAX_ACTIVE_SESSIONS in useChatStream.ts does): the cap
 *  is soft, busy sessions are never evicted, so the registry may exceed it
 *  until they go idle. */
export const MAX_LIVE_RUNTIMES = 3;

export interface RuntimeEntry {
  chat: StoreApi<ChatState>;
  transcription: StoreApi<TranscriptionState>;
  /** In-flight /api/chat stream for this session, if any. */
  abort: AbortController | null;
  unsubs: Array<() => void>;
  lastUsed: number;
  /** Whether the stores hold the server's copy of this session. */
  hydrated: boolean;
  /** Dedupes concurrent hydration (double-switch races). */
  hydrating: Promise<void> | null;
}

const runtimes = new Map<string, RuntimeEntry>();

/** Reactive index of live (non-draft) runtime ids, so React surfaces
 *  (sidebar badges, persistence loops) re-render as the set changes. */
export const useRuntimeIndex = create<{ liveIds: string[] }>(() => ({ liveIds: [] }));

function syncIndex(): void {
  useRuntimeIndex.setState({
    liveIds: [...runtimes.keys()].filter((k) => k !== DRAFT_SESSION),
  });
}

export function getRuntime(sessionId: string | null): RuntimeEntry {
  const key = sessionId ?? DRAFT_SESSION;
  let entry = runtimes.get(key);
  if (!entry) {
    entry = {
      chat: createChatStore(),
      transcription: createTranscriptionStore(),
      abort: null,
      unsubs: [],
      lastUsed: Date.now(),
      hydrated: key === DRAFT_SESSION,
      hydrating: null,
    };
    runtimes.set(key, entry);
    if (key !== DRAFT_SESSION) {
      attachRuntimeSubscriptions(key, entry);
      openEventChannel();
      syncIndex();
    }
  }
  return entry;
}

export const getChatStore = (sessionId: string | null): StoreApi<ChatState> =>
  getRuntime(sessionId).chat;

export const getTranscriptionStore = (sessionId: string | null): StoreApi<TranscriptionState> =>
  getRuntime(sessionId).transcription;

// ── Active-session bindings ────────────────────────────────────────────
// Hooks re-subscribe when currentSessionId changes (useStore is built on
// useSyncExternalStore: a new store identity swaps subscription and
// snapshot in one commit). The imperative getters resolve the active
// session AT CALL TIME — correct for user-event handlers, and exactly
// wrong for stream pipelines, which must bind getChatStore(sid) once at
// send time instead.

export function useActiveChatStore<T>(selector: (s: ChatState) => T): T {
  const sid = useSessionStore((s) => s.currentSessionId);
  return useStore(getChatStore(sid), selector);
}

export const getActiveChatStore = (): StoreApi<ChatState> =>
  getChatStore(useSessionStore.getState().currentSessionId);

export function useActiveTranscriptionStore<T>(selector: (s: TranscriptionState) => T): T {
  const sid = useSessionStore((s) => s.currentSessionId);
  return useStore(getTranscriptionStore(sid), selector);
}

export const getActiveTranscriptionStore = (): StoreApi<TranscriptionState> =>
  getTranscriptionStore(useSessionStore.getState().currentSessionId);

// ── Activity ───────────────────────────────────────────────────────────

export type SessionActivity = 'streaming' | 'approval' | 'recording' | null;

/** Reactive activity state for one session row (sidebar badges). */
export function useSessionActivity(sessionId: string): SessionActivity {
  // liveIds + recordingSessionId changes re-render the row; the chat
  // store of a live session is subscribed directly when present.
  const live = useRuntimeIndex((s) => s.liveIds.includes(sessionId));
  const recording = useRecordingStore((s) => s.recordingSessionId === sessionId);
  const entry = live ? runtimes.get(sessionId) : undefined;
  const draft = getRuntime(DRAFT_SESSION); // stable fallback store, always idle
  const chatActivity = useStore(
    (entry ?? draft).chat,
    (s) => (s.currentApproval !== null ? 'approval' : s.isStreaming ? 'streaming' : null),
  );
  // A background agent of this chat waits on a card: shown whether or not
  // the chat is open here.
  const agentAsks = useAgentApprovalStore((s) => s.cards.some((c) => c.sessionId === sessionId));
  if (recording) return 'recording';
  if (agentAsks) return 'approval';
  if (!live) return null;
  return chatActivity as SessionActivity;
}

/** Approved actions still executing, counted per session. While one runs its
 *  leg holds the stream, but Stop lets go of the stream and the action keeps
 *  running: its outcome still has to be written into this session. */
const runningApprovedActions = new Map<string, number>();

/** Count an approved action as running in this session until the returned
 *  release is called (once; later calls do nothing). */
export function holdForApprovedAction(sessionId: string): () => void {
  runningApprovedActions.set(sessionId, (runningApprovedActions.get(sessionId) ?? 0) + 1);
  let released = false;
  return () => {
    if (released) return;
    released = true;
    const left = (runningApprovedActions.get(sessionId) ?? 1) - 1;
    if (left > 0) runningApprovedActions.set(sessionId, left);
    else runningApprovedActions.delete(sessionId);
  };
}

/** A session's chat is BUSY while a turn streams in it, while an approved
 *  action it started is still executing (also after Stop), or while an
 *  approval card waits on the user. One predicate for both the parallel ceiling and eviction, so a session
 *  that still has an answer to deliver is never treated as idle. */
function isChatBusy(sid: string, chat: ChatState): boolean {
  return (
    chat.isStreaming
    || runningApprovedActions.has(sid)
    || chat.currentApproval !== null
    || chat.approvalQueue.length > 0
  );
}

/** Whether this session's chat is busy (see isChatBusy); false for a session
 *  with no runtime. */
export function isSessionBusy(sessionId: string): boolean {
  const entry = runtimes.get(sessionId);
  return !!entry && isChatBusy(sessionId, entry.chat.getState());
}

/** Whether this session has a runtime holding the server's copy of it. */
export function hasHydratedRuntime(sessionId: string): boolean {
  return runtimes.get(sessionId)?.hydrated === true;
}

/** The load of this session's server copy still in flight (switchSession),
 *  or null when none runs. Creates no runtime. */
export function sessionHydration(sessionId: string): Promise<void> | null {
  return runtimes.get(sessionId)?.hydrating ?? null;
}

/** ACTIVE = a busy chat (see isChatBusy) or owning the recording. The user's
 *  3-session ceiling counts these; viewing idle sessions is never capped. */
export function countActiveSessions(excluding?: string): number {
  const recOwner = useRecordingStore.getState().recordingSessionId;
  let count = 0;
  for (const [sid, entry] of runtimes) {
    if (sid === DRAFT_SESSION || sid === excluding) continue;
    if (isChatBusy(sid, entry.chat.getState()) || sid === recOwner) count++;
  }
  return count;
}

// ── Self-saving subscriptions ──────────────────────────────────────────
// These replace the old AppShell singleton subscriptions: every runtime
// saves itself on change, foreground or background, so nothing is lost
// when the user switches away mid-anything.

function attachRuntimeSubscriptions(sid: string, entry: RuntimeEntry): void {
  let wasStreaming = entry.chat.getState().isStreaming;
  let prevMsgCount = entry.chat.getState().messages.length;
  entry.unsubs.push(
    entry.chat.subscribe((s) => {
      // Stream end → full sync (counts, sort, debounced save).
      if (wasStreaming && !s.isStreaming && s.messages.length > 0) {
        setTimeout(() => {
          if (!runtimes.has(sid)) return; // evicted/deleted meanwhile
          useSessionStore.getState().syncChatHistory(sid, entry.chat.getState().messages);
        }, 200);
      }
      // Stream end: a finished background command may be waiting for this
      // session to go idle, or for any session to free an active slot.
      if (wasStreaming && !s.isStreaming) {
        void import('@/hooks/chatStream/backgroundWake').then((m) => m.flushPendingWakes());
      }
      wasStreaming = s.isStreaming;
      // Any message-count change (user question lands immediately, cron
      // events, edits/deletes) → background save soon after.
      if (s.messages.length !== prevMsgCount) {
        prevMsgCount = s.messages.length;
        useSessionStore.getState().debouncedSave(sid);
      }
    }),
  );

  let prevSegLen = entry.transcription.getState().segments.length;
  let prevSpeakers = entry.transcription.getState().speakerNames;
  entry.unsubs.push(
    entry.transcription.subscribe((s) => {
      if (s.segments.length !== prevSegLen || s.speakerNames !== prevSpeakers) {
        prevSegLen = s.segments.length;
        prevSpeakers = s.speakerNames;
        useSessionStore.getState().debouncedSave(sid);
      }
    }),
  );
}

// ── Per-session cron/notification SSE ──────────────────────────────────
// A background live session receives its cron events too, not just the active
// one: non-destructive session switching does not replay them.

/** The app's single multiplexed SSE channel, open for the app's lifetime. It
 *  carries every session's out-of-band events plus the app-wide ones (the MCP
 *  server list changing). One connection, not one per session: browsers cap
 *  concurrent connections per origin (~6 on HTTP/1.1), and a stream per
 *  session plus the chat stream exhausted that budget, so a file upload or a
 *  second session's first request sat queued in the browser until a running
 *  turn released its socket. A session frame carries its `session_id` and is
 *  routed to that session's runtime here, and dropped when the session has no
 *  live runtime (its rows are durable and replay on the next hydrate). */
let sharedEvents: SocketEventSource | null = null;

/** One frame off the multiplexed channel. `session_id` says which session it
 *  belongs to (empty for an app-wide frame); exactly one payload key is set. */
interface SessionEventFrame {
  session_id?: string;
  /** The id of the chat row the server stored for this event
   *  (server/tasks/events.py): the client's copy of the row takes it, so both
   *  hold the same id. */
  row_id?: string;
  mcp_changed?: { revision: number };
  workspace_changed?: { root: string; dirs: string[] | null; files: string[] | null };
  cron_event?: CronEventPayload;
  task_event?: TaskEventPayload;
  agent_progress?: AgentProgressEvent;
  agent_report?: AgentReportPayload;
  agent_answer?: AgentAnswerPayload;
  session_message?: SessionMessagePayload;
  /** The whole compact_summary row a long turn left behind it
   *  (server/chat/turn_end_compaction.py), and the history_rev of the chat
   *  it was stored in. */
  compact_summary?: { row?: ChatMessage; history_rev?: number | null };
  task_report?: TaskReportPayload;
  task_wake?: { task_ids: string[]; read_task_ids?: string[] };
  terminal_show?: { terminal_id: string; cwd: string; opened: boolean };
  team_progress?: TeamProgressEvent;
  agent_approval?: AgentApprovalWire;
  agent_approval_closed?: { card_id: string; agent_id: string; reason: 'answered' | 'stopped' | 'reset' };
  /** A versions operation changed the session's chat history
   *  (server/infrastructure/session_versions_routes.py). */
  versions_changed?: { history_rev: number };
}

/** Open the app's event channel if it is not open. AppShell opens it at
 *  startup; recycling and a new session runtime reopen one that died. */
export function openEventChannel(): void {
  if (sharedEvents || typeof EventSource === 'undefined') return; // vitest/jsdom
  const es = new SocketEventSource('/api/sessions/events');
  // Every (re)connect reloads the MCP list and the header's task list: a
  // change made while the channel was down, or before it first opened, has
  // no event left to deliver, and a task that started before this window
  // did only exists as a registry row.
  es.onopen = () => {
    void import('./mcpStore').then(({ useMcpStore }) => useMcpStore.getState().refresh());
    void import('./backgroundTaskStore').then(({ useBackgroundTaskStore }) =>
      useBackgroundTaskStore.getState().hydrate(),
    );
    void useAgentApprovalStore.getState().hydrate();
    // Rows the server sent while the channel was down (a turn-end summary,
    // reports, session messages): each open chat loads its history again,
    // and a fresh send waits for that (./reconnectRecovery). A chat still
    // loading gets them with its history.
    recoverOnReconnect(hydratedSessionIds());
  };
  es.onmessage = (event) => {
    if (!event.data) return;
    let parsed: SessionEventFrame | null = null;
    try {
      parsed = JSON.parse(event.data) as SessionEventFrame;
    } catch {
      return; // heartbeats / malformed frames
    }
    if (parsed?.workspace_changed) {
      // The connected folder changed on disk (server/workspace/watcher.py).
      // Delivered as the event the AI-write flows and the header button
      // already dispatch, with the folders and files it names in the detail
      // so the tree, the open tabs and the git panel narrow their work. The
      // root says which folder changed: the open tabs re-read nothing for a
      // folder that is no longer connected.
      const { root, dirs, files } = parsed.workspace_changed;
      window.dispatchEvent(new CustomEvent('whisper-workspace-refresh', { detail: { root, dirs, files } }));
      return;
    }
    if (parsed?.mcp_changed) {
      const { revision } = parsed.mcp_changed;
      void import('./mcpStore').then(({ useMcpStore }) => useMcpStore.getState().applyChange(revision));
      return;
    }
    if (parsed?.terminal_show) {
      // App-wide: the assistant runs a command in a visible terminal, so the
      // panel opens on that terminal's tab (server/terminal.py).
      const { terminal_id, cwd } = parsed.terminal_show;
      if (terminal_id) {
        void import('./uiStore').then(({ useUIStore }) =>
          useUIStore.getState().showTerminal(terminal_id, cwd ?? ''),
        );
      }
      return;
    }
    if (parsed?.agent_approval) {
      // A background agent's card (stores/agentApprovalStore). App-wide: a
      // card for a chat that is not open shows when it opens.
      useAgentApprovalStore.getState().add(agentApprovalFromWire(parsed.agent_approval));
      return;
    }
    if (parsed?.agent_approval_closed) {
      useAgentApprovalStore.getState().remove(parsed.agent_approval_closed.card_id);
      return;
    }
    if (parsed?.task_event) {
      // The header's task list is global: a row starts or ends whether or
      // not its session is open here, and a task with no session arrives
      // on the app-wide channel.
      const payload = parsed.task_event;
      const owner = parsed.session_id ?? '';
      void import('./backgroundTaskStore').then(({ useBackgroundTaskStore }) => {
        useBackgroundTaskStore.getState().applyEvent(owner, payload);
      });
      return;
    }
    if (parsed?.agent_progress) {
      // The agent pane follows the runs it has open, whichever channel they
      // publish on; a run nobody opened is ignored there. The chat's own
      // stream folds the same events into the turn's agent rows.
      const ev = parsed.agent_progress;
      void import('./agentFeedStore').then(({ useAgentFeedStore }) => {
        useAgentFeedStore.getState().applyLive(ev);
      });
      return;
    }
    const sid = parsed?.session_id ?? '';
    const entry = sid ? runtimes.get(sid) : undefined;
    // The stored row's id, for the rows built from this frame below.
    const rowId = parsed?.row_id ? { id: parsed.row_id } : {};
    // No runtime means this session was never open (or was evicted); the
    // events are durable in chat_history and replay on the next hydrate.
    if (!entry) return;
    // The rows below are stored by the server before it sends the frame:
    // adding one leaves this window nothing to save (applyStoredRows).
    const addStored = (message: ChatMessage) =>
      applyStoredRows(sid, () => entry.chat.getState().addMessage(message));

    if (parsed?.versions_changed) {
      // Another window cut or switched this chat: this window's copy is
      // old. The window that ran the operation has the answer already.
      const rev = parsed.versions_changed.history_rev;
      if (typeof rev === 'number' && rev > entry.chat.getState().historyRev) {
        reloadHistory(sid).catch((err) => console.warn('Failed to reload the chat history:', err));
      }
      return;
    }
    if (parsed?.team_progress) {
      // Live cron-run frames (agent_id "cron:<run_id>") arrive on this
      // long-lived stream; fold them with the exact logic the chat SSE uses
      // so a running cron job renders as a live agent card.
      entry.chat.getState().foldTeamEvent(parsed.team_progress);
      return;
    }
    if (parsed?.agent_answer) {
      // The wake turn's answer to the reports above: shown as an assistant
      // bubble, kept as a backend-owned row so the next save keeps it.
      const payload = parsed.agent_answer;
      addStored({
        ...rowId,
        role: 'agent_answer',
        content: '',
        timestamp: payload.timestamp ?? new Date().toISOString(),
        agentAnswer: payload,
      });
      return;
    }
    if (parsed?.agent_report) {
      // Reports that arrived with no live turn to carry them (a cancelled
      // team, a background or resumed agent). A backend-owned row the
      // backend relabels for the model.
      const payload = parsed.agent_report;
      addStored({
        ...rowId,
        role: 'agent_report',
        content: '',
        timestamp: payload.timestamp ?? new Date().toISOString(),
        agentReport: payload,
      });
      return;
    }
    if (parsed?.task_report) {
      // A background command this session started finished
      // (server/tasks/wake.py). A backend-owned row the backend relabels
      // for the model.
      const payload = parsed.task_report;
      addStored({
        ...rowId,
        role: 'task_report',
        content: '',
        timestamp: payload.timestamp ?? new Date().toISOString(),
        taskReport: payload,
      });
      return;
    }
    if (parsed?.compact_summary) {
      // A long turn was summarized in the background after it ended. The
      // row is the note that it happened, and it stands in for every row
      // above it, so it goes at its place, not at the end: the user may
      // have sent the next message while the summary ran. A window that
      // holds another revision of the chat (an edit, a delete, a switch or a
      // Clear came between) does not add it: the stored chat decides, and
      // the next load brings the row if the chat still has it.
      const { row, history_rev: rev } = parsed.compact_summary;
      const chat = entry.chat.getState();
      if (row?.role === 'compact_summary' && row.timestamp && rev === chat.historyRev) {
        applyStoredRows(sid, () => chat.placeCompactSummary(row));
      }
      return;
    }
    if (parsed?.task_wake) {
      // No turn was running to read those results: start one here, now or
      // as soon as this session is free (./backgroundWake). A result the
      // running turn has read since needs no turn.
      const ids = parsed.task_wake.task_ids ?? [];
      const read = parsed.task_wake.read_task_ids ?? [];
      void import('@/hooks/chatStream/backgroundWake').then((m) => {
        if (read.length) m.dropWakes(sid, read);
        if (ids.length) m.requestWake(sid, ids);
      });
      return;
    }
    if (parsed?.cron_event) {
      const payload = parsed.cron_event;
      const msg: ChatMessage = {
        ...rowId,
        role: 'cron_event',
        content: '',
        timestamp: payload.timestamp ?? new Date().toISOString(),
        cronEvent: payload,
      };
      addStored(msg);

      // A firing in a background session raises an unread badge on its
      // sidebar row (the poll in useCronUnreadSync is the authoritative
      // backstop; this makes the badge appear instantly).
      if (payload.event_type === 'cron_fired') {
        const activeSid = useSessionStore.getState().currentSessionId;
        if (sid !== activeSid) {
          useCronUnreadStore.getState().bumpLive({
            run_id: payload.run_id ?? payload.timestamp ?? `${sid}-${Date.now()}`,
            job_id: payload.cron_id,
            job_name: payload.cron_name,
            session_id: sid,
            status: payload.status ?? 'ok',
            started_at: payload.timestamp ?? new Date().toISOString(),
          });
        }
      }
      return;
    }
    if (parsed?.session_message) {
      const payload = parsed.session_message;
      const msg: ChatMessage = {
        ...rowId,
        role: 'session_message',
        content: '',
        timestamp: payload.timestamp ?? new Date().toISOString(),
        sessionMessage: payload,
      };
      addStored(msg);
    }
  };
  // The stream reconnects on transient errors, as EventSource does. Missed
  // events are durable in chat_history: each open chat needs a recovery now,
  // which runs on the next open (./reconnectRecovery). On a hard CLOSED (the server refused it) drop our reference so the stream is
  // recreated on the next recycle.
  es.onerror = () => {
    if (sharedEvents === es) markChannelDown(hydratedSessionIds());
    if (es.readyState === SocketEventSource.CLOSED && sharedEvents === es) {
      sharedEvents = null;
    }
  };
  sharedEvents = es;
}

/** The chats open in this window whose history has loaded. */
function hydratedSessionIds(): string[] {
  return [...runtimes].filter(([sid, entry]) => sid !== DRAFT_SESSION && entry.hydrated).map(([sid]) => sid);
}

function closeSharedEventStream(): void {
  if (!sharedEvents) return;
  markChannelDown(hydratedSessionIds());
  try { sharedEvents.close(); } catch { /* already closed */ }
  sharedEvents = null;
}

/** Close and reopen stale event streams. After a laptop wake, tab refocus, or
 *  network restore, a stream can be left half-open, delivering no events.
 *  `force`
 *  recycles every stream (used on `online`, which means we were definitely
 *  offline); otherwise only non-OPEN streams are recycled so a routine tab
 *  refocus doesn't churn healthy connections. */
function recycleEventStreams(force: boolean): void {
  const es = sharedEvents;
  if (!force && es && es.readyState === SocketEventSource.OPEN) return;
  closeSharedEventStream();
  openEventChannel();
}

if (typeof window !== 'undefined') {
  window.addEventListener('online', () => recycleEventStreams(true));
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') recycleEventStreams(false);
  });
}

// ── Teardown + eviction ────────────────────────────────────────────────

/** Remove a runtime (session deleted, or evicted after a flush-save).
 *  Aborts any in-flight stream; the app's event channel stays open. */
export function dropRuntime(sessionId: string): void {
  const entry = runtimes.get(sessionId);
  if (!entry) return;
  entry.abort?.abort();
  for (const unsub of entry.unsubs) unsub();
  runtimes.delete(sessionId);
  forgetRecovery(sessionId);
  syncIndex();
}

function isEvictable(sid: string, entry: RuntimeEntry): boolean {
  if (sid === DRAFT_SESSION) return false;
  if (sid === useSessionStore.getState().currentSessionId) return false;
  if (sid === useRecordingStore.getState().recordingSessionId) return false;
  if (isChatBusy(sid, entry.chat.getState())) return false;
  return entry.hydrated && entry.hydrating === null;
}

/** LRU-evict idle runtimes beyond the cap. Flushes a save first so the
 *  evicted session's latest state is durable before its stores go away. */
export function maybeEvictIdle(): void {
  const live = [...runtimes.entries()].filter(([k]) => k !== DRAFT_SESSION);
  if (live.length <= MAX_LIVE_RUNTIMES) return;
  const candidates = live
    .filter(([sid, entry]) => isEvictable(sid, entry))
    .sort((a, b) => a[1].lastUsed - b[1].lastUsed);
  let excess = live.length - MAX_LIVE_RUNTIMES;
  for (const [sid] of candidates) {
    if (excess <= 0) break;
    useSessionStore.getState().saveSession(sid);
    dropRuntime(sid);
    useSessionStore.getState().dropLiveSession(sid);
    excess--;
  }
}
