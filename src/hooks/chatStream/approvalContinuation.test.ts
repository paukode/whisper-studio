import { describe, expect, it } from 'vitest';
import type { PendingApproval } from '@/stores/chatStore';
import { approvalName } from './approvalContinuation';

function card(over: Partial<PendingApproval>): PendingApproval {
  return {
    cardId: 'c1',
    toolUseId: 'tu1',
    action: 'Git.commit',
    category: 'cli',
    preview: 'command',
    summary: 'Commit 1 file',
    payload: {},
    alwaysAsks: false,
    sessionId: 's1',
    turnSettings: { model: 'm', effort_level: 'normal' },
    ...over,
  };
}

describe('approvalName', () => {
  it('uses the name the model calls the tool by', () => {
    expect(approvalName(card({ tool: 'Git (action commit)' }))).toBe('Git (action commit)');
  });

  it('keeps the action id for a card that has no tool name', () => {
    expect(approvalName(card({}))).toBe('Git.commit');
  });
});
