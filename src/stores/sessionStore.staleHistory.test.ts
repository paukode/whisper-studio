/**
 * A window whose copy of the chat history is older than a versions operation
 * (another window ran it, or this window's save came back stale) loads the
 * history again: its saves would otherwise be dropped by the server with no
 * sign, and the turns the user sends would be lost on the next load.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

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

import * as sessionsApi from '@/api/sessions';
import type { ChatMessage } from '@/types/chat';
import type { Session } from '@/types/session';
import { dropRuntime, getChatStore, useRuntimeIndex } from './sessionRuntimes';
import { noteServerHolds, reloadHistory, useSessionStore } from './sessionStore';

const SID = 'sess-stale';
const chat = () => getChatStore(SID).getState();
const row = (id: string, role: ChatMessage['role']): ChatMessage => ({
  id, role, content: id, timestamp: `2026-12-05T10:00:0${id.length}Z`,
});
const live: Session = {
  id: SID, title: 'T', customTitle: false, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
  segments: [], chatHistory: [], speakerNames: {},
};
const serverCopy = {
  ...live,
  chatHistory: [row('u1', 'user'), row('a1', 'assistant')],
  forks: { u2: { pos: 2, count: 2, siblings: ['u2b', 'u2'] } },
  historyRev: 2,
} as Session;

function pendingReload() {
  let respond!: (session: Session) => void;
  vi.mocked(sessionsApi.getSession).mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
  const done = reloadHistory(SID);
  return { respond, done };
}

beforeEach(() => {
  useSessionStore.setState({ currentSessionId: SID, liveSessions: { [SID]: live } });
  chat().setHistory([row('u1', 'user'), row('a1', 'assistant'), row('u2', 'user')], {}, 1);
  vi.mocked(sessionsApi.getSession).mockResolvedValue(serverCopy);
});

afterEach(() => {
  for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
  useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
  vi.clearAllMocks();
});

describe('a stale copy of the chat history', () => {
  it('a save the server answers as stale loads the history again', async () => {
    vi.mocked(sessionsApi.updateSession).mockResolvedValue({ ok: true, stale: true });

    await useSessionStore.getState().saveSession(SID);

    await vi.waitFor(() => expect(chat().historyRev).toBe(2));
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1']);
    expect(chat().forks).toEqual(serverCopy.forks);
    // The server holds what this window shows now: the next save sends nothing.
    expect(useSessionStore.getState().isSaved(SID)).toBe(true);
  });

  it('retries a refused history after a title save even if the first recovery read failed', async () => {
    noteServerHolds(SID);
    useSessionStore.getState().updateSessionTitle(SID, 'Revised title', true);
    vi.mocked(sessionsApi.updateSession).mockResolvedValue({ ok: true, stale: true });
    vi.mocked(sessionsApi.getSession).mockRejectedValueOnce(new Error('offline'));
    await useSessionStore.getState().saveSession(SID);
    await vi.waitFor(() => expect(sessionsApi.getSession).toHaveBeenCalledTimes(1));
    expect(useSessionStore.getState().isSaved(SID)).toBe(false);

    await useSessionStore.getState().saveSession(SID);
    await vi.waitFor(() => expect(chat().historyRev).toBe(serverCopy.historyRev));
    expect(sessionsApi.getSession).toHaveBeenCalledTimes(2);
    expect(chat().messages).toEqual(serverCopy.chatHistory);
    expect(useSessionStore.getState().isSaved(SID)).toBe(true);
  });

  it('a stale answer for rows this window no longer holds loads nothing', async () => {
    let answer: (result: { ok: boolean; stale: boolean }) => void = () => {};
    vi.mocked(sessionsApi.updateSession).mockReturnValue(
      new Promise((resolve) => { answer = resolve; }),
    );
    const saving = useSessionStore.getState().saveSession(SID);
    // The reply of the turn lands while the save is on its way.
    chat().setHistory([...chat().messages, row('a22', 'assistant')], {}, 1);
    answer({ ok: true, stale: true });
    await saving;
    await Promise.resolve();

    expect(sessionsApi.getSession).not.toHaveBeenCalled();
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'u2', 'a22']);
    // The reply is not stored: the next save sends it.
    expect(useSessionStore.getState().isSaved(SID)).toBe(false);
  });

  it('a save that is not stale is held as before', async () => {
    vi.mocked(sessionsApi.updateSession).mockResolvedValue({ ok: true, stale: false });
    await useSessionStore.getState().saveSession(SID);
    await Promise.resolve();
    expect(sessionsApi.getSession).not.toHaveBeenCalled();
    expect(useSessionStore.getState().isSaved(SID)).toBe(true);
  });

  it('ignores an older reload that arrives after a newer answer at the same history revision', async () => {
    noteServerHolds(SID); // Start from a fully acknowledged session.
    const older = pendingReload();
    const newer = pendingReload();
    const answered = { ...row('a1', 'assistant'), content: 'north', rev: 2 };
    newer.respond({ ...serverCopy, chatHistory: [answered] });
    expect(await newer.done).toBe(true);
    older.respond({ ...serverCopy, chatHistory: [{ ...answered, content: 'unanswered', rev: 1 }] });
    await older.done;

    expect(chat().messages).toEqual([answered]);
    expect(useSessionStore.getState().isSaved(SID)).toBe(true);
  });

  it('does not save rows from an overlapping reload into a cleared chat', async () => {
    const older = pendingReload();
    const cleared = pendingReload();
    older.respond({ ...serverCopy, chatHistory: [row('pre-clear', 'user')] });
    await older.done;
    cleared.respond({ ...serverCopy, chatHistory: [], forks: {}, historyRev: 3 });
    await cleared.done;

    chat().addMessage(row('post-clear', 'user'));
    vi.mocked(sessionsApi.updateSession).mockResolvedValue({ ok: true });
    await useSessionStore.getState().saveSession(SID);
    expect(sessionsApi.updateSession).toHaveBeenCalledWith(SID, expect.objectContaining({
      historyRev: 3, chatHistory: [row('post-clear', 'user')],
    }));
  });

  it('keeps a versions operation that finished while the reload was in flight', async () => {
    const pending = pendingReload();
    chat().setVersionsBusy(true);
    chat().setHistory([], {}, 3);
    noteServerHolds(SID);
    chat().setVersionsBusy(false);
    pending.respond(serverCopy);
    await pending.done;

    expect(chat().historyRev).toBe(3);
    expect(chat().forks).toEqual({});
    expect(chat().messages).toEqual([]);
  });

  it('waits while this window runs an operation or streams a turn', async () => {
    chat().setVersionsBusy(true);
    await reloadHistory(SID);
    chat().setVersionsBusy(false);
    expect(sessionsApi.getSession).not.toHaveBeenCalled();
    expect(chat().historyRev).toBe(1);
  });
});
