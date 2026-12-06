import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('../useChatStream', () => ({ sendChatTurn: vi.fn().mockResolvedValue(true) }));
vi.mock('./workspaceFileTurn', () => ({ sendWithWorkspaceRefs: vi.fn() }));
vi.mock('./versions', () => ({ runVersionsCut: vi.fn().mockResolvedValue(true) }));

import { getChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import type { ChatMessage } from '@/types/chat';
import { sendChatTurn } from '../useChatStream';
import { runVersionsCut } from './versions';
import { sendWithWorkspaceRefs } from './workspaceFileTurn';
import { resendUserMessage } from './resend';

const SID = 'resend-sess';
const chat = () => getChatStore(SID).getState();
const answer: ChatMessage = { id: 'a1', role: 'assistant', content: 'An answer.', timestamp: 't2' };

function withQuestion(question: Partial<ChatMessage>): void {
  chat().setMessages([{ id: 'q1', role: 'user', content: 'Summarize this file.', timestamp: 't1', ...question }, answer]);
}

/** The id the edit operation gave the new version. */
const newHeadId = () => {
  const [, op, body] = vi.mocked(runVersionsCut).mock.calls[0];
  expect(op).toBe('edit');
  expect(body.row_id).toBe('q1');
  expect(typeof body.new_head_id).toBe('string');
  expect(body.new_head_id).not.toBe('q1');
  return body.new_head_id;
};

beforeEach(() => {
  useSessionStore.setState({ currentSessionId: SID });
  vi.mocked(sendChatTurn).mockClear();
  vi.mocked(sendWithWorkspaceRefs).mockClear();
  vi.mocked(runVersionsCut).mockClear();
  vi.mocked(runVersionsCut).mockResolvedValue(true);
});

describe('resendUserMessage', () => {
  it('keeps the message as a version, then sends it again with its uploaded files as the new version', async () => {
    withQuestion({ attachmentIds: ['att1'], attachmentNames: ['big.pdf'] });
    await resendUserMessage(0);

    expect(runVersionsCut).toHaveBeenCalledTimes(1);
    expect(vi.mocked(runVersionsCut).mock.calls[0][0]).toBe(SID);
    expect(sendChatTurn).toHaveBeenCalledWith('Summarize this file.', {
      attachmentIds: ['att1'],
      attachmentNames: ['big.pdf'],
      sessionId: SID,
      rowId: newHeadId(),
    });
  });

  it('keeps the new version as a row when the send is refused before it adds one', async () => {
    chat().setMessages([{ id: 'q1', role: 'user', content: 'Summarize this file.', timestamp: 't1' }]);
    vi.mocked(sendChatTurn).mockResolvedValueOnce(false);
    await resendUserMessage(0, 'Summarize it in one line.');

    const head = chat().messages.find((m) => m.id === newHeadId());
    expect(head?.role).toBe('user');
    expect(head?.content).toBe('Summarize it in one line.');
  });

  it('adds no second row when the refused send already added the new version', async () => {
    withQuestion({});
    vi.mocked(sendChatTurn).mockImplementationOnce(async (text, opts) => {
      chat().addMessage({ id: opts?.rowId, role: 'user', content: text, timestamp: 't3' });
      return false;
    });
    await resendUserMessage(0);

    expect(chat().messages.filter((m) => m.id === newHeadId())).toHaveLength(1);
  });

  it('sends an edited text in place of the original', async () => {
    withQuestion({});
    await resendUserMessage(0, 'Summarize it in one line.');
    expect(vi.mocked(sendChatTurn).mock.calls[0][0]).toBe('Summarize it in one line.');
  });

  it('sends nothing when the operation did not run (cancelled, or refused)', async () => {
    vi.mocked(runVersionsCut).mockResolvedValue(false);
    withQuestion({});
    await resendUserMessage(0, 'Other words.');
    expect(sendChatTurn).not.toHaveBeenCalled();
    expect(sendWithWorkspaceRefs).not.toHaveBeenCalled();
  });

  it('uploads the workspace files again when their upload never finished, keeping the uploaded ones', async () => {
    withQuestion({
      attachmentIds: ['up1'],
      attachmentNames: ['notes.txt', 'big.pdf', 'src/'],
      workspaceRefs: [{ path: 'docs/big.pdf' }, { path: 'src', folder: true }],
    });
    await resendUserMessage(0);

    expect(sendWithWorkspaceRefs).toHaveBeenCalledWith(SID, 'Summarize this file.', {
      refs: [{ path: 'docs/big.pdf' }, { path: 'src', folder: true }],
      attachmentIds: ['up1'],
      attachmentNames: ['notes.txt'],
      rowId: newHeadId(),
    });
    expect(sendChatTurn).not.toHaveBeenCalled();
  });

  it('never sends a message without a file it names: it says so before anything changes', async () => {
    const addToast = vi.spyOn(useUIStore.getState(), 'addToast');
    withQuestion({ attachmentNames: ['big.pdf'] });
    await resendUserMessage(0);

    expect(runVersionsCut).not.toHaveBeenCalled();
    expect(sendChatTurn).not.toHaveBeenCalled();
    expect(sendWithWorkspaceRefs).not.toHaveBeenCalled();
    expect(chat().messages).toHaveLength(2);
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ type: 'error', message: expect.stringContaining('big.pdf') }));
    addToast.mockRestore();
  });
});
