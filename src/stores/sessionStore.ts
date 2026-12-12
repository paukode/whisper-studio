import { hashKey } from '@tanstack/react-query';
import { create } from 'zustand';
import { persist, createJSONStorage } from 'zustand/middleware';
import type { ModelSettings, Session, TranscriptSegment } from '@/types/session';
import type { ChatMessage } from '@/types/chat';
import * as sessionsApi from '@/api/sessions';
import { SessionListResponseSchema } from '@/types/schemas';
import {
  DRAFT_SESSION,
  dropRuntime,
  getChatStore,
  getRuntime,
  getTranscriptionStore,
  maybeEvictIdle,
} from './sessionRuntimes';
import { persistedSegments } from './transcriptionStore';
import { useRecordingStore } from './recordingStore';
import { useWorkspaceStore } from './workspaceStore';
import { useUIStore } from './uiStore';
import { useComposerAttachmentsStore } from './composerAttachmentsStore';
import { useComposerDraftStore } from '@/stores/composerDraftStore';
import { useCronUnreadStore } from './cronUnreadStore';
import { refreshSessionUsage } from './sessionUsage';
import { toError } from '@/utils/toError';
import { newestMessageAt } from '@/utils/sessionDates';
import { followSessionFolder, showSessionFolder } from '@/services/workspaceConnection';
import { useHiddenFoldersStore } from './hiddenFoldersStore';
import {
  cleanModelSettings,
  dropPendingModelSettings,
  latestPickRecord,
  noteWelcomeBecame,
  notePendingModelSettings,
  takePendingModelSettings,
} from './modelSettingsResolve';

/** Sessions whose save failure is already in the notification bell. A lasting
 *  failure is retried every 30 s; only the first one of a run is persisted,
 *  and a successful save clears the id so a later failure is reported again. */
const reportedSaveFailures = new Set<string>();

/** Say that a session could not be stored. One toast per session (keyed),
 *  so the 30 s retries of a lasting failure collapse into a counter instead
 *  of a stack; the session stays unsaved and the next save tries again. */
function reportSaveFailure(id: string, what: 'create' | 'save', err: unknown): void {
  console.warn(`Failed to ${what} session:`, err);
  const firstReport = !reportedSaveFailures.has(id);
  reportedSaveFailures.add(id);
  useUIStore.getState().addToast({
    type: 'error',
    key: `session-save-${id}`,
    persist: firstReport,
    message: `Could not ${what} this session, so recent changes are not stored yet: ${toError(err).message}`,
  });
}


/** Deleting a session that owns the live recording must stop the engine
 *  first (websocket, mic worklet, watchdog), or it would keep streaming
 *  audio for a session that no longer exists. Lazy import avoids a
 *  store ↔ service module cycle at init time. */
async function stopRecordingIfOwner(sessionId: string): Promise<void> {
  if (useRecordingStore.getState().recordingSessionId !== sessionId) return;
  const { recordingController } = await import('@/services/recordingController');
  recordingController.stop();
}

/** Summary returned by GET /api/sessions (list) */
interface SessionSummary {
  id: string;
  title: string;
  date: string;
  segmentCount: number;
  chatCount: number;
  /** The folder the session belongs to and works in ('' for none). */
  workspacePath: string;
  /** The folder is no longer on disk. */
  folderMissing?: boolean;
  pinned: boolean;
  archived: boolean;
  /** When the session was made; never changes. */
  createdAt?: string;
  /** The newest user or assistant message ('' for none). Only a message
   *  moves it (utils/sessionDates). */
  lastMessageAt?: string;
}

export interface SessionState {
  sessions: SessionSummary[];
  currentSessionId: string | null;
  /** Metadata for every session with a live runtime (parallel sessions).
   *  Replaces the old single `currentSession` — per-session saves need
   *  per-session metadata (createdAt, customTitle, …). */
  liveSessions: Record<string, Session>;

  /* Actions */
  loadSessions: () => Promise<void>;
  /** Start a session in ``folder`` ('' for no folder). With no argument the
   *  session starts in the folder the workspace panel shows. The session
   *  stores `modelSettings` (default: the latest pick, full record). */
  createSession: (folder?: string, modelSettings?: ModelSettings) => string;
  switchSession: (id: string) => Promise<void>;
  /** Move a session to ``folder`` ('' for no folder) with all of its files. */
  moveSession: (id: string, folder: string) => Promise<void>;
  deleteSession: (id: string) => Promise<void>;
  bulkDeleteSessions: (ids: string[]) => Promise<void>;
  /** Sidebar multi-select 'Export': zip many sessions' portable JSONL
   *  exports into one download. */
  bulkExportSessions: (ids: string[]) => Promise<void>;
  setSessionFlags: (id: string, flags: { pinned?: boolean; archived?: boolean }) => void;
  branchSession: (id: string) => Promise<void>;
  /** Create a brand-new session from an exported JSONL file (see
   *  exportSessionUrl/branchSession — same idea, but the source is a
   *  user-picked file instead of an existing session id). */
  importSession: (file: File) => Promise<void>;
  /** Same as importSession, but for many files (or a bulk-export .zip) at
   *  once, picked together from the sidebar's Import file input. */
  importSessions: (files: File[]) => Promise<void>;
  updateSessionTitle: (id: string, title: string, custom: boolean) => void;
  /** Persist one session's full state (chat + transcript from its own
   *  runtime stores). Returns the underlying update promise so callers
   *  that need durability (e.g. branchSession) can await the flush;
   *  fire-and-forget callers may ignore it. Resolves to nothing when there
   *  is nothing to send: no live metadata, or isSaved. */
  saveSession: (id: string) => Promise<{ ok: boolean }> | void;
  /** Whether the server already holds this session as its stores hold it
   *  now: nothing changed since the copy it served on load, created, or
   *  last acknowledged. saveSession then sends nothing, whichever path calls
   *  it, and the unload beacon skips the session too. */
  isSaved: (id: string) => boolean;
  debouncedSave: (id: string) => void;
  syncChatHistory: (id: string, messages: ChatMessage[]) => void;
  /** A stream started in this session: note the folder connected now, so
   *  the stream's end copies it to the row only if it stayed connected. */
  dropLiveSession: (id: string) => void;
  clearChat: (id: string) => void;
}

/** Per-session debounce timers — A's pending save must not be cancelled
 *  by B's keystroke. */
const saveTimeouts = new Map<string, ReturnType<typeof setTimeout>>();

/** The store objects one save of a session is built from. Every store
 *  updates immutably, so the same objects mean the same content. */
interface SaveSources {
  live: Session;
  messages: ChatMessage[];
  historyRev: number;
  segments: TranscriptSegment[];
  speakerNames: Record<string, string>;
}

/** Per session, the sources of the copy the server holds: what it served on
 *  load, what it created, or what the last save it acknowledged sent. Only
 *  a success counts, so a failed or out-of-order save is sent again by the
 *  next 30s tick. A chat-only reload or a stale save acknowledges only
 *  part of a session. Dropped with the live session on eviction. */
// A stale PUT leaves the previous chat as a merge base, not proof that
// this window is saved. A failed recovery read must not suppress a retry.
interface ServerCopy extends Partial<SaveSources> {
  staleChat?: boolean;
  // A stale PUT has no per-row acknowledgement for an insert. These rows
  // are possible merge bases only if a GET actually returns their contents.
  submittedInserts?: ChatMessage[];
}
const serverCopies = new Map<string, ServerCopy>();

function unconfirmedInserts(sent: ChatMessage[] | undefined, stored: ChatMessage[] | undefined) {
  if (!sent?.length || sent === stored) return undefined;
  const known = new Set(stored?.map((row) => row.id));
  const inserts = sent.filter((row) => row.id && !known.has(row.id)
    && (row.role === 'user' || row.role === 'assistant'));
  return inserts.length ? inserts : undefined;
}

/** Only the latest outstanding read of a session can replace its history. */
const historyReads = new Map<string, symbol>();

/** A PUT acknowledges the row it sent, not the row on screen when it
 *  finishes. Keep that immutable snapshot with its new stored version until
 *  a history read incorporates it. */
const savedRows = new Map<string, Map<string, { row: ChatMessage; rev: number }>>();

/** The rows as a save sends them: each with the version this window knows
 *  the server to hold of it. The same array when no row needs another
 *  `rev` than its own. */
function rowsWithSavedRevs(id: string, messages: ChatMessage[]): ChatMessage[] {
  const saved = savedRows.get(id);
  if (!saved?.size) return messages;
  let changed = false;
  const rows = messages.map((row) => {
    const rev = row.id ? saved.get(row.id)?.rev : undefined;
    if (rev === undefined || rev <= (row.rev ?? 0)) return row;
    changed = true;
    return { ...row, rev };
  });
  return changed ? rows : messages;
}

/** Take the versions the answer to a save gave for its rows. A
 *  version is never replaced by a lower one: a load that came between the
 *  save and its answer has the newer one. */
function noteSavedRevs(id: string, sent: ChatMessage[], revs: Record<string, number>): void {
  const saved = savedRows.get(id) ?? new Map();
  for (const row of sent) {
    if (!row.id) continue;
    const rev = revs[row.id];
    if (rev > (saved.get(row.id)?.rev ?? 0)) saved.set(row.id, { row, rev });
  }
  if (saved.size) savedRows.set(id, saved);
}

/** Per session, the save whose answer has not come yet, and the one save
 *  that waits for it. A save waits for the answer of the save before it:
 *  that answer gives the new version of each row it changed, and a second
 *  change of the same row must go with that version (see noteSavedRevs). */
const savesInFlight = new Map<string, { promise: Promise<unknown>; sources: SaveSources }>();
const queuedSaves = new Map<string, Promise<{ ok: boolean }>>();

/** The folder the workspace panel has connected, or '' for none. */
function connectedFolder(): string {
  const { wsConnected, wsPath } = useUIStore.getState();
  return wsConnected ? wsPath : '';
}

/**
 * The user connected ``folder`` from the composer or the connect dialog. A
 * session works in its own folder, so the folder goes with a session: the
 * session in view moves there while it holds nothing yet, and otherwise a
 * new session starts in the folder. With no session in view, the next new
 * session starts there (createSession).
 */
export async function adoptConnectedFolder(folder: string): Promise<void> {
  const store = useSessionStore.getState();
  const id = store.currentSessionId;
  const summary = id ? store.sessions.find((s) => s.id === id) : undefined;
  if (!id || !summary || summary.workspacePath === folder) return;
  const empty =
    summary.chatCount === 0 &&
    summary.segmentCount === 0 &&
    getRuntime(id).chat.getState().messages.length === 0;
  if (empty) await store.moveSession(id, folder);
  else store.createSession(folder);
}

/**
 * Open workspace on a folder in the sessions pane: the workspace panel shows
 * the folder and opens if it was collapsed. The session in view stays when it
 * belongs to the folder; otherwise the folder's newest open session comes into
 * view, or a new session starts there when the folder has none.
 */
export function openFolder(folder: string): void {
  const store = useSessionStore.getState();
  useUIStore.getState().expandWorkspacePanel();
  if (sessionFolder(store.currentSessionId) !== folder) {
    const newest = store.sessions.find((s) => s.workspacePath === folder && !s.archived);
    if (newest) void store.switchSession(newest.id);
    else store.createSession(folder);
  }
  // Last, so it replaces the follow request of the switch or the new session.
  void showSessionFolder(folder);
}

/** The folder of a session ('' for none or an unknown session). */
export function sessionFolder(id: string | null): string {
  if (!id) return '';
  return useSessionStore.getState().sessions.find((s) => s.id === id)?.workspacePath ?? '';
}

function saveSources(id: string): SaveSources | null {
  const live = useSessionStore.getState().liveSessions[id];
  if (!live) return null;
  const { messages, historyRev } = getChatStore(id).getState();
  const { segments, speakerNames } = getTranscriptionStore(id).getState();
  return { live, messages, historyRev, segments, speakerNames };
}

function heldByServer(id: string, sources: SaveSources): boolean {
  const held = serverCopies.get(id);
  return !!held && !held.staleChat
    && held.live === sources.live
    && held.messages === sources.messages
    && held.historyRev === sources.historyRev
    && held.segments === sources.segments
    && held.speakerNames === sources.speakerNames;
}

function saveBody({ live, messages, historyRev, segments, speakerNames }: SaveSources): Session {
  return {
    ...live,
    // Each row goes with the version this window knows the server to hold
    // of it. The server takes a change of a stored row only with the row's
    // version, so a window with an old copy of a row (a question card
    // another window answered) does not write it over the stored one.
    chatHistory: rowsWithSavedRevs(live.id, messages),
    // The version count this chat history was built on. A save older than a
    // versions operation keeps its other fields, but the server keeps its
    // own chat history (server/infrastructure/sessions.py _upsert_session).
    historyRev,
    segments: persistedSegments(segments),
    speakerNames,
    // Stored only if this save changes the session: the server keeps the
    // old time for an identical save, such as a retry whose first attempt
    // landed but whose reply was lost.
    updatedAt: new Date().toISOString(),
  };
}

/** A full hydration includes the transcript and metadata as well as chat. */
export function noteServerHolds(id: string): void {
  historyReads.delete(id);
  savedRows.delete(id);
  const sources = saveSources(id);
  if (sources) serverCopies.set(id, sources);
}

/** A versions operation (including Clear) or a reload only returns history.
 *  Invalidate older reads, but never acknowledge unsent metadata or audio. */
export function noteServerHoldsHistory(id: string, submittedInserts?: ChatMessage[]): void {
  historyReads.delete(id);
  savedRows.delete(id);
  if (!useSessionStore.getState().liveSessions[id]) return;
  const { messages, historyRev } = getChatStore(id).getState();
  serverCopies.set(id, { ...serverCopies.get(id), messages, historyRev, staleChat: false, submittedInserts });
}

/**
 * Put rows in the chat that the server stored before it sent them (a row
 * off the event channel, a summary read again): this window has nothing new
 * to send for them. A session the server held before `apply` is held after
 * it, so no save follows. That save would carry this window's whole chat
 * history, which lacks the turns another window of the session ran. A
 * session with changes of its own stays unsaved, and its next save sends
 * them.
 */
export function applyStoredRows(id: string, apply: () => void): void {
  const before = saveSources(id);
  const held = !!before && heldByServer(id, before);
  apply();
  const after = held && saveSources(id);
  if (after) serverCopies.set(id, after);
}

/** Within one history revision a stored user/assistant row can be added or
 *  edited, not removed. A delayed GET can lack a newly saved row altogether. */
function newestStoredRows(id: string, received: ChatMessage[], before: ChatMessage[]): ChatMessage[] {
  const known = new Map(before.map((row) => [row.id, row]));
  const saved = savedRows.get(id);
  const rows = received.map((row) => {
    const previous = known.get(row.id);
    known.delete(row.id);
    const newest = previous && (previous.rev ?? 0) > (row.rev ?? 0) ? previous : row;
    const ack = row.id ? saved?.get(row.id) : undefined;
    return ack && ack.rev > (newest.rev ?? 0) ? { ...ack.row, rev: ack.rev } : newest;
  });
  // Put each missing row back after the row it followed in `before`, not at
  // the end: rows the server added after it stay after it.
  let after: string | undefined;
  for (const row of before) {
    if (!known.has(row.id)) {
      if (rows.some((r) => r.id === row.id)) after = row.id;
      continue;
    }
    if (!row.id || (row.role !== 'user' && row.role !== 'assistant')) continue;
    const ack = saved?.get(row.id);
    const at = after === undefined ? 0 : rows.findIndex((r) => r.id === after) + 1;
    rows.splice(at, 0, ack && ack.rev > (row.rev ?? 0) ? { ...ack.row, rev: ack.rev } : row);
    after = row.id;
  }
  return rows;
}

/** The version this window knows the server to hold of a row. */
function knownRev(id: string, row: ChatMessage): number {
  return Math.max((row.id && savedRows.get(id)?.get(row.id)?.rev) || 0, row.rev ?? 0);
}

/**
 * The stored rows with the rows this window changed or added since its
 * last acknowledged copy of the same history revision. A row changed
 * here goes in place of the stored row with the stored version, so the next
 * save stores the change, but only when the stored row has the version this
 * window changed: a stored row another window changed stays, as the server
 * keeps it (server/infrastructure/sessions.py _with_stored_versions). A user
 * or assistant row added here goes after the stored rows. Returns null when
 * nothing changed here.
 */
function withLocalChanges(
  id: string,
  before: ChatMessage[],
  now: ChatMessage[],
  stored: ChatMessage[],
  submittedInserts: ChatMessage[] | undefined,
): ChatMessage[] | null {
  if (now === before) return null;
  const was = new Map(before.filter((row) => row.id).map((row) => [row.id, row]));
  const pending = savesInFlight.get(id)?.sources;
  const sent = pending && pending.historyRev === getChatStore(id).getState().historyRev
    ? new Map(pending.messages.map((row) => [row.id, row])) : undefined;
  const inserts = submittedInserts && new Map(submittedInserts.map((row) => [row.id, row]));
  const local = new Map(now.map((row) => [row.id, row]));
  const storedIds = new Set(stored.map((row) => row.id));
  const extra = now.filter((row) => row.id && !was.has(row.id) && !storedIds.has(row.id)
    && (row.role === 'user' || row.role === 'assistant'));
  let kept = false;
  const rows = stored.map((row) => {
    if (!row.id) return row;
    const mine = local.get(row.id);
    const old = was.get(row.id);
    if (!mine || mine === old) return row;
    // A GET can confirm a pending PUT or an insert from a stale PUT. Match
    // the submitted contents, not just the id, before rebasing a later edit.
    const confirmed = [sent?.get(row.id), inserts?.get(row.id)].find((candidate) =>
      candidate && hashKey([{ ...candidate, rev: row.rev }]) === hashKey([row]));
    if (confirmed) {
      if (mine === confirmed) return row;
    } else if (!old || (row.rev ?? 0) !== knownRev(id, mine)) return row;
    kept = true;
    return row.rev === undefined ? mine : { ...mine, rev: row.rev };
  });
  return kept || extra.length ? [...rows, ...extra] : null;
}

/**
 * Load the session's chat history again from the server: a versions
 * operation changed it after this window's copy (another window ran it, or
 * this window's save came back stale). Waits while this window runs an
 * operation (its answer brings the history) or streams a turn (its next save
 * comes back stale again, once the turn ended).
 *
 * Keep unsaved changes from the same revision (see withLocalChanges), even
 * a reply that finished before the GET started. A newer revision replaces
 * the whole path: sending a local row across a Clear would resurrect it.
 *
 * Resolves true when the stored history was applied, false when the load
 * was superseded or an operation or a turn was running.
 */
export async function reloadHistory(id: string): Promise<boolean> {
  const chat = () => getChatStore(id).getState();
  if (chat().versionsBusy || chat().isStreaming) return false;
  const read = Symbol();
  historyReads.set(id, read);
  const session = await sessionsApi.getSession(id);
  if (historyReads.get(id) !== read) return false;
  const historyRev = session.historyRev ?? 0;
  if (chat().versionsBusy || chat().isStreaming || historyRev < chat().historyRev) return false;
  const copy = serverCopies.get(id);
  const base = copy?.historyRev === historyRev ? copy : undefined;
  const before = base?.messages ?? [];
  let stored = normalizeSession(session).chatHistory;
  let merged: ChatMessage[] | null = null;
  if (historyRev === chat().historyRev) {
    // A save may have landed after this GET took its snapshot. Use its
    // acknowledged row as the base for any further edit, not the older GET.
    stored = newestStoredRows(id, stored, before);
    merged = withLocalChanges(id, before, chat().messages, stored, base?.submittedInserts);
  }
  // Skip ids follow the rows this window keeps showing: a paused turn whose
  // save did not land yet is still there after the merge.
  chat().setHistory(stored, session.forks ?? {}, historyRev, merged ?? stored);
  // Only chat was applied. A title edit, a recording or a speaker rename
  // still needs its save, even if there was no prior acknowledgement.
  // A GET that predates an insert cannot confirm or refute its contents.
  noteServerHoldsHistory(id, unconfirmedInserts(base?.submittedInserts, stored));
  if (!merged) return true;
  chat().setMessages(merged);
  useSessionStore.getState().debouncedSave(id);
  return true;
}

/** What a save of this session sends right now, or null when it has no live
 *  metadata. The unload beacon sends exactly what saveSession does. */
export function sessionSaveBody(id: string): Session | null {
  const sources = saveSources(id);
  return sources && saveBody(sources);
}

function normalizeSession(session: Session): Session {
  // Backend returns "date" instead of "updatedAt" — normalize.
  const backendDate = 'date' in session ? String((session as Record<string, unknown>).date ?? '') : '';
  return {
    id: session.id,
    title: session.title || 'Untitled',
    customTitle: session.customTitle ?? false,
    generatedTitle: session.generatedTitle ?? false,
    createdAt: session.createdAt || backendDate || '',
    updatedAt: backendDate || session.updatedAt || '',
    segments: session.segments ?? [],
    chatHistory: session.chatHistory ?? [],
    speakerNames: session.speakerNames ?? {},
    ...modelSettingsOf(session),
  };
}

function modelSettingsOf(session: Session): Pick<Session, 'modelSettings'> {
  const modelSettings = cleanModelSettings(session.modelSettings);
  return modelSettings ? { modelSettings } : {};
}

/** Sessions whose first PUT (createSession) has not been answered yet. */
const creating = new Map<string, Promise<unknown>>();

/** The create request of a session still in flight, if any: a settings PATCH
 *  that found no session file waits for it and tries once more. */
export function sessionCreating(id: string): Promise<unknown> | undefined {
  return creating.get(id);
}

/**
 * Put a picker change into the session's own settings. The session's
 * updatedAt does not move (a settings change does not reorder the list). A
 * session whose metadata is still loading keeps the change until the load
 * lands (switchSession merges it). Returns a call that marks the change as
 * held by the server once its PATCH succeeded, so no PUT repeats it; null
 * when there was no metadata to change yet.
 */
export function changeModelSettings(id: string, change: ModelSettings): (() => void) | null {
  const prev = useSessionStore.getState().liveSessions[id];
  if (!prev) {
    notePendingModelSettings(id, change);
    return null;
  }
  const next: Session = { ...prev, modelSettings: { ...prev.modelSettings, ...change } };
  useSessionStore.setState((state) => ({ liveSessions: { ...state.liveSessions, [id]: next } }));
  return () => {
    const held = serverCopies.get(id);
    if (held?.live === prev && useSessionStore.getState().liveSessions[id] === next) {
      serverCopies.set(id, { ...held, live: next });
    }
  };
}

/**
 * Persist `currentSessionId` only. Sessions, live session content, and
 * loading state come from the backend on mount — persisting them in
 * localStorage would race with server-side updates.
 *
 * Why persist anything? When the assistant runs a file-mutating git
 * command (checkout, merge, stash apply, reset --hard) in the workspace
 * Vite is serving, the file watcher sees many .ts/.tsx files change at
 * once, triggers an HMR cascade, and any non-HMR-able module (e.g. a
 * type-only file like src/types/chat.ts) forces a full page reload.
 * Without persistence, the chat session is lost on that reload. With
 * persistence, useSessionPersistence sees the saved id on mount and
 * calls switchSession(id) to repopulate from the backend.
 */
export const useSessionStore = create<SessionState>()(persist((set, get) => ({
  sessions: [],
  currentSessionId: null,
  liveSessions: {},

  loadSessions: async () => {
    try {
      // A list that does not match the summary schema is an error (with
      // the reason), never a list of zeroed rows.
      const summaries: SessionSummary[] = SessionListResponseSchema.parse(
        await sessionsApi.getSessions(),
      ).map((s) => ({
        id: s.id,
        title: s.title,
        date: s.date,
        segmentCount: s.segmentCount,
        chatCount: s.chatCount,
        workspacePath: s.workspacePath,
        folderMissing: s.folderMissing,
        pinned: s.pinned,
        archived: s.archived,
        createdAt: s.createdAt,
        lastMessageAt: s.lastMessageAt,
      }));
      // Sort by date descending (most recent first)
      summaries.sort((a, b) => {
        if (!a.date && !b.date) return 0;
        if (!a.date) return 1;
        if (!b.date) return -1;
        return new Date(b.date).getTime() - new Date(a.date).getTime();
      });
      set({ sessions: summaries });
    } catch (err) {
      console.warn('Failed to load sessions:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: `Failed to load sessions: ${toError(err).message}`,
        duration: 4000,
      });
    }
  },

  createSession: (chosen?: string, modelSettings?: ModelSettings) => {
    const folder = chosen ?? connectedFolder();
    const id = crypto.randomUUID();
    const now = new Date().toISOString();
    // A new session starts on the latest pick: the last model, levels and
    // Ultracode switch the user chose in any session.
    const seed = modelSettings ?? latestPickRecord();
    const newSession: Session = {
      id,
      title: 'New Session',
      customTitle: false,
      generatedTitle: false,
      createdAt: now,
      updatedAt: now,
      segments: [],
      chatHistory: [],
      speakerNames: {},
      // The first save makes the session's home in this folder.
      workspacePath: folder,
      ...(seed ? { modelSettings: seed } : {}),
    };

    const summary: SessionSummary = {
      id,
      title: 'New Session',
      date: now,
      segmentCount: 0,
      chatCount: 0,
      workspacePath: folder,
      pinned: false,
      archived: false,
      createdAt: now,
      lastMessageAt: '',
    };

    // A brand-new session's runtime starts empty by definition — mark it
    // hydrated so switching to it never fetches.
    const entry = getRuntime(id);
    entry.hydrated = true;

    // Text and files left on the welcome composer belong to the new chat.
    useComposerDraftStore.getState().adopt(DRAFT_SESSION, id);
    useComposerAttachmentsStore.getState().adopt(DRAFT_SESSION, id);
    // So does a model change the welcome composer asked that has not committed.
    noteWelcomeBecame(id);

    set((state) => ({
      sessions: [summary, ...state.sessions],
      currentSessionId: id,
      liveSessions: { ...state.liveSessions, [id]: newSession },
    }));

    // The pane shows the folder again if it was removed from the list. An
    // open workspace panel moves to the new session's folder.
    if (folder) useHiddenFoldersStore.getState().show(folder);
    void followSessionFolder(folder);

    // Save to backend; once it lands, the server holds the empty session.
    const created = saveSources(id);
    const request = sessionsApi.createSession(newSession).then(
      () => {
        reportedSaveFailures.delete(id);
        if (created && get().liveSessions[id]) serverCopies.set(id, created);
      },
      (err) => reportSaveFailure(id, 'create', err),
    );
    creating.set(id, request);
    void request.finally(() => {
      if (creating.get(id) === request) creating.delete(id);
    });

    // Note: a live recording deliberately SURVIVES new-session creation
    // now — it is bound to its owning session's store, so the fresh
    // session can't receive its transcripts. The old stop-recording
    // dispatch existed only to protect the singleton store.

    // New session starts with a clean editor surface (tabs persist across
    // SWITCHES, but a fresh session means fresh context).
    const ws = useWorkspaceStore.getState();
    for (const tab of ws.editorTabs) {
      ws.closeTab(tab.path);
    }

    maybeEvictIdle();
    return id;
  },

  switchSession: async (id: string) => {
    const { currentSessionId } = get();
    if (id === currentSessionId) return;

    // Nothing gets lost: immediate background save of the session we're
    // leaving (its runtime stays alive — streams/recording continue).
    if (currentSessionId) get().saveSession(currentSessionId);

    const entry = getRuntime(id);
    entry.lastUsed = Date.now();

    // UI rebinds to the target runtime instantly; content follows.
    set({ currentSessionId: id });
    // An open workspace panel shows the session's own folder (none for a
    // session with no folder). The session works in its folder either way.
    void followSessionFolder(sessionFolder(id));
    // Opening a session clears its unread cron badge.
    useCronUnreadStore.getState().markSeen(id);

    if (!entry.hydrated && !entry.hydrating) {
      entry.hydrating = (async () => {
        try {
          const session = await sessionsApi.getSession(id);
          const loaded = normalizeSession(session);
          // A picker change made while this load ran is newer than its read.
          const modelSettings = takePendingModelSettings(id, loaded.modelSettings);
          const normalized = modelSettings ? { ...loaded, modelSettings } : loaded;
          set((state) => ({
            liveSessions: { ...state.liveSessions, [id]: normalized },
          }));
          // Bulk hydrate: one render per store, never addMessage loops. The
          // version switchers and the version count come with the history.
          entry.chat.getState().setHistory(
            normalized.chatHistory,
            session.forks ?? {},
            session.historyRev ?? 0,
          );
          entry.transcription.getState().loadSegments(
            normalized.segments,
            normalized.speakerNames ?? {},
          );
          // The server holds exactly what was just loaded, unless the store
          // had to give a row an id: the next save then sends it.
          if (entry.chat.getState().messages === normalized.chatHistory) noteServerHolds(id);
          void refreshSessionUsage(id);
          entry.hydrated = true;
        } catch (err) {
          console.warn('Failed to load session:', err);
          useUIStore.getState().addToast({
            type: 'error',
            message: 'Failed to load session',
            duration: 4000,
          });
        } finally {
          entry.hydrating = null;
        }
      })();
    }
    await entry.hydrating;

    maybeEvictIdle();
  },

  moveSession: async (id: string, folder: string) => {
    try {
      const res = await sessionsApi.moveSession(id, folder);
      set((state) => ({
        sessions: state.sessions.map((s) =>
          s.id === id ? { ...s, workspacePath: res.workspacePath, folderMissing: false } : s,
        ),
      }));
      if (res.workspacePath) useHiddenFoldersStore.getState().show(res.workspacePath);
      if (get().currentSessionId === id) void followSessionFolder(res.workspacePath);
      const where = res.workspacePath ? res.workspacePath.split('/').pop() : 'No folder';
      useUIStore.getState().addToast({ type: 'success', message: `Moved to ${where}`, duration: 2500 });
    } catch (err) {
      useUIStore.getState().addToast({
        type: 'error',
        message: `Could not move the session: ${toError(err).message}`,
        duration: 5000,
      });
    }
  },

  deleteSession: async (id: string) => {
    await stopRecordingIfOwner(id);
    try {
      await sessionsApi.deleteSession(id);
    } catch (err) {
      console.warn('Failed to delete session:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Failed to delete session on server (removed locally)',
        duration: 4000,
      });
    }

    // Tear down the runtime first: aborts any in-flight stream, closes
    // the event channel, cancels self-saving subscriptions.
    saveTimeouts.delete(id);
    dropRuntime(id);
    get().dropLiveSession(id);
    useComposerAttachmentsStore.getState().clearSession(id);
    useComposerDraftStore.getState().clearSession(id);

    const wasActive = get().currentSessionId === id;
    const filtered = get().sessions.filter((s) => s.id !== id);

    if (!wasActive) {
      set({ sessions: filtered });
      return;
    }

    set({ sessions: filtered, currentSessionId: null });

    // Pick the next survivor (most-recent first since the list is sorted
    // by recency) and fully load it. If none remain, we stay on the
    // welcome / "new session" state and the user can start fresh.
    const next = filtered[0];
    if (next) {
      await get().switchSession(next.id);
    }
  },

  // Sidebar multi-select delete. One server round-trip, then the same
  // local cleanup as deleteSession, generalized over a set of ids.
  bulkDeleteSessions: async (ids: string[]) => {
    if (ids.length === 0) return;
    const toDelete = new Set(ids);
    for (const sid of toDelete) await stopRecordingIfOwner(sid);
    try {
      await sessionsApi.bulkDeleteSessions(ids);
    } catch (err) {
      console.warn('Failed to bulk-delete sessions:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Failed to delete sessions on server (removed locally)',
        duration: 4000,
      });
    }

    for (const sid of toDelete) {
      saveTimeouts.delete(sid);
      dropRuntime(sid);
      get().dropLiveSession(sid);
      useComposerAttachmentsStore.getState().clearSession(sid);
      useComposerDraftStore.getState().clearSession(sid);
    }

    const wasActive = toDelete.has(get().currentSessionId ?? '');
    const filtered = get().sessions.filter((s) => !toDelete.has(s.id));

    if (!wasActive) {
      set({ sessions: filtered });
      return;
    }

    set({ sessions: filtered, currentSessionId: null });

    const next = filtered[0];
    if (next) {
      await get().switchSession(next.id);
    }
  },

  // Sidebar multi-select 'Export': one zip download, no local state change
  // (unlike delete, nothing about the existing sessions needs to update).
  bulkExportSessions: async (ids: string[]) => {
    if (ids.length === 0) return;
    try {
      const { blob, filename } = await sessionsApi.bulkExportSessions(ids);
      const { downloadFile } = await import('@/utils/downloadFile');
      downloadFile(blob, filename, 'application/zip');
    } catch (err) {
      console.warn('Failed to bulk-export sessions:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: err instanceof Error ? err.message : 'Failed to export sessions',
        duration: 4000,
      });
    }
  },

  // Pin/archive toggles. Optimistic: the sidebar regroups instantly and the
  // PATCH lands in the background; failure rolls nothing back (next
  // loadSessions resyncs) but does surface a toast.
  setSessionFlags: (id: string, flags: { pinned?: boolean; archived?: boolean }) => {
    set((state) => ({
      sessions: state.sessions.map((s) => (s.id === id ? { ...s, ...flags } : s)),
    }));
    sessionsApi.setSessionFlags(id, flags).catch(() => {
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Failed to update session on server',
        duration: 4000,
      });
    });
  },

  branchSession: async (id: string) => {
    try {
      // Flush-save first so branching a live (possibly mid-stream) session
      // copies its freshest persisted state. AWAIT the save: the backend
      // branch reads the persisted session, so it must land before we ask
      // the server to copy it — otherwise the branch inherits stale state.
      await get().saveSession(id);
      const res = await sessionsApi.branchSession(id);
      await get().loadSessions();
      await get().switchSession(res.new_session_id);
      useUIStore.getState().addToast({
        type: 'success',
        message: `Branched to "${res.name}"`,
        duration: 2500,
      });
    } catch (err) {
      console.warn('Failed to branch session:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Failed to branch session',
        duration: 4000,
      });
    }
  },

  importSession: async (file: File) => {
    try {
      const res = await sessionsApi.importSession(file);
      await get().loadSessions();
      await get().switchSession(res.new_session_id);
      useUIStore.getState().addToast({
        type: 'success',
        message: `Imported "${res.title}"`,
        duration: 2500,
      });
    } catch (err) {
      console.warn('Failed to import session:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: err instanceof Error ? err.message : 'Failed to import session',
        duration: 4000,
      });
    }
  },

  importSessions: async (files: File[]) => {
    if (files.length === 0) return;
    try {
      const res = await sessionsApi.importSessions(files);
      await get().loadSessions();
      const last = res.imported[res.imported.length - 1];
      if (last) await get().switchSession(last.new_session_id);

      if (res.imported.length > 0 && res.failed.length === 0) {
        useUIStore.getState().addToast({
          type: 'success',
          message:
            res.imported.length === 1
              ? `Imported "${res.imported[0].title}"`
              : `Imported ${res.imported.length} sessions`,
          duration: 2500,
        });
      } else if (res.imported.length > 0 && res.failed.length > 0) {
        useUIStore.getState().addToast({
          type: 'error',
          message: `Imported ${res.imported.length}, ${res.failed.length} failed (${res.failed
            .map((f) => f.filename)
            .join(', ')})`,
          duration: 5000,
        });
      } else {
        useUIStore.getState().addToast({
          type: 'error',
          message:
            res.failed.length === 1
              ? `Import failed: ${res.failed[0].error}`
              : `All ${res.failed.length} imports failed`,
          duration: 4000,
        });
      }
    } catch (err) {
      console.warn('Failed to import sessions:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: err instanceof Error ? err.message : 'Failed to import sessions',
        duration: 4000,
      });
    }
  },

  updateSessionTitle: (id: string, title: string, custom: boolean) => {
    set((state) => {
      const now = new Date().toISOString();
      const updated = state.sessions.map((s) =>
        s.id === id ? { ...s, title, date: now } : s,
      );
      updated.sort((a, b) => {
        if (!a.date && !b.date) return 0;
        if (!a.date) return 1;
        if (!b.date) return -1;
        return new Date(b.date).getTime() - new Date(a.date).getTime();
      });
      const live = state.liveSessions[id];
      return {
        sessions: updated,
        liveSessions: live
          ? {
              ...state.liveSessions,
              [id]: { ...live, title, customTitle: custom, generatedTitle: !custom, updatedAt: now },
            }
          : state.liveSessions,
      };
    });
    get().debouncedSave(id);
  },

  /**
   * Sync one session's chat messages into its live metadata + summary.
   * Called by the runtime registry whenever that session's stream ends —
   * foreground or background.
   */
  syncChatHistory: (id: string, messages: ChatMessage[]) => {
    const live = get().liveSessions[id];
    if (!live) return;
    // A turn that opened a folder (OpenFolder) moved its session into it as
    // the turn ended (server/chat/routes.py): the list shows where it is now.
    const shown = connectedFolder();
    if (id === get().currentSessionId && shown && shown !== sessionFolder(id)) {
      void get().loadSessions();
    }

    set((state) => {
      const now = new Date().toISOString();
      const updated = state.sessions.map((s) =>
        s.id === id
          ? { ...s, chatCount: messages.length, date: now, lastMessageAt: newestMessageAt(messages) }
          : s,
      );
      updated.sort((a, b) => {
        if (!a.date && !b.date) return 0;
        if (!a.date) return 1;
        if (!b.date) return -1;
        return new Date(b.date).getTime() - new Date(a.date).getTime();
      });
      return {
        sessions: updated,
        liveSessions: {
          ...state.liveSessions,
          [id]: { ...live, chatHistory: messages, updatedAt: now },
        },
      };
    });

    get().debouncedSave(id);
  },

  saveSession: (id: string) => {
    const ahead = savesInFlight.get(id);
    if (ahead) {
      // One save waits, and it sends the rows as they are when it starts.
      let queued = queuedSaves.get(id);
      if (!queued) {
        queued = ahead.promise
          .catch(() => undefined)
          .then(() => {
            queuedSaves.delete(id);
            return get().saveSession(id) ?? { ok: true };
          });
        queuedSaves.set(id, queued);
      }
      return queued;
    }
    // Compose from the session's OWN runtime stores, so it works the same
    // for foreground and background sessions.
    const sources = saveSources(id);
    if (!sources || heldByServer(id, sources)) return;
    const baseAtSend = serverCopies.get(id);
    const saving = sessionsApi.updateSession(id, saveBody(sources));
    savesInFlight.set(id, { promise: saving, sources });
    const settled = () => {
      if (savesInFlight.get(id)?.promise === saving) savesInFlight.delete(id);
    };
    saving.then(settled, settled);
    saving.then(
      (result) => {
        reportedSaveFailures.delete(id);
        if (!get().liveSessions[id]) return;
        // The rows this save changed have a new version, also in a stale
        // save: the next change of one of them is sent with it.
        const held = serverCopies.get(id);
        const { live, segments, speakerNames } = sources;
        const metadata = { live, segments, speakerNames };
        const sameRevision = getChatStore(id).getState().historyRev === sources.historyRev;
        if (sameRevision && result?.revs) noteSavedRevs(id, sources.messages, result.revs);
        // A stale save did not store this chat history: the server's is
        // newer, so this window loads it instead of holding its own. Only
        // when the window still holds the rows it sent: rows added since
        // (the reply of a turn that ended) go with the next save.
        if (result?.stale) {
          // Only chat can be refused. The server did store the other fields
          // of this PUT, not any edits made since it was sent.
          const messages = held?.historyRev === sources.historyRev ? held.messages : undefined;
          serverCopies.set(id, sameRevision ? {
            ...metadata, messages, historyRev: sources.historyRev, staleChat: true,
            submittedInserts: unconfirmedInserts(sources.messages, messages),
          } : { ...held, ...metadata });
          if (saveSources(id)?.messages !== sources.messages) return;
          void reloadHistory(id).catch((err) => reportSaveFailure(id, 'save', err));
          return;
        }
        // A history read that crossed this PUT may have brought additional
        // rows or a new revision. Its snapshot is not replaced by the PUT.
        serverCopies.set(id, sameRevision && held?.messages === baseAtSend?.messages
          ? sources : { ...held, ...metadata });
      },
      (err) => reportSaveFailure(id, 'save', err),
    );
    return saving;
  },

  isSaved: (id: string) => {
    const sources = saveSources(id);
    return !!sources && heldByServer(id, sources);
  },

  debouncedSave: (id: string) => {
    const existing = saveTimeouts.get(id);
    if (existing) clearTimeout(existing);
    saveTimeouts.set(
      id,
      setTimeout(() => {
        saveTimeouts.delete(id);
        get().saveSession(id);
      }, 2000),
    );
  },

  dropLiveSession: (id: string) => {
    historyReads.delete(id);
    dropPendingModelSettings(id);
    serverCopies.delete(id);
    savedRows.delete(id);
    savesInFlight.delete(id);
    queuedSaves.delete(id);
    set((state) => {
      if (!(id in state.liveSessions)) return state;
      const next = { ...state.liveSessions };
      delete next[id];
      return { liveSessions: next };
    });
  },

  clearChat: (id: string) => {
    set((state) => {
      const live = state.liveSessions[id];
      if (!live) return state;
      const cleared = { ...live, chatHistory: [] };
      // Only the redundant chat copy changed in this metadata object. Carry
      // its acknowledgement forward only if the metadata was already saved.
      const held = serverCopies.get(id);
      if (held?.live === live) serverCopies.set(id, { ...held, live: cleared });
      return {
        sessions: state.sessions.map((s) => (s.id === id ? { ...s, chatCount: 0, lastMessageAt: '' } : s)),
        liveSessions: { ...state.liveSessions, [id]: cleared },
      };
    });
    get().debouncedSave(id);
  },
}), {
  name: 'whisper-session',
  storage: createJSONStorage(() => localStorage),
  // Only the id survives — live sessions, summaries, and loading state
  // are server-driven and must rehydrate fresh on mount.
  partialize: (state) => ({ currentSessionId: state.currentSessionId }),
}));
