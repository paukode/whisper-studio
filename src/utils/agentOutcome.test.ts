import { describe, expect, it } from 'vitest';
import { agentStatusOf, outcomeOf, settledStatus, stopReasonOf } from './agentOutcome';

/**
 * One vocabulary for how an agent run is doing or ended: every row, card,
 * feed line and record readout reads it here, so the same run never shows
 * "done" in one place and "stopped at the round limit" in another.
 */
describe('agentOutcome', () => {
  it('a killed run at a limit reads as stopped, with the limit named, wherever it is shown', () => {
    expect(settledStatus('killed', 'round_limit')).toBe('stopped');
    const row = outcomeOf('killed', 'round_limit');
    expect(row.line).toBe('stopped at the round limit');
    expect(row.chip).toBe('round limit');
    expect(row.tone).toBe('neutral');
    expect(outcomeOf('killed', 'deadline').line).toBe('stopped at the time limit');
  });

  it('the stop reason wins over a status that says otherwise', () => {
    // A "completed" status with a limit reason, and a workflow call's
    // "incomplete", both mean the run stopped at a limit.
    expect(agentStatusOf('killed')).toBe('stopped');
    expect(agentStatusOf('incomplete')).toBe('stopped');
    expect(settledStatus('completed', 'deadline')).toBe('stopped');
    expect(settledStatus('completed', 'failed')).toBe('failed');
  });

  it('names the reason a record left out from how the run ended', () => {
    expect(stopReasonOf('completed')).toBe('completed');
    expect(stopReasonOf('failed')).toBe('failed');
    expect(stopReasonOf('killed')).toBe('cancelled');
    expect(stopReasonOf('killed', 'cost_cap')).toBe('cost_cap');
  });

  it('a running agent shows its status, not a reason left from an earlier run', () => {
    expect(outcomeOf('running', 'round_limit').line).toBe('running');
    expect(outcomeOf('tool_call').line).toBe('running');
    expect(outcomeOf('pending').line).toBe('starting');
  });

  it('a finished run takes the done tone and a failure the error tone', () => {
    expect(outcomeOf('completed', 'completed')).toEqual({ chip: 'finished', line: 'done', tone: 'done' });
    expect(outcomeOf('failed', 'failed').tone).toBe('err');
  });
});
