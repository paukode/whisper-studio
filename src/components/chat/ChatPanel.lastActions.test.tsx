/**
 * The panel tells each row whether it is the last user message or the reply
 * to it (only those offer Edit, Regenerate and Delete), and hands each user
 * row its versions. A new message moves the mark to it.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, act } from '@testing-library/react';
import type { ForkInfo } from '@/types/versions';

const h = vi.hoisted(() => ({
  users: new Map<string, { isLastUser: boolean; fork?: ForkInfo }>(),
  turns: new Map<string, boolean>(),
}));

vi.mock('./ChatMessage', () => ({
  ChatMessage: ({ message, isLastUser, fork }: { message: { content: string }; isLastUser?: boolean; fork?: ForkInfo }) => {
    h.users.set(message.content, { isLastUser: !!isLastUser, fork });
    return null;
  },
}));
vi.mock('./TurnBubble', () => ({
  TurnBubble: ({ rows, isLastTurn }: { rows: Array<{ content: string }>; isLastTurn?: boolean }) => {
    h.turns.set(rows[0].content, !!isLastTurn);
    return null;
  },
}));
vi.mock('./ChatInput', () => ({ ChatInput: () => null }));
vi.mock('./ApprovalBanner', () => ({ ApprovalBanner: () => null }));
vi.mock('./GoalBanner', () => ({ GoalBanner: () => null }));
vi.mock('./AutoModeBreakerBanner', () => ({ AutoModeBreakerBanner: () => null }));
vi.mock('@/api/tasks', () => ({
  fetchSessionTasks: vi.fn(() => Promise.reject(new Error('noop'))),
}));

import { ChatPanel } from './ChatPanel';
import { useSessionStore } from '@/stores/sessionStore';
import { getChatStore } from '@/stores/sessionRuntimes';

const SID = 'last-actions';
const at = (s: number) => `2026-12-05T10:00:${String(s).padStart(2, '0')}Z`;
const fork: ForkInfo = { pos: 2, count: 2, siblings: ['old-q1', 'q1'] };

describe('ChatPanel: the last user message and its reply', () => {
  beforeEach(() => {
    h.users.clear();
    h.turns.clear();
    useSessionStore.setState({ currentSessionId: SID, liveSessions: {}, sessions: [] });
    getChatStore(SID).getState().setHistory([
      { id: 'q1', role: 'user', content: 'first question', timestamp: at(0) },
      { id: 'a1', role: 'assistant', content: 'first answer', timestamp: at(1) },
      { id: 'q2', role: 'user', content: 'second question', timestamp: at(2) },
      { id: 'a2', role: 'assistant', content: 'second answer', timestamp: at(3) },
    ], { q1: fork }, 2);
  });

  it('marks only the last user message and the turn after it, and passes the versions of each row', () => {
    render(<ChatPanel />);
    expect(h.users.get('first question')).toEqual({ isLastUser: false, fork });
    expect(h.users.get('second question')).toEqual({ isLastUser: true, fork: undefined });
    expect(h.turns.get('first answer')).toBe(false);
    expect(h.turns.get('second answer')).toBe(true);
  });

  it('moves the mark to a new message, and no reply is the last turn until one comes', () => {
    render(<ChatPanel />);
    act(() => {
      getChatStore(SID).getState().addMessage({ role: 'user', content: 'third question', timestamp: at(4) });
    });
    expect(h.users.get('second question')?.isLastUser).toBe(false);
    expect(h.users.get('third question')?.isLastUser).toBe(true);
    expect(h.turns.get('second answer')).toBe(false);
  });
});
