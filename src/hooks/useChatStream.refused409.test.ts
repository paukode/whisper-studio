/**
 * A fresh send the server refuses with 409 (the session already runs a
 * turn) was not taken: its bubble goes, so the text shows one time, in the
 * composer that gets it back (ChatInput).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/types/chat';

vi.mock('./chatStream/clearConversation', () => ({ resetStuckSession: vi.fn(() => Promise.resolve()) }));

vi.mock('@/api/sessions', () => ({
  getSessions: vi.fn(),
  getSession: vi.fn(),
  createSession: vi.fn(),
  updateSession: vi.fn().mockResolvedValue({ ok: true, stale: false }),
  deleteSession: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  setSessionFlags: vi.fn(),
  branchSession: vi.fn(),
}));

import { sendChatTurn } from './useChatStream';
import { dropRuntime, getRuntime, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { resetStuckSession } from './chatStream/clearConversation';
import { loadedSessions } from '@/test/loadedSessions';

function refuse(body: Record<string, unknown>) {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    new Response(JSON.stringify(body), { status: 409, headers: { 'Content-Type': 'application/json' } }),
  );
}

const busyToast = () => useUIStore.getState().toasts.find((t) => t.key === 'parallel-409');

const SID = 'refused-409';
const LOADED: ChatMessage[] = [
  { id: 'u1', role: 'user', content: 'build it', timestamp: '2026-12-07T10:00:00Z' },
  { id: 'a1', role: 'assistant', content: 'Started.', timestamp: '2026-12-07T10:00:01Z' },
];

describe('a fresh send refused with 409', () => {
  beforeEach(() => {
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    useSessionStore.setState({ currentSessionId: SID, sessions: [], liveSessions: loadedSessions(SID) });
    useUIStore.setState({ toasts: [], toastQueue: [] });
    const entry = getRuntime(SID);
    entry.chat.getState().setHistory(LOADED, {}, 2);
    entry.hydrated = true;
  });
  afterEach(() => vi.restoreAllMocks());

  it('removes its bubble and leaves the rows before it', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ error: 'This session already has a response in progress.' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      }),
    );

    expect(await sendChatTurn('one more thing', { sessionId: SID })).toBe(false);

    const chat = getRuntime(SID).chat.getState();
    expect(chat.messages.map((m) => m.id)).toEqual(['u1', 'a1']);
    expect(chat.messages.some((m) => m.content === 'one more thing')).toBe(false);
    expect(chat.isStreaming).toBe(false);
  });

  it('offers Reset session on a busy session, for that session', async () => {
    refuse({ error: 'That card does not belong to the current turn.' });
    await sendChatTurn('one more thing', { sessionId: SID });
    const action = busyToast()?.action;
    expect(action?.label).toBe('Reset session');
    action!.run();
    expect(resetStuckSession).toHaveBeenCalledWith(SID);
  });

  it('offers no reset when the server refused the turn for a reason', async () => {
    refuse({ error: 'Switch to a cloud model.', error_code: 'LOCAL_MODE_CLOUD_MODEL' });
    await sendChatTurn('one more thing', { sessionId: SID });
    expect(busyToast()?.message).toBe('Switch to a cloud model.');
    expect(busyToast()?.action).toBeUndefined();
  });
});
