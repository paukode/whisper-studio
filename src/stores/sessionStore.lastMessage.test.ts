/**
 * A row's Last message moves only with a message: a stream that ends with
 * new messages moves it; a rename does not; clearing the chat empties it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/api/sessions', () => ({
  getSessions: vi.fn(),
  getSession: vi.fn(),
  createSession: vi.fn(() => Promise.resolve({})),
  updateSession: vi.fn(() => Promise.resolve({ ok: true })),
  deleteSession: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  setSessionFlags: vi.fn(),
  branchSession: vi.fn(),
}));

import type { ChatMessage } from '@/types/chat';
import type { Session } from '@/types/session';
import { useSessionStore } from './sessionStore';

const SID = 'sess-last';
const FIRST = '2026-12-05T10:00:00Z';
const REPLY = '2026-12-05T10:00:09Z';
const live: Session = {
  id: SID, title: 'T', customTitle: false, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
  segments: [], chatHistory: [], speakerNames: {},
};
const msg = (id: string, role: ChatMessage['role'], timestamp: string): ChatMessage => ({ id, role, content: id, timestamp });
const lastMessageAt = () => useSessionStore.getState().sessions.find((s) => s.id === SID)?.lastMessageAt;

beforeEach(() => {
  vi.useFakeTimers();
  useSessionStore.setState({
    currentSessionId: SID,
    liveSessions: { [SID]: live },
    sessions: [{
      id: SID, title: 'T', date: FIRST, segmentCount: 0, chatCount: 0, workspacePath: '',
      pinned: false, archived: false, createdAt: '2026-12-01T08:00:00Z', lastMessageAt: '',
    }],
  });
});

afterEach(() => {
  vi.useRealTimers();
  useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
});

describe('Last message of a session row', () => {
  it('moves with new messages, not with a rename, and empties with the chat', () => {
    const store = useSessionStore.getState();
    store.syncChatHistory(SID, [msg('u1', 'user', FIRST), msg('a1', 'assistant', REPLY)]);
    expect(lastMessageAt()).toBe(REPLY);

    store.updateSessionTitle(SID, 'Renamed', true);
    expect(lastMessageAt()).toBe(REPLY);
    expect(useSessionStore.getState().sessions[0]?.createdAt).toBe('2026-12-01T08:00:00Z');

    store.clearChat(SID);
    expect(lastMessageAt()).toBe('');
  });
});
