import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render } from '@testing-library/react';
import type { ChatMessage, ToolUseEvent } from '@/types/chat';

// Where the chat puts the Tasks cards. The bubbles are stubs that print
// their text; TaskCard and the section rule are real.
const shared = vi.hoisted(() => ({
  messages: [] as unknown[],
  isStreaming: false,
  currentStreamToolUse: [] as unknown[],
  pendingMidTurn: [] as unknown[],
  tasksBySession: {} as Record<string, unknown[]>,
}));

vi.mock('@/stores/sessionStore', () => ({
  useSessionStore: (selector: (s: unknown) => unknown) =>
    selector({ currentSessionId: 'sess-1', clearChat: vi.fn(), branchSession: vi.fn() }),
}));

vi.mock('@/stores/sessionRuntimes', () => ({
  useActiveChatStore: (selector: (s: unknown) => unknown) =>
    selector({
      messages: shared.messages,
      isStreaming: shared.isStreaming,
      currentStreamContent: '',
      currentStreamToolUse: shared.currentStreamToolUse,
      pendingMidTurn: shared.pendingMidTurn,
    }),
  getActiveChatStore: () => ({
    getState: () => ({ clearMessages: vi.fn(), resetSessionApprovals: vi.fn() }),
  }),
  getChatStore: () => ({ getState: () => ({ isStreaming: shared.isStreaming }) }),
  getActiveTranscriptionStore: () => ({
    getState: () => ({ segments: [], speakerNames: {} }),
  }),
}));

vi.mock('@/stores/settingsStore', () => ({
  useSettingsStore: (selector: (s: unknown) => unknown) =>
    selector({ config: { permissionMode: 'default' } }),
}));

vi.mock('@/stores/uiStore', () => ({
  useUIStore: Object.assign(
    (selector: (s: unknown) => unknown) => selector({ wsConnected: false }),
    { getState: () => ({ addToast: vi.fn(), openSettings: vi.fn() }) },
  ),
}));

vi.mock('@/stores/taskStore', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/stores/taskStore')>();
  return {
    ...actual,
    useTaskStore: Object.assign(
      (selector: (s: unknown) => unknown) => selector({ tasksBySession: shared.tasksBySession }),
      { getState: () => ({ setTasks: vi.fn() }) },
    ),
  };
});

// Reject so the hydrate effect never writes the store.
vi.mock('@/api/tasks', () => ({
  fetchSessionTasks: vi.fn(() => Promise.reject(new Error('noop'))),
}));

vi.mock('./ChatMessage', () => ({
  ChatMessage: ({ message }: { message: ChatMessage }) => <div data-kind="msg">{message.content}</div>,
}));
vi.mock('./TurnBubble', () => ({
  TurnBubble: ({ rows }: { rows: ChatMessage[] }) => <div data-kind="turn">{rows.map((r) => r.content).join(' ')}</div>,
}));
vi.mock('./StreamingMessage', () => ({ StreamingMessage: () => <div data-kind="live">live reply</div> }));
vi.mock('./ChatInput', () => ({ ChatInput: () => null }));
vi.mock('./ApprovalBanner', () => ({ ApprovalBanner: () => <div data-kind="approval">approval</div> }));

import { ChatPanel } from './ChatPanel';

let seq = 0;
const write = (items: Array<[string, string]>, result: string | undefined = 'Task list saved.'): ToolUseEvent => ({
  toolId: `tasks-${seq++}`,
  toolName: 'Tasks',
  input: { items: items.map(([content, status]) => ({ content, status })) },
  result,
  status: result === undefined ? 'running' : 'complete',
});
const user = (content: string): ChatMessage => ({ role: 'user', content, timestamp: `u-${seq++}` });
const reply = (content: string, toolUse: ToolUseEvent[] = []): ChatMessage => ({
  role: 'assistant', content, timestamp: `a-${seq++}`, toolUse,
});

/** The chat column, top to bottom: each child as a short label. */
function column(container: HTMLElement): string[] {
  const list = container.querySelector('#chatMessages')!;
  return [...list.children].map((el) => {
    const card = el.querySelector('.task-card');
    if (card) return `tasks ${card.querySelector('.task-card-count')?.textContent}`;
    if (el.classList.contains('pending-note')) return `queued: ${el.textContent?.replace('Sent to this turn', '').trim()}`;
    const kind = (el as HTMLElement).dataset.kind;
    return kind ? `${kind}: ${el.textContent}` : (el.className || el.tagName);
  });
}

beforeEach(() => {
  shared.messages = [];
  shared.isStreaming = false;
  shared.currentStreamToolUse = [];
  shared.pendingMidTurn = [];
  shared.tasksBySession = {};
});

describe('ChatPanel: Tasks cards', () => {
  it('pins the card of a closed section above the message that closed it', () => {
    shared.messages = [
      user('plan it'),
      reply('Planning.', [write([['A', 'completed'], ['B', 'in_progress']])]),
      user('thanks'),
      reply('Welcome.'),
    ];
    shared.tasksBySession = { 'sess-1': [{ id: '1', subject: 'A', status: 'completed' }, { id: '2', subject: 'B', status: 'completed' }] };
    const { container } = render(<ChatPanel />);
    expect(column(container).slice(0, 5)).toEqual([
      'msg: plan it',
      'turn: Planning.',
      'tasks 1 of 2 done', // the list as the section left it, not the store's 2/2
      'msg: thanks',
      'turn: Welcome.',
    ]);
    expect(container.querySelectorAll('.task-card')).toHaveLength(1);
  });

  it('puts the live card under the running turn, above a queued message and the approval card', () => {
    shared.messages = [user('plan it'), reply('Planning.', [write([['A', 'in_progress'], ['B', 'pending']])])];
    shared.isStreaming = true;
    shared.currentStreamToolUse = [write([['A', 'completed'], ['B', 'in_progress']], undefined)];
    shared.pendingMidTurn = [{ role: 'user', content: 'also this', timestamp: 'q-1' }];
    const { container } = render(<ChatPanel />);
    const col = column(container);
    expect(col.slice(0, 5)).toEqual([
      'msg: plan it',
      'turn: Planning.',
      'tasks 1 of 2 done', // the streamed call is the newest list
      'queued: also this',
      'approval: approval',
    ]);
  });

  it('keeps the card at the end of the chat when every task is done', () => {
    shared.messages = [user('plan it'), reply('All done.', [write([['A', 'completed']]), write([])])];
    shared.tasksBySession = { 'sess-1': [] }; // the model cleared the list
    const { container } = render(<ChatPanel />);
    const col = column(container);
    expect(col.slice(0, 3)).toEqual(['msg: plan it', 'turn: All done.', 'tasks 1 of 1 done']);
    expect(container.textContent).toContain('1 of 1 done');
  });
});
