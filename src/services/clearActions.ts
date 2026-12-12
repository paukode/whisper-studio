/**
 * Clear a session's chat or transcript, after the user confirms it. Neither
 * can be undone: the server drops every kept version of the chat, and a
 * cleared transcript is saved empty. The chat's Clear button, the transcript's
 * Clear button and the Mac app's Record > Clear Transcript use these. The
 * typed /clear command is its own confirmation and clears at once.
 */
import { dialogConfirm } from '@/stores/uiStore';
import { getChatStore, getTranscriptionStore } from '@/stores/sessionRuntimes';
import { clearConversation } from '@/hooks/chatStream/clearConversation';

/** Resolves to whether the chat was cleared. An empty chat clears with no
 *  question (Clear also frees a session the server still counts as busy). */
export async function confirmClearChat(sessionId: string): Promise<boolean> {
  if (getChatStore(sessionId).getState().messages.length > 0) {
    const ok = await dialogConfirm({
      title: 'Clear chat?',
      message:
        'Remove all the messages of this session? You cannot undo this. The files of the workspace do not change.',
      danger: true,
      confirmText: 'Clear',
    });
    if (ok !== true) return false;
  }
  return clearConversation(sessionId);
}

/** `sessionId` is the session in view when the user asked: the store is
 *  read before the question, so a session switch during it clears nothing
 *  else. Resolves to whether the transcript was cleared. */
export async function confirmClearTranscript(sessionId: string | null): Promise<boolean> {
  const store = getTranscriptionStore(sessionId);
  if (store.getState().segments.length === 0) return false;
  const ok = await dialogConfirm({
    title: 'Clear transcript?',
    message: 'Remove all the lines of the transcript of this session? You cannot undo this.',
    danger: true,
    confirmText: 'Clear',
  });
  if (ok !== true) return false;
  store.getState().clearSegments();
  return true;
}
