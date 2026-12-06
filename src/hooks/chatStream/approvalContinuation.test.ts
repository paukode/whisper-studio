import { describe, expect, it } from 'vitest';
import type { PendingApproval } from '@/stores/chatStore';
import { approvalName } from './approvalContinuation';

function card(over: Partial<PendingApproval>): PendingApproval {
  return {
    cardId: 'c1',
    toolUseId: 'tu1',
    action: 'Cron.create',
    category: 'cli',
    preview: 'command',
    summary: 'Create a scheduled job',
    payload: {},
    alwaysAsks: false,
    sessionId: 's1',
    turnSettings: { model: 'm', effort_level: 'normal', ultracode: false },
    ...over,
  };
}

describe('approvalName', () => {
  it('uses the name the model calls the tool by', () => {
    expect(approvalName(card({ tool: 'Cron (action create)' }))).toBe('Cron (action create)');
  });

  it('keeps the action id for a card that has no tool name', () => {
    expect(approvalName(card({}))).toBe('Cron.create');
  });
});
