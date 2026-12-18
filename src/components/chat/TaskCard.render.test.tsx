import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render } from '@testing-library/react';
import type { SessionTask } from '@/stores/taskStore';
import type { ToolUseEvent } from '@/types/chat';

// Mutable snapshot the store mocks read from, so each test sets its own
// state before it renders.
const shared = vi.hoisted(() => ({
  tasksBySession: {} as Record<string, { id: string; subject: string; status: string }[]>,
  isStreaming: false,
  currentStreamToolUse: [] as unknown[],
}));

vi.mock('@/stores/sessionStore', () => ({
  useSessionStore: (sel: (s: unknown) => unknown) => sel({ currentSessionId: 'sess-1' }),
}));

vi.mock('@/stores/sessionRuntimes', () => ({
  useActiveChatStore: (sel: (s: unknown) => unknown) =>
    sel({ isStreaming: shared.isStreaming, currentStreamToolUse: shared.currentStreamToolUse }),
}));

vi.mock('@/stores/taskStore', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/stores/taskStore')>();
  return {
    ...actual, // keep the real taskProgress
    useTaskStore: (sel: (s: unknown) => unknown) => sel({ tasksBySession: shared.tasksBySession }),
  };
});

import { LiveTaskCard, TaskCard } from './TaskCard';

const t = (id: string, subject: string, status: string): SessionTask => ({ id, subject, status });
const PLAN = [t('1', 'Read the config', 'completed'), t('2', 'Write the card', 'in_progress'), t('3', 'Run the tests', 'pending')];
const DONE = PLAN.map((x) => ({ ...x, status: 'completed' }));
const call = (items: Array<[string, string]>, result: string | undefined = 'Task list saved.'): ToolUseEvent => ({
  toolId: `tasks-${items.length}-${result ?? 'running'}`,
  toolName: 'Tasks',
  input: { items: items.map(([content, status]) => ({ content, status })) },
  result,
  status: result === undefined ? 'running' : 'complete',
});

const subjects = (el: HTMLElement) => [...el.querySelectorAll('.task-card-item')].map((li) => li.textContent);
const statuses = (el: HTMLElement) => [...el.querySelectorAll('.task-card-item')].map((li) => li.className.replace('task-card-item status-', ''));

beforeEach(() => {
  shared.tasksBySession = {};
  shared.isStreaming = false;
  shared.currentStreamToolUse = [];
});

describe('TaskCard', () => {
  it('lists every task with its status, and opens no pane', () => {
    const { container } = render(<TaskCard tasks={PLAN} />);
    expect(subjects(container)).toEqual(['Read the config', 'Write the card', 'Run the tests']);
    expect(statuses(container)).toEqual(['completed', 'in_progress', 'pending']);
    expect(container.querySelector('.task-card-count')?.textContent).toBe('1 of 3 done');
    expect(container.querySelector('button')).toBeNull();
  });

  it('stays on screen with every task done', () => {
    const { container } = render(<TaskCard tasks={DONE} />);
    expect(container.querySelector('.task-card.done')).not.toBeNull();
    expect(container.querySelector('.task-card-count')?.textContent).toBe('3 of 3 done');
    expect(subjects(container)).toHaveLength(3);
  });

  it('spins the task in progress only while the turn runs', () => {
    const pinned = render(<TaskCard tasks={PLAN} />);
    expect(pinned.container.querySelector('.task-card-icon.spin')).toBeNull();
    expect(pinned.container.querySelector('.task-card-arc')).toBeNull();

    const live = render(<TaskCard tasks={PLAN} live running />);
    expect(live.container.querySelectorAll('.task-card-icon.spin')).toHaveLength(1);
    const arcs = live.container.querySelectorAll('.task-card-arc');
    expect(arcs).toHaveLength(1);
    expect(arcs[0].closest('.task-card-item')?.className).toContain('status-in_progress');
  });

  it('shows the intro above the list, and no box header', () => {
    const withIntro = render(<TaskCard tasks={PLAN} intro="I will fix the card." />);
    const intro = withIntro.container.querySelector('.task-card-intro');
    expect(intro?.textContent).toBe('I will fix the card.');
    expect(intro?.nextElementSibling?.className).toBe('task-card-list');

    const without = render(<TaskCard tasks={PLAN} />);
    expect(without.container.querySelector('.task-card-intro')).toBeNull();
  });

  it('plays the finish only for a task that completes while the card is on screen', () => {
    const { container, rerender } = render(<TaskCard tasks={PLAN} live running />);
    expect(container.querySelector('.task-card-icon.done.fresh')).toBeNull();

    const next = [t('1', 'Read the config', 'completed'), t('2', 'Write the card', 'completed'), t('3', 'Run the tests', 'in_progress')];
    rerender(<TaskCard tasks={next} live running />);
    const fresh = [...container.querySelectorAll('.task-card-icon.done.fresh')];
    expect(fresh.map((el) => el.closest('.task-card-item')?.textContent)).toEqual(['Write the card']);
  });

  it('shows a list that loads done without the finish animation', () => {
    const { container } = render(<TaskCard tasks={DONE} />);
    expect(container.querySelectorAll('.task-card-icon.done')).toHaveLength(3);
    expect(container.querySelector('.task-card-icon.fresh')).toBeNull();
  });
});

describe('LiveTaskCard', () => {
  it('shows nothing when the open section wrote no list', () => {
    shared.tasksBySession = { 'sess-1': PLAN };
    const { container } = render(<LiveTaskCard committed={null} />);
    expect(container.querySelector('.task-card')).toBeNull();
  });

  it('reads the session store once the section wrote a list', () => {
    shared.tasksBySession = { 'sess-1': DONE };
    const { container } = render(<LiveTaskCard committed={{ tasks: PLAN, intro: 'The plan.' }} />);
    expect(statuses(container)).toEqual(['completed', 'completed', 'completed']);
    expect(container.querySelector('.task-card-intro')?.textContent).toBe('The plan.');
  });

  it('keeps the written list when the store is empty (the model cleared it)', () => {
    shared.tasksBySession = { 'sess-1': [] };
    const { container } = render(<LiveTaskCard committed={{ tasks: DONE, intro: null }} />);
    expect(subjects(container)).toHaveLength(3);
    expect(container.querySelector('.task-card-count')?.textContent).toBe('3 of 3 done');
  });

  it('shows a list that is still streaming, and spins while the turn runs', () => {
    shared.isStreaming = true;
    shared.currentStreamToolUse = [call([['Read the config', 'in_progress'], ['Write the card', 'pending']], undefined)];
    const { container } = render(<LiveTaskCard committed={null} />);
    expect(subjects(container)).toEqual(['Read the config', 'Write the card']);
    expect(container.querySelectorAll('.task-card-icon.spin')).toHaveLength(1);
  });

  it('keeps the committed intro while a status-only call streams', () => {
    shared.isStreaming = true;
    shared.currentStreamToolUse = [call([['Read the config', 'completed'], ['Write the card', 'in_progress']], undefined)];
    const { container } = render(<LiveTaskCard committed={{ tasks: PLAN, intro: 'The plan.' }} />);
    expect(container.querySelector('.task-card-intro')?.textContent).toBe('The plan.');
  });

  it('ignores stream calls once the turn ended', () => {
    shared.currentStreamToolUse = [call([['Old', 'pending']])];
    const { container } = render(<LiveTaskCard committed={null} />);
    expect(container.querySelector('.task-card')).toBeNull();
  });
});
