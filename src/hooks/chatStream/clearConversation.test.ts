import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/api/sessions', () => ({
  resetChatSession: vi.fn().mockResolvedValue({ reset: true }),
  clearVersions: vi.fn(),
  updateSession: vi.fn().mockResolvedValue({ ok: true }),
}));
vi.mock('./streamControl', () => ({ killSessionStream: vi.fn() }));

import { clearVersions, resetChatSession, updateSession } from '@/api/sessions';
import { getChatStore } from '@/stores/sessionRuntimes';
import { noteServerHolds, useSessionStore } from '@/stores/sessionStore';
import type { PendingApproval } from '@/stores/chatStore';
import { useUIStore } from '@/stores/uiStore';
import { clearConversation, resetSession } from './clearConversation';
import { killSessionStream } from './streamControl';

const SID = 'clear-sess';
const chat = () => getChatStore(SID).getState();

function card(toolUseId: string): PendingApproval {
  return {
    sessionId: SID,
    toolUseId,
    action: 'Bash',
    category: 'cli',
    summary: 'echo b >> two.txt',
  } as PendingApproval;
}

beforeEach(() => {
  vi.mocked(resetChatSession).mockReset().mockResolvedValue({ reset: true });
  vi.mocked(clearVersions).mockReset().mockResolvedValue({
    chat_history: [],
    forks: {},
    history_rev: 4,
    report: { undone: [], redone: [], skipped: [] },
  });
  vi.mocked(killSessionStream).mockClear();
  chat().clearMessages();
  chat().dropApprovals();
  chat().setMessages([{ role: 'user', content: 'Run echo b.', timestamp: 't1' }]);
  chat().enqueueApproval(card('call-1'));
  chat().enqueueApproval(card('call-2'));
});

describe('clearConversation', () => {
  it('stops the turn, ends every card here and on the server, and empties the chat', async () => {
    expect(chat().currentApproval?.toolUseId).toBe('call-1');

    await clearConversation(SID);

    expect(killSessionStream).toHaveBeenCalledWith(SID);
    expect(chat().messages).toEqual([]);
    expect(chat().currentApproval).toBeNull();
    expect(chat().approvalQueue).toEqual([]);
    expect(resetChatSession).toHaveBeenCalledWith(SID);
  });

  it('empties the chat on the server too, with every kept version, and takes its version count', async () => {
    chat().setHistory(chat().messages, { u1: { pos: 2, count: 2, siblings: ['u0', 'u1'] } }, 3);

    await clearConversation(SID);

    expect(clearVersions).toHaveBeenCalledWith(SID);
    expect(chat().forks).toEqual({});
    expect(chat().historyRev).toBe(4);
  });

  it.each([false, true])('does not acknowledge a rename or resend clean metadata (renamed: %s)', async (renamed) => {
    vi.mocked(updateSession).mockClear();
    useSessionStore.setState({ liveSessions: { [SID]: {
      id: SID, title: 'Plan', customTitle: true, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
      chatHistory: chat().messages, segments: [], speakerNames: {},
    } } });
    noteServerHolds(SID);
    if (renamed) useSessionStore.getState().updateSessionTitle(SID, 'Revised plan', true);
    await clearConversation(SID);
    await useSessionStore.getState().saveSession(SID);
    if (renamed) expect(updateSession).toHaveBeenCalledWith(SID, expect.objectContaining({
      title: 'Revised plan', chatHistory: [], historyRev: 4,
    }));
    else expect(updateSession).not.toHaveBeenCalled();
    useSessionStore.getState().dropLiveSession(SID);
  });

  it('keeps the chat and says so when the server cannot clear it', async () => {
    vi.mocked(clearVersions).mockRejectedValue(new Error('offline'));
    const addToast = vi.spyOn(useUIStore.getState(), 'addToast');

    await clearConversation(SID);

    expect(chat().messages).toHaveLength(1);
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ type: 'error' }));
  });

  it('says so when the server does not confirm, and the cards still go', async () => {
    vi.mocked(resetChatSession).mockRejectedValue(new Error('offline'));
    const addToast = vi.spyOn(useUIStore.getState(), 'addToast');

    await clearConversation(SID);

    expect(chat().currentApproval).toBeNull();
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ type: 'error' }));
  });
});

describe('resetSession', () => {
  it('drops the cards and keeps the messages', async () => {
    expect(await resetSession(SID)).toBe(true);
    expect(chat().currentApproval).toBeNull();
    expect(chat().approvalQueue).toEqual([]);
    expect(chat().messages).toHaveLength(1);
  });

  it('resolves false when the server call fails', async () => {
    vi.mocked(resetChatSession).mockRejectedValue(new Error('offline'));
    expect(await resetSession(SID)).toBe(false);
    expect(chat().currentApproval).toBeNull();
  });
});
