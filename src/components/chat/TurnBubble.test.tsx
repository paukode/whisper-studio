/**
 * One assistant turn, one bubble: the rows a turn committed (prose before a
 * tool call, the tool work, the cards) render in order inside one
 * .chat-msg.assistant, and the turn's chrome comes once: the timestamp of the
 * last row and one set of actions.
 * The actions address the store rows the turn covers, and every card still
 * answers on its own row.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { TurnBubble } from './TurnBubble';
import { getActiveChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { stubExecCommand } from '@/test/clipboardCopy';
import type { SessionTask } from '@/stores/taskStore';
import type { ChatMessage, ToolUseEvent } from '@/types/chat';
import { resendUserMessage } from '@/hooks/chatStream/resend';

// Patched where pausedAnswer reads it: a card's answer resumes through sendChatTurn.
const sendChatTurn = vi.hoisted(() => vi.fn(async (..._args: unknown[]) => true));
vi.mock('@/hooks/useChatStream', () => ({ sendChatTurn }));
vi.mock('@/hooks/chatStream/resend', () => ({ resendUserMessage: vi.fn(async () => true) }));
const deleteLastReply = vi.hoisted(() => vi.fn(async (..._args: unknown[]) => true));
vi.mock('@/hooks/chatStream/versions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/hooks/chatStream/versions')>()),
  deleteLastReply,
}));
const resumedWith = () => sendChatTurn.mock.calls.map((c) => c[1]);

const read = (path: string, id: string): ToolUseEvent => ({
  toolId: id,
  toolName: 'Read',
  input: { path },
  result: 'const a = 1;',
  status: 'complete',
});

const at = (s: number) => `2026-10-18T14:32:${String(s).padStart(2, '0')}.000Z`;

const question: ChatMessage = { id: 'u1', role: 'user', content: 'Make the row say what it read.', timestamp: at(0) };
const opening: ChatMessage = {
  id: 'a1',
  role: 'assistant',
  content: "I'll start with the reducer.",
  timestamp: at(1),
};
const reads: ChatMessage = {
  id: 'a2',
  role: 'assistant',
  content: 'The reducer commits prose on its own. Saved report.html.',
  timestamp: at(2),
  toolUse: [read('/repo/src/sseStream.ts', 'tu_1'), read('/repo/src/ActivityRow.tsx', 'tu_2')],
};
const card: ChatMessage = {
  id: 'a3',
  role: 'assistant',
  content: '',
  timestamp: at(3),
  toolUse: [{ toolId: 'goal_eval', toolName: 'goal_eval', input: { verdict: 'achieved' }, status: 'complete' }],
};
const recap: ChatMessage = {
  id: 'a4',
  role: 'assistant',
  content: 'Done: pushed main.',
  timestamp: at(4),
};
const next: ChatMessage = { id: 'u2', role: 'user', content: 'Thanks.', timestamp: at(5) };

const turn = [opening, reads, card, recap];
const indices = [1, 2, 3, 4];

beforeEach(() => {
  getActiveChatStore().getState().setMessages([question, ...turn, next]);
});

afterEach(() => {
  getActiveChatStore().getState().setMessages([]);
  useUIStore.setState({ toasts: [], toastQueue: [] });
  Reflect.deleteProperty(document, 'execCommand');
  vi.restoreAllMocks();
});

describe('TurnBubble', () => {
  it('draws the whole turn in one bubble, with the timestamp and actions once', () => {
    const { container } = render(<TurnBubble rows={turn} indices={indices} />);
    const bubbles = container.querySelectorAll('.chat-msg.assistant');
    expect(bubbles).toHaveLength(1);
    const bubble = bubbles[0];
    // The narration and the recap, in order, around the activity rows.
    const prose = [...bubble.querySelectorAll('.markdown-content')].map((p) => p.textContent?.trim());
    expect(prose).toEqual([
      "I'll start with the reducer.",
      'The reducer commits prose on its own. Saved report.html.',
      'Done: pushed main.',
    ]);
    expect(bubble.querySelectorAll('.activity-row')).toHaveLength(2);
    // The last row's timestamp, once; one set of actions.
    expect(bubble.querySelectorAll('.msg-timestamp')).toHaveLength(1);
    expect(bubble.querySelectorAll('.msg-actions')).toHaveLength(1);
    expect(within(bubble as HTMLElement).getAllByTitle('Copy')).toHaveLength(1);
  });

  it('copies the prose of every row that has any, a blank line between them', () => {
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    render(<TurnBubble rows={turn} indices={indices} />);
    fireEvent.click(screen.getByTitle('Copy'));
    expect(writeText).toHaveBeenCalledWith(
      "I'll start with the reducer.\n\nThe reducer commits prose on its own. Saved report.html.\n\nDone: pushed main.",
    );
  });

  it('copies the same prose as rich text, the markdown kept as the plain text', () => {
    const copy = stubExecCommand(true);
    render(<TurnBubble rows={turn} indices={indices} />);
    fireEvent.click(screen.getByTitle('Copy Rich Text'));
    expect(copy.data.get('text/plain')).toBe(
      "I'll start with the reducer.\n\nThe reducer commits prose on its own. Saved report.html.\n\nDone: pushed main.",
    );
    expect(copy.data.get('text/html')).toContain('<p>Done: pushed main.</p>');
    expect(useUIStore.getState().toasts).toEqual([]);
  });

  it('says so when the browser refuses the rich text copy', () => {
    stubExecCommand(false);
    render(<TurnBubble rows={turn} indices={indices} />);
    fireEvent.click(screen.getByTitle('Copy Rich Text'));
    expect(useUIStore.getState().toasts.map((t) => [t.type, t.message])).toEqual([
      ['error', 'Could not copy as rich text'],
    ]);
  });

  it('offers Regenerate and Delete on the last turn only, and Copy on every turn', () => {
    const { rerender } = render(<TurnBubble rows={turn} indices={indices} />);
    expect(screen.getByTitle('Copy')).toBeTruthy();
    expect(screen.queryByTitle('Regenerate')).toBeNull();
    expect(screen.queryByTitle('Delete')).toBeNull();

    // The memoized bubble draws the actions when it becomes the last turn.
    rerender(<TurnBubble rows={turn} indices={indices} isLastTurn />);
    expect(screen.getByTitle('Regenerate')).toBeTruthy();
    expect(screen.getByTitle('Delete')).toBeTruthy();
  });

  it('Regenerate and Delete wait while an operation of the session runs', () => {
    const { rerender } = render(<TurnBubble rows={turn} indices={indices} isLastTurn versionsBusy />);
    expect((screen.getByTitle('Regenerate') as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTitle('Delete') as HTMLButtonElement).disabled).toBe(true);
    // The memoized bubble draws them again when the operation ends.
    rerender(<TurnBubble rows={turn} indices={indices} isLastTurn />);
    expect((screen.getByTitle('Delete') as HTMLButtonElement).disabled).toBe(false);
  });

  it('Delete on the last turn removes the reply through the versions operation', () => {
    useSessionStore.setState({ currentSessionId: 'sess-turn-delete' });
    try {
      getActiveChatStore().getState().setMessages([question, ...turn]);
      render(<TurnBubble rows={turn} indices={indices} isLastTurn />);
      fireEvent.click(screen.getByTitle('Delete'));
      expect(deleteLastReply).toHaveBeenCalledWith('sess-turn-delete');
      // The server answers with the history it stored: nothing is cut here.
      expect(getActiveChatStore().getState().messages).toEqual([question, ...turn]);
    } finally {
      useSessionStore.setState({ currentSessionId: null });
    }
  });

  it('Regenerate on the last turn sends the last user message again', () => {
    getActiveChatStore().getState().setMessages([question, ...turn]);
    render(<TurnBubble rows={turn} indices={indices} isLastTurn />);
    fireEvent.click(screen.getByTitle('Regenerate'));
    // The question's own index: the history is cut at it and the send adds
    // it again.
    expect(resendUserMessage).toHaveBeenCalledTimes(1);
    expect(resendUserMessage).toHaveBeenCalledWith(0);
  });

  it('draws the live tail inside the same bubble, and no timestamp or actions yet', () => {
    const renderLive = vi.fn(() => <div className="live-tail">writing</div>);
    const { container } = render(<TurnBubble rows={[opening, reads]} indices={[1, 2]} renderLive={renderLive} />);
    const bubble = container.querySelector('.chat-msg.assistant')!;
    const tail = bubble.querySelector('.live-tail');
    expect(tail?.textContent).toBe('writing');
    // The tail comes after the committed rows.
    const lastProse = [...bubble.querySelectorAll('.markdown-content')].pop()!;
    expect(lastProse.compareDocumentPosition(tail!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The timestamp and actions wait for the turn to end.
    expect(bubble.querySelector('.msg-timestamp')).toBeNull();
    expect(bubble.querySelector('.msg-actions')).toBeNull();
  });

  it('gives each row its own task checkpoint', () => {
    const tasks = (status: string): SessionTask[] => [{ id: '1', subject: 'Write the fold', status }];
    const created: ChatMessage = {
      role: 'assistant', content: 'Planning.', timestamp: at(1),
      toolUse: [{ toolId: 'tu_c', toolName: 'Tasks', input: { items: [{ content: 'Write the fold', status: 'pending' }] }, status: 'complete' }],
    };
    const updated: ChatMessage = {
      role: 'assistant', content: 'Done with it.', timestamp: at(2),
      toolUse: [{ toolId: 'tu_u', toolName: 'Tasks', input: { items: [{ content: 'Write the fold', status: 'completed' }] }, status: 'complete' }],
    };
    const { container } = render(
      <TurnBubble
        rows={[created, updated]}
        indices={[1, 2]}
        taskCheckpoints={new Map([[1, tasks('pending')], [2, tasks('completed')]])}
        liveCheckpointIdx={2}
      />,
    );
    const counts = [...container.querySelectorAll('.task-row-count')].map((c) => c.textContent);
    expect(counts).toEqual(['0/1', '1/1']);
    // Each Tasks row sits in its own row's place: the second after "Planning.".
    const taskRows = container.querySelectorAll('.task-row');
    const planning = container.querySelector('.markdown-content')!;
    expect(planning.compareDocumentPosition(taskRows[1]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(taskRows[0].compareDocumentPosition(planning) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('answers a question card on its own row, with its own tool_use_id', () => {
    const asked: ChatMessage = {
      id: 'a-asked',
      role: 'assistant',
      content: 'Which database should the planner use?',
      timestamp: at(2),
      userQuestions: [{ question: 'Which DB?', options: ['sqlite', 'pg'], toolUseId: 'tu_db' }],
      turnSettings: { model: 'test-model', effort_level: 'normal' },
    };
    getActiveChatStore().getState().setMessages([question, opening, asked]);
    sendChatTurn.mockClear();
    render(<TurnBubble rows={[opening, asked]} indices={[1, 2]} />);
    fireEvent.click(screen.getByRole('button', { name: 'pg' }));
    expect(resumedWith()).toEqual([
      expect.objectContaining({ approvedToolResult: [{ tool_use_id: 'tu_db', content: 'pg' }] }),
    ]);
    const stored = getActiveChatStore().getState().messages[2];
    expect(stored.userQuestions?.[0].answered).toBe(true);
    // The row kept everything else it carried, the turn's settings included.
    expect(stored.turnSettings).toBe(asked.turnSettings);
    expect(getActiveChatStore().getState().messages[1]).toBe(opening);
  });

  it('draws a call and the refusal card committed after it as one activity group named by the refusal', () => {
    const tried: ChatMessage = {
      role: 'assistant', content: '', timestamp: at(2),
      toolUse: [
        read('/repo/a.ts', 'tu_a'),
        { toolId: 'tu_rm', toolName: 'Bash', input: { command: 'rm -rf build' }, status: 'error', result: 'Blocked by hook' },
      ],
    };
    const refused: ChatMessage = {
      role: 'assistant', content: '', timestamp: at(3),
      toolUse: [{ toolId: 'hook_blocked', toolName: 'hook_blocked', input: { tool_name: 'Bash', reason: 'rm is not allowed' }, status: 'error' }],
    };
    const after: ChatMessage = { role: 'assistant', content: 'The hook refused it.', timestamp: at(4) };
    const { container } = render(<TurnBubble rows={[opening, tried, refused, after]} indices={[1, 2, 3, 4]} />);
    const groups = container.querySelectorAll('.activity-row');
    expect(groups).toHaveLength(1);
    expect(groups[0].querySelector('.activity-label')?.textContent).toBe('Blocked by hook');
    // One list of traces between the two paragraphs.
    expect(container.querySelectorAll('.skill-traces')).toHaveLength(1);
  });

  it('draws each model round as a group of its own: the edit round, the failed check, the stopped reads', () => {
    // Three rounds with no prose between them, stopped during the third: one
    // row, as a Stop commits it. Each round's label names its own group.
    const run = (id: string, command: string, round: number, failed = false): ToolUseEvent => ({
      toolId: id, toolName: 'Bash', input: { command }, round,
      status: failed ? 'error' : 'complete', isError: failed, exitCode: failed ? 1 : 0,
      result: failed ? 'E501 Line too long\nFound 1 error.\n(exit code 1)' : 'ok',
    });
    const stopped: ChatMessage = {
      role: 'assistant', content: '*(Stopped)*', timestamp: at(2), stopped: true,
      toolUse: [
        { toolId: 'tu_e', toolName: 'Edit', input: { path: '/repo/src/ActivityRow.tsx' }, status: 'complete', round: 0 },
        { toolId: 'tu_c', toolName: 'Write.create', input: { path: '/repo/src/ActivityRow.test.ts' }, status: 'complete', round: 0 },
        run('tu_t', 'npx tsc --noEmit', 0),
        run('tu_v', 'npm test', 0),
        run('tu_ruff', 'venv/bin/ruff check .', 1, true),
        { ...read('/repo/src/types/chat.ts', 'tu_r1'), round: 2 },
        { toolId: 'tu_r2', toolName: 'Read', input: { path: '/repo/src/history.ts' }, status: 'stopped', result: '[Stopped by user]', round: 2 },
      ],
    };
    const { container } = render(<TurnBubble rows={[opening, stopped]} indices={[1, 2]} />);
    const groups = [...container.querySelectorAll('.activity-row')];
    const state = (g: Element) => /activity-(done|error|stopped|running|unchecked)\b/.exec(g.className)?.[1];
    const text = (g: Element, part: string) => g.querySelector(`.activity-${part}`)?.textContent;
    expect(groups.map(state)).toEqual(['done', 'error', 'stopped']);
    expect(groups.map((g) => g.querySelectorAll('.activity-calls > li').length)).toEqual([0, 1, 0]);
    // The edit round: the fixed sentence built from its calls.
    expect(text(groups[0], 'label')).toBe('Edited ActivityRow.tsx, created ActivityRow.test.ts, ran 2 commands');
    // The failed round has its failure as the label, in the error row.
    expect(text(groups[1], 'label')).toBe('ruff check failed');
    expect(text(groups[2], 'label')).toBe('Read chat.ts, stopped');
    expect(text(groups[2], 'tail')).toBe('Stopped by you');
  });

  it('reads a group label and a Tasks checkpoint from the row that holds the call', () => {
    const tasks: SessionTask[] = [{ id: '1', subject: 'Write the fold', status: 'in_progress' }];
    const looked: ChatMessage = {
      role: 'assistant', content: '', timestamp: at(2),
      toolUse: [read('/repo/src/reducer.ts', 'tu_r')],
    };
    const planned: ChatMessage = {
      role: 'assistant', content: '', timestamp: at(3),
      toolUse: [{ toolId: 'tu_c', toolName: 'Tasks', input: { items: [{ content: 'Write the fold', status: 'pending' }] }, status: 'complete' }],
    };
    const { container } = render(
      <TurnBubble rows={[looked, planned]} indices={[1, 2]} taskCheckpoints={new Map([[2, tasks]])} liveCheckpointIdx={2} />,
    );
    expect(container.querySelectorAll('.skill-traces')).toHaveLength(1);
    expect(container.querySelector('.activity-label')?.textContent).toBe('Read reducer.ts');
    expect([...container.querySelectorAll('.task-row-count')].map((c) => c.textContent)).toEqual(['0/1']);
  });

  it('resumes a workspace prompt card with its own tool_use_id, on the row the store holds', async () => {
    const originalFetch = globalThis.fetch;
    globalThis.fetch = vi.fn((url: string) =>
      Promise.resolve({
        ok: true,
        json: async () => (String(url).includes('/api/workspace/connect') ? { path: '/Users/me/Projects/site', writable: true } : { connected: false }),
      }),
    ) as unknown as typeof fetch;
    const paused: ChatMessage = {
      id: 'a-paused', role: 'assistant', content: '', timestamp: at(2),
      toolUse: [{
        toolId: 'tu_ws', toolName: 'ws_workspace_prompt', status: 'complete',
        input: { suggested: '/Users/me/Projects/site', recent: [], tool_name: 'Edit' },
      }],
      turnSettings: { model: 'test-model', effort_level: 'normal' },
    };
    getActiveChatStore().getState().setMessages([question, opening, paused]);
    sendChatTurn.mockClear();
    try {
      render(<TurnBubble rows={[opening, paused]} indices={[1, 2]} />);
      fireEvent.click(screen.getByText('/Users/me/Projects/site'));
      await waitFor(() => expect(sendChatTurn).toHaveBeenCalledTimes(1));
    } finally {
      globalThis.fetch = originalFetch;
    }
    expect(resumedWith()[0]).toEqual(expect.objectContaining({
      approvedToolResult: [{ tool_use_id: 'tu_ws', content: expect.stringContaining('/Users/me/Projects/site') }],
    }));
    // The card changed nothing on the rows: the store still holds the same
    // objects, the turn's settings included.
    const stored = getActiveChatStore().getState().messages;
    expect(stored[2]).toBe(paused);
    expect(stored[2].turnSettings).toBe(paused.turnSettings);
    expect(stored[1]).toBe(opening);
  });
});
