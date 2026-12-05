/**
 * How an agent run is doing or how it ended, as the UI shows it. ONE place
 * for every agent row, card, feed and record readout; the backend's
 * vocabulary is server/agents/outcome.py.
 *
 * The backend's job states are pending, running, completed, failed and
 * killed, and the stop reason names why a run ended (round_limit, deadline,
 * cost_cap, refused_calls, cancelled, failed). A killed run shows as
 * 'stopped' here, the word the agent rows use; a workflow call says
 * `incomplete` for a limit stop, which reads as stopped too.
 */
import type { TeamAgentReport } from '@/types/chat';

export type AgentStatus = TeamAgentReport['status'];

/** The status a phase or a status string means; null for one that says
 *  nothing about it (team_started, team_completed, finished). */
export function agentStatusOf(phaseOrStatus: string | undefined): AgentStatus | null {
  switch (phaseOrStatus) {
    case 'pending':
      return 'pending';
    case 'started':
    case 'turn_start':
    case 'text':
    case 'tool_call':
    case 'tool_result':
    case 'running':
      return 'running';
    case 'completed':
      return 'completed';
    case 'killed':
    case 'stopped':
    case 'incomplete':
      return 'stopped';
    case 'failed':
      return 'failed';
    default:
      return null;
  }
}

const LIMIT_REASONS = new Set(['round_limit', 'deadline', 'cost_cap', 'refused_calls']);

/** A run that has ended: its status, with the stop reason winning, so the
 *  two can never disagree. */
export function settledStatus(status: string | undefined, stopReason?: string): AgentStatus {
  if (stopReason && (LIMIT_REASONS.has(stopReason) || stopReason === 'cancelled')) return 'stopped';
  if (stopReason === 'failed') return 'failed';
  const s = agentStatusOf(status);
  return s === 'stopped' || s === 'failed' ? s : 'completed';
}

/** The stop reason of a run that ended, named when the record did not. */
export function stopReasonOf(phaseOrStatus: string | undefined, stopReason?: string): string {
  if (stopReason) return stopReason;
  const s = agentStatusOf(phaseOrStatus);
  return s === 'failed' ? 'failed' : s === 'stopped' ? 'cancelled' : 'completed';
}

export type OutcomeTone = 'done' | 'err' | 'neutral';

export interface Outcome {
  /** A word or two, for a chip. */
  chip: string;
  /** A short phrase, for a row or a feed line. */
  line: string;
  tone: OutcomeTone;
}

const OUTCOMES: Record<string, Outcome> = {
  pending: { chip: 'starting', line: 'starting', tone: 'neutral' },
  running: { chip: 'running', line: 'running', tone: 'neutral' },
  completed: { chip: 'finished', line: 'done', tone: 'done' },
  round_limit: { chip: 'round limit', line: 'stopped at the round limit', tone: 'neutral' },
  deadline: { chip: 'time limit', line: 'stopped at the time limit', tone: 'neutral' },
  cost_cap: { chip: 'cost cap', line: 'stopped at the cost cap', tone: 'neutral' },
  refused_calls: { chip: 'refused calls', line: 'stopped after repeated refused calls', tone: 'neutral' },
  cancelled: { chip: 'cancelled', line: 'stopped', tone: 'neutral' },
  stopped: { chip: 'stopped', line: 'stopped', tone: 'neutral' },
  killed: { chip: 'stopped', line: 'stopped', tone: 'neutral' },
  failed: { chip: 'failed', line: 'failed', tone: 'err' },
};

/** What to show for a run: by its stop reason once it has ended, else by its
 *  status. A finished run takes the done tone and a failure the error tone;
 *  a limit or a cancel stays neutral (its report was written). */
export function outcomeOf(phaseOrStatus: string | undefined, stopReason?: string): Outcome {
  const s = agentStatusOf(phaseOrStatus);
  const ended = s === null || s === 'completed' || s === 'stopped' || s === 'failed';
  const key = (ended ? stopReason : undefined) ?? s ?? phaseOrStatus ?? '';
  return OUTCOMES[key] ?? { chip: key, line: key, tone: 'neutral' };
}
