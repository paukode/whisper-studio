/**
 * Catch up on the rows the app event channel missed while it was down.
 *
 * The channel (sessionRuntimes.openEventChannel) delivers rows the server
 * stores between turns: a turn-end summary, agent and task reports, session
 * messages. The server sends each one time. A row sent while the channel was
 * down never arrives, and the server builds a turn from the history this
 * window sends (server/chat/routes.py), so the next send would go out
 * without it. A summary or a report does not raise history_rev, so the
 * server cannot refuse such a send as stale.
 *
 * So each open chat gets a recovery when the channel drops: a promise that
 * settles once the chat was loaded again after the channel came back
 * (reloadHistory: one full read, rows changed here are kept, and a chat with
 * no local changes is not saved). A fresh send in that chat waits for it
 * before the composer clears its text and before the user row is added. A
 * recovery that fails, or that does not finish within RECOVERY_WAIT_MS (the
 * channel stays down), refuses the send with a toast and the text stays in
 * the composer. The next send tries the load again.
 *
 * Two sends do not wait:
 * - a runtime wake (backgroundWake): it starts from a channel frame, so the
 *   channel is up, and nothing in the composer is at stake;
 * - a continuation (an approval, question or folder answer): it resumes a
 *   turn the server holds paused, and an answer must not block on a
 *   reconnect. A send that replaces a turn still streaming does not wait
 *   either: the recovery runs once that chat is quiet.
 */
import { getChatStore } from './sessionRuntimes';
import { reloadHistory } from './sessionStore';
import { useUIStore } from './uiStore';

/** How long a send waits for the recovery of its chat. */
export const RECOVERY_WAIT_MS = 10_000;

type State = 'waiting' | 'running' | 'failed';

interface Recovery {
  promise: Promise<void>;
  resolve: () => void;
  reject: (err: unknown) => void;
  state: State;
}

const recoveries = new Map<string, Recovery>();
/** 'never' until the channel first opened: no row could be missed before. */
let channel: 'never' | 'up' | 'down' = 'never';
let disconnectGeneration = 0;

function newRecovery(): Recovery {
  let resolve: () => void = () => {};
  let reject: (err: unknown) => void = () => {};
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  // A failure is read by the sends that wait; with none waiting it is not
  // an unhandled rejection.
  promise.catch(() => {});
  return { promise, resolve, reject, state: 'waiting' };
}

/** The channel dropped (an error, or a recycle closed it): every chat in
 *  `sessionIds` needs a recovery before its next fresh send. */
export function markChannelDown(sessionIds: Iterable<string>): void {
  if (channel !== 'down') disconnectGeneration++;
  channel = 'down';
  for (const sid of sessionIds) {
    const entry = recoveries.get(sid);
    if (!entry || entry.state === 'failed') recoveries.set(sid, newRecovery());
  }
}

/** The channel is open again: load each chat in `sessionIds` again. */
export function recoverOnReconnect(sessionIds: Iterable<string>): void {
  channel = 'up';
  for (const sid of sessionIds) run(sid);
}

/** Resolves once the chat is not streaming and runs no versions operation:
 *  reloadHistory does nothing until then. */
function whenQuiet(sid: string): Promise<void> {
  const chat = getChatStore(sid);
  const quiet = () => !chat.getState().isStreaming && !chat.getState().versionsBusy;
  if (quiet()) return Promise.resolve();
  return new Promise((resolve) => {
    const unsub = chat.subscribe(() => {
      if (!quiet()) return;
      unsub();
      resolve();
    });
  });
}

function run(sid: string): Recovery {
  let entry = recoveries.get(sid);
  if (!entry || entry.state === 'failed') {
    entry = newRecovery();
    recoveries.set(sid, entry);
  }
  if (entry.state === 'running') return entry;
  entry.state = 'running';
  const mine = entry;
  // Keep one waiter promise and serialize reads: an older response must
  // neither release the send nor overwrite the history from a newer read.
  async function load(): Promise<void> {
    while (recoveries.get(sid) === mine) {
      if (channel !== 'up') {
        mine.state = 'waiting'; // The next open resumes this recovery.
        return;
      }
      const generation = disconnectGeneration;
      try {
        await whenQuiet(sid);
        if (generation !== disconnectGeneration) continue;
        // A turn or versions operation can still make the load skip.
        if (!(await reloadHistory(sid)) || generation !== disconnectGeneration) continue;
      } catch (err) {
        if (generation !== disconnectGeneration) continue;
        console.warn('Failed to load the chat again after a reconnect:', err);
        mine.state = 'failed';
        mine.reject(err);
        return;
      }
      recoveries.delete(sid);
      mine.resolve();
      return;
    }
  }
  void load();
  return mine;
}

function refuse(): false {
  useUIStore.getState().addToast({
    type: 'error',
    message: 'Not sent: the chat is reconnecting and may miss new messages. Your text is kept. Try again in a moment.',
    duration: 5000,
    key: 'reconnect-recovery',
    source: 'chat',
  });
  return false;
}

/**
 * Wait until the chat holds what the channel missed. True when a fresh send
 * may go out now; false (with a toast) when it must not, and the caller
 * keeps the text. Returns at once for a chat with nothing to recover and for
 * a chat whose turn is running or waits on an approval (that send replaces
 * or continues it).
 */
export async function awaitRecovery(sessionId: string | null | undefined): Promise<boolean> {
  if (!sessionId) return true;
  let entry = recoveries.get(sessionId);
  if (!entry && channel === 'down') {
    // A chat opened while the channel was down: its load is older than any
    // row the channel misses from now on.
    entry = newRecovery();
    recoveries.set(sessionId, entry);
  }
  if (!entry) return true;
  const chat = getChatStore(sessionId).getState();
  if (chat.isStreaming || chat.currentApproval !== null) return true;
  // A recovery left waiting (its chat was not open when the channel came
  // back) or failed starts again now.
  if (entry.state !== 'running' && channel === 'up') entry = run(sessionId);
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<boolean>((resolve) => {
    timer = setTimeout(() => resolve(false), RECOVERY_WAIT_MS);
  });
  const ok = await Promise.race([entry.promise.then(() => true, () => false), timeout]);
  clearTimeout(timer);
  return ok || refuse();
}

/** The chat's runtime went away: its next open loads the whole chat again,
 *  so a recovery for it has nothing left to do. */
export function forgetRecovery(sessionId: string): void {
  recoveries.get(sessionId)?.resolve();
  recoveries.delete(sessionId);
}

/** Test hook: forget every recovery and the channel state. */
export function _resetRecoveries(): void {
  recoveries.clear();
  channel = 'never';
  disconnectGeneration++;
}
