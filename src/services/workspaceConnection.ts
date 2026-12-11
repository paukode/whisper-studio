/**
 * Workspace connection state shared by every control that changes it.
 *
 * Disconnect is optimistic: the UI lets go of the workspace the moment it is
 * clicked, and the POST follows. It used to wait for the POST first, with no
 * timeout and no feedback, so whenever the request could not be served at once
 * (queued behind the browser's six-per-origin connection cap while turns
 * stream, or behind a busy event loop) the button looked dead and a second
 * click queued a second request. The server does the same thing instantly and
 * never stops the running turn, so there is nothing to wait for.
 *
 * Three rules keep the optimistic state honest:
 *  - single flight: while one disconnect is in flight, another call returns it;
 *  - a connect waits for a pending disconnect (settleWorkspaceOps), so the
 *    server always sees them in the order the user made them;
 *  - a status answer requested before the workspace last changed is dropped
 *    (syncWorkspaceStatus), so a focus resync that was already in flight can
 *    not bring a disconnected workspace back on screen.
 * A failure is never swallowed: it is logged, shown as a toast, and the UI is
 * re-synced from /api/workspace/status, which is authoritative.
 */
import { post } from '@/api/client';
import { useUIStore } from '@/stores/uiStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';

/** Budget for the disconnect request. The server answers in about a
 *  millisecond; this long means the request never reached it. */
const DISCONNECT_TIMEOUT_MS = 10_000;

/** Show the notes a successful connect came back with (the server replaced
 *  a damaged workspace config file). The connect held; each note is a
 *  warning toast, never dropped. */
export function reportConnectWarnings(warnings: string[] | undefined): void {
  for (const warning of warnings ?? []) {
    console.warn('Workspace connect warning:', warning);
    useUIStore.getState().addToast({ type: 'warning', message: warning, duration: 6000 });
  }
}

interface DisconnectResponse {
  disconnected?: boolean;
  /** Teardown steps that failed on the server; the disconnect itself held. */
  warnings?: string[];
}

let pendingDisconnect: Promise<void> | null = null;

/** Resolves once no disconnect is in flight. Every connect awaits it before
 *  sending its own POST, so a quick reconnect can never be overtaken by the
 *  disconnect that preceded it. */
export function settleWorkspaceOps(): Promise<void> {
  return pendingDisconnect ?? Promise.resolve();
}

/** Disconnect the workspace now. The UI updates synchronously; the returned
 *  promise settles when the server has answered (or the failure is shown). */
export function disconnectWorkspace(): Promise<void> {
  if (pendingDisconnect) return pendingDisconnect;
  useUIStore.getState().setWsConnected(false);
  useWorkspaceStore.getState().closeCleanTabs();
  pendingDisconnect = (async () => {
    const failure = await requestDisconnect();
    pendingDisconnect = null;
    if (failure) await reportFailure(failure);
  })();
  return pendingDisconnect;
}

async function requestDisconnect(): Promise<string | null> {
  const signal = AbortSignal.timeout(DISCONNECT_TIMEOUT_MS);
  try {
    const data = await post<DisconnectResponse>('/api/workspace/disconnect', undefined, { signal });
    for (const warning of data?.warnings ?? []) {
      console.warn('Workspace disconnect warning:', warning);
      useUIStore.getState().addToast({
        type: 'warning',
        message: `Workspace disconnected, but: ${warning}`,
        duration: 6000,
      });
    }
    return null;
  } catch (err) {
    console.warn('Workspace disconnect failed:', err);
    if (signal.aborted) {
      return `the server did not answer within ${DISCONNECT_TIMEOUT_MS / 1000} s`;
    }
    return err instanceof Error ? err.message : String(err);
  }
}

async function reportFailure(reason: string): Promise<void> {
  useUIStore.getState().addToast({
    type: 'error',
    message: `Could not disconnect the workspace: ${reason}`,
    duration: 6000,
  });
  try {
    await syncWorkspaceStatus();
  } catch (err) {
    // The server is unreachable: the focus resync in AppShell asks again.
    console.warn('Workspace status resync after a failed disconnect failed:', err);
  }
}

export type SyncOutcome = 'applied' | 'unchanged' | 'stale';

/**
 * Apply the server's answer to "which workspace is connected?".
 *
 * Dropped as stale when the workspace changed while the request was in
 * flight (the user's newer choice wins), or when a disconnect was pending at
 * either end of it (the server may have answered before it processed that
 * disconnect). Throws when the server cannot be reached or answers badly, so
 * the caller decides whether to retry.
 */
export async function syncWorkspaceStatus(): Promise<SyncOutcome> {
  const epoch = useUIStore.getState().wsEpoch;
  const startedDuringDisconnect = pendingDisconnect !== null;
  const response = await fetch('/api/workspace/status');
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const data = (await response.json()) as { connected?: boolean; path?: string };
  const ui = useUIStore.getState();
  if (startedDuringDisconnect || pendingDisconnect !== null || ui.wsEpoch !== epoch) {
    return 'stale';
  }
  const path = data.connected && data.path ? data.path : '';
  if (path === ui.wsPath && Boolean(path) === ui.wsConnected) return 'unchanged';
  ui.setWsConnected(Boolean(path), path || undefined);
  return 'applied';
}

/** The folder showSessionFolder was last asked to show, and the queue that
 *  runs its requests one at a time. */
let wantedFolder: string | null = null;
let showQueue: Promise<void> = Promise.resolve();

/**
 * Show a session's folder in the workspace panel: connect it, or disconnect
 * for a session with no folder. The session works in its own folder whatever
 * the panel shows; this only keeps the panel on the folder of the session in
 * view. Requests run in order, and one that a newer request replaced before
 * it ran does nothing, so quick switches end on the last session's folder.
 */
export function showSessionFolder(folder: string): Promise<void> {
  wantedFolder = folder;
  showQueue = showQueue.then(() => (wantedFolder === folder ? applyFolder(folder) : undefined));
  return showQueue;
}

/**
 * Keep an open workspace panel on the folder of the session in view. A closed
 * panel (no folder connected) stays closed: only Open workspace or the
 * composer's folder button opens it. A collapsed panel still follows, so it
 * shows the right folder when it is expanded.
 */
export function followSessionFolder(folder: string): Promise<void> {
  wantedFolder = folder;
  showQueue = showQueue.then(() =>
    wantedFolder === folder && useUIStore.getState().wsConnected ? applyFolder(folder) : undefined,
  );
  return showQueue;
}

async function applyFolder(folder: string): Promise<void> {
  const ui = useUIStore.getState();
  const shown = ui.wsConnected ? ui.wsPath : '';
  if (folder === shown) return;
  if (!folder) {
    await disconnectWorkspace();
    return;
  }
  await settleWorkspaceOps();
  try {
    const data = await post<{ path: string; warnings?: string[] }>('/api/workspace/connect', { path: folder });
    useUIStore.getState().setWsConnected(true, data.path);
    reportConnectWarnings(data.warnings);
  } catch (err) {
    console.warn('Could not show the session folder:', err);
    useUIStore.getState().addToast({
      type: 'warning',
      message: `Could not open ${folder}: ${err instanceof Error ? err.message : String(err)}`,
      duration: 5000,
    });
  }
}

/** Ask for a folder with the native picker. Resolves to the folder, or null
 *  when the user cancels (a failure shows a toast and resolves to null). */
export async function pickFolder(): Promise<string | null> {
  try {
    const res = await fetch('/api/workspace/pick-folder');
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = (await res.json()) as { path?: string | null };
    return data.path || null;
  } catch (err) {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Could not open the folder picker: ${err instanceof Error ? err.message : String(err)}`,
    });
    return null;
  }
}
