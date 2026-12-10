/**
 * Two windows of one session. A window that is idle holds the chat as it
 * loaded it: it never gets the user and assistant rows of a turn another
 * window runs. The server stores a report or a background summary and then
 * sends it on the event channel. Adding such a row leaves the idle window
 * nothing to save: a save would carry its whole chat history, without the
 * other window's turn.
 *
 * A summary stored while the channel was down has no event left. A chat
 * that is open when the channel connects again loads its stored history
 * again (stores/reconnectRecovery), with no save.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/types/chat';
import type { Session } from '@/types/session';

vi.mock('@/api/sessions', () => ({
  getSessions: vi.fn(),
  getSession: vi.fn(),
  createSession: vi.fn(),
  updateSession: vi.fn(),
  deleteSession: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  setSessionFlags: vi.fn(),
  branchSession: vi.fn(),
}));

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances: FakeEventSource[] = [];
  readyState = FakeEventSource.CONNECTING;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(public url: string) {
    FakeEventSource.instances.push(this);
  }
  close() {
    this.readyState = FakeEventSource.CLOSED;
  }
  open() {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.();
  }
  emit(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

const SID = 'sess-two-windows';
const at = (seconds: number) => new Date(Date.UTC(2026, 11, 6, 10, 0, seconds)).toISOString();
const row = (id: string, role: ChatMessage['role'], seconds: number): ChatMessage => ({
  id, role, content: id, timestamp: at(seconds),
});
/** What this window loaded, before the other window ran its turn. */
const LOADED = [row('u1', 'user', 0), row('a1', 'assistant', 1)];
/** The summary of the other window's turn (server/chat/turn_end_compaction.py). */
const SUMMARY: ChatMessage = {
  id: 'sum-1',
  role: 'compact_summary',
  content: '[Context summary of earlier conversation]\nShort.',
  timestamp: at(40),
  compactSummary: {
    note: '', messages: 4, before_chars: 400_000, after_chars: 2_000, background: true,
    before_tokens: 312_000, through: at(18), unread: [],
  },
};
const live: Session = {
  id: SID, title: 'T', customTitle: false, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
  segments: [], chatHistory: LOADED, speakerNames: {},
};

/** A window that has the session open, loaded and saved, at revision 2. */
async function idleWindow() {
  vi.resetModules();
  const api = await import('@/api/sessions');
  const runtimes = await import('./sessionRuntimes');
  const store = await import('./sessionStore');
  const { useMcpStore } = await import('./mcpStore');
  const { useBackgroundTaskStore } = await import('./backgroundTaskStore');
  const { useAgentApprovalStore } = await import('./agentApprovalStore');
  // What every open of the channel reloads, besides the summaries.
  useMcpStore.setState({ refresh: vi.fn().mockResolvedValue(undefined) });
  useBackgroundTaskStore.setState({ hydrate: vi.fn().mockResolvedValue(undefined) });
  useAgentApprovalStore.setState({ hydrate: vi.fn().mockResolvedValue(undefined) });
  vi.mocked(api.updateSession).mockResolvedValue({ ok: true, stale: false });
  store.useSessionStore.setState({ currentSessionId: SID, liveSessions: { [SID]: live } });
  const entry = runtimes.getRuntime(SID);
  entry.chat.getState().setHistory(LOADED, {}, 2);
  entry.hydrated = true;
  store.noteServerHolds(SID);
  const chat = () => entry.chat.getState();
  const isSaved = () => store.useSessionStore.getState().isSaved(SID);
  return { api, chat, isSaved, store, transcription: entry.transcription, events: FakeEventSource.instances[0] };
}

/** Past the 2 s the save of a changed chat waits. */
const pastTheSaveDelay = () => vi.advanceTimersByTimeAsync(5000);

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal('EventSource', FakeEventSource);
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('a row the server stored and then sent', () => {
  it('a background summary leaves an idle window saved, and no save is sent', async () => {
    const { api, chat, isSaved, events } = await idleWindow();
    events.emit({ session_id: SID, compact_summary: { row: SUMMARY, history_rev: 2 } });
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1']);
    expect(isSaved()).toBe(true);
    await pastTheSaveDelay();
    expect(api.updateSession).not.toHaveBeenCalled();
  });

  it('a report and a message from another session leave an idle window saved', async () => {
    const { api, chat, isSaved, events } = await idleWindow();
    events.emit({
      session_id: SID,
      row_id: 'rep-1',
      task_report: { task_id: 't1', command: 'make', status: 'completed', timestamp: at(20) },
    });
    events.emit({
      session_id: SID,
      row_id: 'msg-1',
      session_message: { from_title: 'Other chat', content: 'the port is 8123', timestamp: at(21) },
    });
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'rep-1', 'msg-1']);
    expect(isSaved()).toBe(true);
    await pastTheSaveDelay();
    expect(api.updateSession).not.toHaveBeenCalled();
  });

  it('a window with a change of its own still sends it, with the stored row', async () => {
    const { api, chat, isSaved, events } = await idleWindow();
    chat().addMessage(row('u2', 'user', 50));
    events.emit({ session_id: SID, compact_summary: { row: SUMMARY, history_rev: 2 } });
    expect(isSaved()).toBe(false);
    await pastTheSaveDelay();
    expect(api.updateSession).toHaveBeenCalledTimes(1);
    const sent = vi.mocked(api.updateSession).mock.calls[0][1];
    expect(sent.chatHistory?.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1', 'u2']);
  });
});

describe('a summary stored while the event channel was down', () => {
  /** The stored chat as GET /api/sessions/{id} returns it. */
  const stored = (rows: ChatMessage[], historyRev = 2) =>
    ({ ...live, chatHistory: rows, forks: {}, historyRev }) as Session;

  it('is added at its place when the channel connects again, with no save', async () => {
    const { api, chat, isSaved, events } = await idleWindow();
    vi.mocked(api.getSession).mockResolvedValue(stored([...LOADED, SUMMARY]));
    events.onerror?.();
    events.open();
    await vi.waitFor(() => expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1']));
    expect(api.getSession).toHaveBeenCalledWith(SID);
    // The channel connects again later: the chat holds the row one time.
    events.open();
    await vi.waitFor(() => expect(api.getSession).toHaveBeenCalledTimes(2));
    await pastTheSaveDelay();
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1']);
    expect(isSaved()).toBe(true);
    expect(api.updateSession).not.toHaveBeenCalled();
  });

  it('keeps a finished question and reply when the channel opens before their first save', async () => {
    const { api, chat, isSaved, events } = await idleWindow();
    events.onerror?.();
    chat().addMessage(row('u2', 'user', 50));
    chat().startTurn('streaming');
    chat().finishStream(row('a2', 'assistant', 51));
    expect(api.updateSession).not.toHaveBeenCalled();

    vi.mocked(api.getSession).mockResolvedValue(stored([...LOADED, SUMMARY]));
    events.open();
    await vi.waitFor(() => expect(chat().messages).toContain(SUMMARY));
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1', 'u2', 'a2']);
    expect(isSaved()).toBe(false);
    await pastTheSaveDelay();
    expect(api.updateSession).toHaveBeenCalledWith(SID, expect.objectContaining({
      chatHistory: chat().messages, historyRev: 2,
    }));
  });

  it('does not carry a local reply into a new revision cleared by another window', async () => {
    const { api, chat, isSaved, events } = await idleWindow();
    let reply!: (session: Session) => void;
    vi.mocked(api.getSession).mockReturnValueOnce(new Promise((resolve) => { reply = resolve; }));
    chat().addMessage(row('u2', 'user', 50));
    events.open();
    await vi.waitFor(() => expect(api.getSession).toHaveBeenCalledWith(SID));
    chat().addMessage(row('a2', 'assistant', 51));
    reply(stored([], 3));

    await vi.waitFor(() => expect(chat().historyRev).toBe(3));
    expect(chat().messages).toEqual([]);
    expect(isSaved()).toBe(true);
    await pastTheSaveDelay();
    expect(api.updateSession).not.toHaveBeenCalled();
  });

  it('goes above a message this window got after the summarized turn', async () => {
    const { api, chat, events } = await idleWindow();
    const message: ChatMessage = {
      id: 'msg-1', role: 'session_message', content: '', timestamp: at(30),
      sessionMessage: { from_session_id: 'other', from_title: 'Other chat', content: 'the port is 8123', timestamp: at(30) },
    };
    events.emit({ session_id: SID, row_id: 'msg-1', session_message: message.sessionMessage });
    vi.mocked(api.getSession).mockResolvedValue(stored([...LOADED, SUMMARY, message]));
    events.onerror?.();
    events.open();
    await vi.waitFor(() =>
      expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1', 'msg-1']));
  });

  it('loads the whole history when the stored chat is a newer revision', async () => {
    const { api, chat, events } = await idleWindow();
    vi.mocked(api.getSession).mockResolvedValue(stored([row('u9', 'user', 55)], 3));
    events.open();
    await vi.waitFor(() => expect(chat().historyRev).toBe(3));
    expect(chat().messages.map((m) => m.id)).toEqual(['u9']);
    await pastTheSaveDelay();
    expect(api.updateSession).not.toHaveBeenCalled();
  });

  it.each(['transcript', 'speakers', 'title'])('still saves changes to %s after a chat-only reload', async (field) => {
    const { api, chat, isSaved, store, transcription } = await idleWindow();
    const segment = { id: 'segment-1', text: 'hello', speaker: 'Speaker 1', timestamp: 1, edited: false };
    vi.mocked(api.getSession).mockResolvedValueOnce(stored([...LOADED, SUMMARY]));
    const pending = store.reloadHistory(SID);
    if (field === 'transcript') transcription.getState().addSegment(segment);
    if (field === 'speakers') transcription.getState().renameSpeaker('Speaker 1', 'Kim');
    if (field === 'title') store.useSessionStore.getState().updateSessionTitle(SID, 'Renamed', true);
    expect(isSaved()).toBe(false);
    await pending;

    expect(chat().messages).toContain(SUMMARY);
    expect(isSaved()).toBe(false);
    await pastTheSaveDelay();
    expect(api.updateSession).toHaveBeenCalledTimes(1);
    expect(api.updateSession).toHaveBeenCalledWith(SID, expect.objectContaining({
      chatHistory: [...LOADED, SUMMARY], historyRev: 2,
      segments: field === 'transcript' ? [segment] : [],
      speakerNames: field === 'speakers' ? { 'Speaker 1': 'Kim' } : {},
      title: field === 'title' ? 'Renamed' : live.title,
    }));
    expect(isSaved()).toBe(true);
  });

  it('is not read for a chat that is still loading', async () => {
    const { api, events } = await idleWindow();
    const runtimes = await import('./sessionRuntimes');
    runtimes.getRuntime(SID).hydrated = false;
    events.open();
    await pastTheSaveDelay();
    expect(api.getSession).not.toHaveBeenCalled();
  });
});
