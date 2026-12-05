/** Registry row shape returned by /api/background-tasks (server/tasks/routes.py). */
export type BackgroundTaskKind = 'shell' | 'agent' | 'workflow';
/** The job states of server/agents/outcome.py: a pending task waits for a slot. */
export type BackgroundTaskStatus = 'pending' | 'running' | 'completed' | 'failed' | 'killed';

/** A task that has not ended: pending or running. */
export function isActive(status: BackgroundTaskStatus | string): boolean {
  return status === 'pending' || status === 'running';
}

export interface BackgroundTaskInfo {
  task_id: string;
  kind: BackgroundTaskKind;
  session_id: string;
  title: string;
  command?: string | null;
  status: BackgroundTaskStatus;
  exit_code?: number | null;
  /** Process-group leader of a shell task. */
  pid?: number | null;
  output_path?: string | null;
  result_text?: string | null;
  meta?: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  finished_at?: string | null;
}

/** One lifecycle frame on the app's event channel (server/tasks/events.py
 *  emit_task_event): a task started or reached a terminal state. Live only;
 *  the registry row is the durable record. */
export interface TaskEventPayload {
  event_type: 'task_started' | 'task_completed' | 'task_failed' | 'task_killed';
  task_id: string;
  kind: BackgroundTaskKind;
  title: string;
  /** A named agent's name (a workflow label, a team member); empty otherwise.
   *  The store keeps it as `meta.agent_name`, where a hydrated row has it. */
  agent_name?: string;
  status: string;
  exit_code?: number | null;
  duration_ms?: number | null;
  result_tail?: string;
  timestamp: string;
}
