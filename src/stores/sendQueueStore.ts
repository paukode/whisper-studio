import { create } from 'zustand';

/**
 * Per-session queue of messages composed while a turn is streaming.
 *
 * A send during a running turn is QUEUED, not folded into it: its payload is
 * resolved at enqueue time into a `run` closure (the composer is cleared then),
 * and the closure starts a fresh turn when the queue drains. The queue drains
 * one message per turn end (natural finish, ESC, or a push send's stop), so the
 * messages run in order. A push send jumps the queue (enqueueFront) and stops
 * the current turn so its message starts at once.
 *
 * `run` is a live closure, so this store holds runtime state only (never
 * persisted). `text` is what the composer showed, for the queued bubbles at
 * the end of the chat (QueuedMessages), where Send now promotes one.
 */
export interface QueuedMessage {
  id: string;
  text: string;
  run: () => void;
}

interface SendQueueState {
  bySession: Record<string, QueuedMessage[]>;
  /** Add to the back: it runs after everything already queued. */
  enqueue: (sessionId: string, msg: QueuedMessage) => void;
  /** Add to the front: a push send runs before the rest. */
  enqueueFront: (sessionId: string, msg: QueuedMessage) => void;
  /** Remove and return the next message to run, or undefined when empty. */
  dequeue: (sessionId: string) => QueuedMessage | undefined;
  /** Move one queued message to the front: its Send now runs it next. */
  promote: (sessionId: string, id: string) => void;
  /** Drop one queued message (its bubble's remove button). */
  remove: (sessionId: string, id: string) => void;
  /** Drop every queued message for a session. */
  clear: (sessionId: string) => void;
}

export const useSendQueueStore = create<SendQueueState>((set, get) => ({
  bySession: {},

  enqueue: (sessionId, msg) =>
    set((s) => ({
      bySession: { ...s.bySession, [sessionId]: [...(s.bySession[sessionId] ?? []), msg] },
    })),

  enqueueFront: (sessionId, msg) =>
    set((s) => ({
      bySession: { ...s.bySession, [sessionId]: [msg, ...(s.bySession[sessionId] ?? [])] },
    })),

  dequeue: (sessionId) => {
    const queue = get().bySession[sessionId];
    if (!queue || queue.length === 0) return undefined;
    const [next, ...rest] = queue;
    set((s) => ({ bySession: { ...s.bySession, [sessionId]: rest } }));
    return next;
  },

  promote: (sessionId, id) =>
    set((s) => {
      const queue = s.bySession[sessionId] ?? [];
      const msg = queue.find((m) => m.id === id);
      if (!msg) return s;
      return { bySession: { ...s.bySession, [sessionId]: [msg, ...queue.filter((m) => m !== msg)] } };
    }),

  remove: (sessionId, id) =>
    set((s) => ({
      bySession: {
        ...s.bySession,
        [sessionId]: (s.bySession[sessionId] ?? []).filter((m) => m.id !== id),
      },
    })),

  clear: (sessionId) =>
    set((s) => {
      if (!s.bySession[sessionId]) return s;
      const next = { ...s.bySession };
      delete next[sessionId];
      return { bySession: next };
    }),
}));
