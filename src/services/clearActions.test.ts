/**
 * The chat and transcript clears ask first, and do nothing on Cancel.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { dialogConfirm, clearConversation } = vi.hoisted(() => ({
  dialogConfirm: vi.fn(),
  clearConversation: vi.fn(async () => true),
}));
vi.mock('@/stores/uiStore', async (orig) => ({
  ...(await orig<typeof import('@/stores/uiStore')>()),
  dialogConfirm,
}));
vi.mock('@/hooks/chatStream/clearConversation', () => ({ clearConversation }));

import { confirmClearChat, confirmClearTranscript } from './clearActions';
import { getChatStore, getTranscriptionStore } from '@/stores/sessionRuntimes';
import type { ChatMessage } from '@/types/chat';
import type { TranscriptSegment } from '@/types/session';

const SID = 'clear-test';
const segment = { id: 's1', text: 'hello', speaker: 'A', start: 0, end: 1 } as unknown as TranscriptSegment;
const message = { id: 'm1', role: 'user', content: 'hi' } as unknown as ChatMessage;

beforeEach(() => {
  dialogConfirm.mockReset();
  clearConversation.mockClear();
  getTranscriptionStore(SID).getState().clearSegments();
  getChatStore(SID).setState({ messages: [] });
});
afterEach(() => vi.restoreAllMocks());

describe('confirmClearTranscript', () => {
  it('asks, and keeps the lines on Cancel', async () => {
    getTranscriptionStore(SID).getState().addSegment(segment);
    dialogConfirm.mockResolvedValue(null);
    expect(await confirmClearTranscript(SID)).toBe(false);
    expect(dialogConfirm).toHaveBeenCalledTimes(1);
    expect(getTranscriptionStore(SID).getState().segments).toHaveLength(1);
  });

  it('clears the lines on Clear', async () => {
    getTranscriptionStore(SID).getState().addSegment(segment);
    dialogConfirm.mockResolvedValue(true);
    expect(await confirmClearTranscript(SID)).toBe(true);
    expect(getTranscriptionStore(SID).getState().segments).toHaveLength(0);
  });

  it('does not ask when the transcript is empty', async () => {
    expect(await confirmClearTranscript(SID)).toBe(false);
    expect(dialogConfirm).not.toHaveBeenCalled();
  });
});

describe('confirmClearChat', () => {
  it('asks, and clears nothing on Cancel', async () => {
    getChatStore(SID).setState({ messages: [message] });
    dialogConfirm.mockResolvedValue(null);
    expect(await confirmClearChat(SID)).toBe(false);
    expect(clearConversation).not.toHaveBeenCalled();
  });

  it('clears the chat on Clear', async () => {
    getChatStore(SID).setState({ messages: [message] });
    dialogConfirm.mockResolvedValue(true);
    expect(await confirmClearChat(SID)).toBe(true);
    expect(clearConversation).toHaveBeenCalledWith(SID);
  });

  it('clears an empty chat with no question', async () => {
    await confirmClearChat(SID);
    expect(dialogConfirm).not.toHaveBeenCalled();
    expect(clearConversation).toHaveBeenCalledWith(SID);
  });
});
