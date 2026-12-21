import React from 'react';
import { useActiveChatStore, getChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useSendQueueStore, type QueuedMessage } from '@/stores/sendQueueStore';
import { killSessionStream } from '@/hooks/chatStream/streamControl';

// Stable empty array so the queue selector does not churn a new reference
// each render for a session with nothing queued.
const EMPTY_QUEUE: QueuedMessage[] = [];

/**
 * Send now: the message runs at once. While a turn runs, it moves to the
 * front of the queue and the turn stops; the composer's drain then starts it
 * as the next turn (what the stopped turn did stays in the chat). With no
 * turn running there is nothing to stop, so it runs directly.
 */
export function sendQueuedNow(sessionId: string, id: string): void {
  const queue = useSendQueueStore.getState();
  if (getChatStore(sessionId).getState().isStreaming) {
    queue.promote(sessionId, id);
    killSessionStream(sessionId);
    return;
  }
  const msg = queue.bySession[sessionId]?.find((m) => m.id === id);
  if (!msg) return;
  queue.remove(sessionId, id);
  msg.run();
}

/**
 * The user's messages that wait at the end of the chat, as user bubbles with
 * a dashed edge (not part of the transcript yet):
 *
 * - Sent into this turn: a message folded into the running turn (/goal while
 *   a turn streams) that the model has not read yet. The stream's
 *   midturn_read frame moves it into the transcript where the model reads it.
 * - Queued: a message sent while a turn runs (sendQueueStore). It starts as a
 *   new turn when the running one ends, in order. Send now stops the running
 *   turn and starts it at once; the remove button drops it.
 */
export const QueuedMessages: React.FC = () => {
  const notes = useActiveChatStore((s) => s.pendingMidTurn);
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const queued = useSendQueueStore((s) => (sessionId ? s.bySession[sessionId] : undefined) ?? EMPTY_QUEUE);

  return (
    <>
      {notes.map((note) => (
        <div key={note.timestamp} className="chat-msg-wrap user-wrap pending-note">
          <div className="chat-msg user">
            <div style={{ whiteSpace: 'pre-wrap' }}>{note.content}</div>
          </div>
          <div
            className="queued-msg-bar"
            title="The assistant reads this right away while it is still thinking, else after its current step, then answers it below."
          >
            <span className="queued-msg-label">Sent to this turn</span>
          </div>
        </div>
      ))}
      {sessionId &&
        queued.map((m) => (
          <div key={m.id} className="chat-msg-wrap user-wrap pending-note queued-msg">
            <div className="chat-msg user">
              <div style={{ whiteSpace: 'pre-wrap' }}>{m.text}</div>
            </div>
            <div className="queued-msg-bar">
              <span
                className="queued-msg-label"
                title="Starts as a new turn when the current one ends."
              >
                Queued
              </span>
              <button
                type="button"
                className="queued-msg-send"
                title="Stop the current turn and send this now (Cmd+Enter in the box)"
                onClick={() => sendQueuedNow(sessionId, m.id)}
              >
                Send now
              </button>
              <button
                type="button"
                className="queued-msg-remove"
                aria-label="Remove queued message"
                title="Remove from the queue"
                onClick={() => useSendQueueStore.getState().remove(sessionId, m.id)}
              >
                ×
              </button>
            </div>
          </div>
        ))}
    </>
  );
};
