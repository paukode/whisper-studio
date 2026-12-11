/**
 * Clear and Reset session: the two ways a session lets go of its turn.
 *
 * ONE path each, for every control that offers it (the Clear button and
 * /clear; the More menu's Reset session), so none of them can leave a card on
 * screen whose turn is gone. A card left behind kept its buttons: it showed
 * on the empty session, and a click on it later resumed a turn nobody saw.
 */
import { clearVersions, resetChatSession } from '@/api/sessions';
import { getChatStore } from '@/stores/sessionRuntimes';
import { noteServerHoldsHistory, useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { toError } from '@/utils/toError';
import { killSessionStream } from './streamControl';
import { dropWaitingCards } from './waitingCards';

/**
 * End the server side of the session's turn (stream slot, paused turn,
 * approval cards, queued notes) and drop its approval cards here. Resolves to
 * whether the server confirmed it. The cards go either way: the server
 * refuses to run a card of a reset turn.
 */
export async function resetSession(sessionId: string): Promise<boolean> {
  dropWaitingCards(sessionId);
  try {
    await resetChatSession(sessionId);
    return true;
  } catch (err) {
    console.warn('Session reset failed:', toError(err).message);
    return false;
  }
}

/**
 * Reset a session the server still counts as busy (a turn whose connection
 * was lost) and say how it went. Offered on the "session is busy" toast.
 * Deletes no messages.
 */
export async function resetStuckSession(sessionId: string): Promise<void> {
  const { addToast } = useUIStore.getState();
  if (await resetSession(sessionId)) {
    addToast({ type: 'success', message: 'Session reset. You can send a new message now.', duration: 4000, persist: false });
  } else {
    addToast({ type: 'error', message: 'Could not reset the session.', duration: 4000 });
  }
}

/**
 * Empty the session's conversation: stop a running turn (and the commands it
 * started), end every card it waits on, and empty the transcript. The server
 * empties it too, with every kept version of its messages
 * (server/infrastructure/session_versions_routes.py clear), so no old version
 * comes back as a version of the next first message. The files stay as they
 * are. Resolves to whether the chat was cleared.
 */
export async function clearConversation(sessionId: string): Promise<boolean> {
  killSessionStream(sessionId);
  let cleared: Awaited<ReturnType<typeof clearVersions>>;
  try {
    cleared = await clearVersions(sessionId);
  } catch (err) {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Could not clear the chat: ${toError(err).message}`,
      duration: 6000,
    });
    return false;
  }
  const chat = getChatStore(sessionId).getState();
  chat.clearMessages();
  chat.setHistory(cleared.chat_history, cleared.forks, cleared.history_rev);
  useSessionStore.getState().clearChat(sessionId);
  noteServerHoldsHistory(sessionId);
  if (!(await resetSession(sessionId))) {
    useUIStore.getState().addToast({
      type: 'error',
      message: 'The chat is clear, but the server did not confirm it. Use Reset session if the next message says the session is busy.',
      duration: 6000,
    });
  }
  return true;
}
