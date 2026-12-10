/** REST client for the workflow runtime (WS-D). */
import { get, post } from '@/api/client';
import { SocketEventSource } from './streamSocket';

export type WorkflowRunStatus = 'running' | 'done' | 'failed' | 'stopped' | 'stale';

// The statuses a run does not leave (server/workflows/manager.TERMINAL_STATUSES).
const TERMINAL_RUN_STATUSES: ReadonlySet<string> = new Set<WorkflowRunStatus>(['done', 'failed', 'stopped', 'stale']);

/** Whether a run will not change any more. */
export function isTerminalRun(status: string | undefined): boolean {
  return status !== undefined && TERMINAL_RUN_STATUSES.has(status);
}

/** Whether a finished run ended without its result (failed, stopped, stale). */
export function endedEarly(status: string | undefined): boolean {
  return isTerminalRun(status) && status !== 'done';
}

export interface WorkflowRun {
  run_id: string;
  name: string;
  status: WorkflowRunStatus;
  agents_spawned: number;
  tokens_in: number;
  tokens_out: number;
  cost_usd: number;
  cap_reached: boolean;
  error: string;
  phases?: unknown;
  result?: unknown;
  live?: boolean;
  started_at?: string;
  finished_at?: string | null;
  journal?: Array<Record<string, unknown>>;
  /** Every agent call of the run in issue order, without text or output
   *  (manager.agent_call_rows). Times are epoch seconds. */
  agent_calls?: WorkflowAgentCall[];
}

export interface WorkflowAgentCall {
  seq: number;
  phase?: string;
  label?: string;
  status?: string;
  agent_id?: string;
  started_at?: number;
  finished_at?: number;
}

export const getRun = (runId: string) => get<WorkflowRun>(`/api/workflows/runs/${encodeURIComponent(runId)}`);

/** Launch a run. `model_id` and `effort_label` carry the SESSION's model and
 *  effort so an approved run behaves identically to an auto-approved one;
 *  omitting either falls back to the configured default on the server.
 *  `workspace_path` echoes back the root the preview card showed (frozen at
 *  the moment the script was proposed, not re-derived at click time);
 *  omitting it pins to whatever is connected right now. */
export const launchRun = (body: { script?: string; name?: string; session_id: string; args?: unknown; budget_tokens?: number | null; model_id?: string; model_key?: string; effort_label?: string; workspace_path?: string; resume_from_run_id?: string }) =>
  post<{ run_id: string; status: string; trusted_as?: string | null }>('/api/workflows/runs', body);

export const stopRun = (runId: string) => post<{ stopped: boolean }>(`/api/workflows/runs/${encodeURIComponent(runId)}/stop`, {});

/** Subscribe to a run's live SSE events. Returns an unsubscribe fn.
 *  On a transient drop the stream reconnects (it resumes with a fresh
 *  snapshot) rather than closing, so one network blip no longer
 *  freezes the run card. The caller owns teardown: WorkflowRunCard closes the
 *  stream once the run is terminal (and on unmount) via the returned fn. */
export function subscribeRun(runId: string, onEvent: (ev: Record<string, unknown>) => void): () => void {
  const es = new SocketEventSource(`/api/workflows/runs/${encodeURIComponent(runId)}/events`);
  es.onmessage = (e) => {
    try {
      onEvent(JSON.parse(e.data));
    } catch {
      /* ignore keepalives / malformed */
    }
  };
  // It reconnects on error unless we close(); leave it to reconnect. Terminal teardown happens in the caller's effect cleanup.
  return () => es.close();
}
