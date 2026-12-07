/**
 * The app-wide event channel (/api/sessions/events) keeps the one MCP server
 * list live: every (re)open reloads it, and a backend `mcp_changed` frame
 * refetches it. The channel is app-scoped, so dropping the last session
 * runtime must not close it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  static instances: FakeEventSource[] = [];
  readyState = FakeEventSource.CONNECTING;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  closed = false;
  constructor(public url: string) {
    FakeEventSource.instances.push(this);
  }
  close() {
    this.closed = true;
    this.readyState = FakeEventSource.CLOSED;
  }
  open() {
    this.readyState = FakeEventSource.OPEN;
    this.onopen?.();
  }
  emit(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }
}

async function load() {
  vi.resetModules();
  const runtimes = await import('./sessionRuntimes');
  const { useMcpStore } = await import('./mcpStore');
  const { useBackgroundTaskStore } = await import('./backgroundTaskStore');
  const refresh = vi.fn().mockResolvedValue(undefined);
  const applyChange = vi.fn();
  const hydrate = vi.fn().mockResolvedValue(undefined);
  const applyEvent = vi.fn();
  useMcpStore.setState({ refresh, applyChange });
  useBackgroundTaskStore.setState({ hydrate, applyEvent });
  return { runtimes, refresh, applyChange, hydrate, applyEvent };
}

/** The row a long turn leaves (server/chat/turn_end_compaction.py). */
const SUMMARY_ROW = {
  id: 'sum-1',
  role: 'compact_summary',
  content: '[Context summary of earlier conversation]\nShort.',
  timestamp: '2026-12-06T10:00:08.123456+00:00',
  compactSummary: {
    note: '',
    messages: 2,
    before_chars: 400_000,
    after_chars: 2_000,
    background: true,
    before_tokens: 312_000,
  },
};

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal('EventSource', FakeEventSource);
});

afterEach(() => vi.unstubAllGlobals());

describe('app event channel', () => {
  it('opens one connection however often it is asked', async () => {
    const { runtimes } = await load();
    runtimes.openEventChannel();
    runtimes.openEventChannel();
    runtimes.getRuntime('sess-1');
    expect(FakeEventSource.instances.map((es) => es.url)).toEqual(['/api/sessions/events']);
  });

  it('reloads the MCP list on every open, the first included', async () => {
    const { runtimes, refresh } = await load();
    runtimes.openEventChannel();
    FakeEventSource.instances[0].open();
    await vi.waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    // EventSource's own reconnect fires onopen again.
    FakeEventSource.instances[0].open();
    await vi.waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
  });

  it('hands an mcp_changed frame to the MCP store with its revision', async () => {
    const { runtimes, applyChange } = await load();
    runtimes.openEventChannel();
    FakeEventSource.instances[0].emit({ session_id: '', mcp_changed: { revision: 7 } });
    await vi.waitFor(() => expect(applyChange).toHaveBeenCalledWith(7));
  });

  it('reloads the task list on every open and routes task events to it without a session runtime', async () => {
    const { runtimes, hydrate, applyEvent } = await load();
    runtimes.openEventChannel();
    FakeEventSource.instances[0].open();
    await vi.waitFor(() => expect(hydrate).toHaveBeenCalledTimes(1));
    const payload = {
      event_type: 'task_started', task_id: 't1', kind: 'shell', title: 'sleep 9', status: 'running',
      timestamp: '2026-10-18T10:00:00Z',
    };
    // No runtime exists for this session: the list is global and still updates.
    FakeEventSource.instances[0].emit({ session_id: 'never-opened', task_event: payload });
    await vi.waitFor(() => expect(applyEvent).toHaveBeenCalledWith('never-opened', payload));
  });

  it('stays open when the last session runtime is dropped', async () => {
    const { runtimes } = await load();
    runtimes.openEventChannel();
    runtimes.getRuntime('sess-1');
    runtimes.dropRuntime('sess-1');
    expect(FakeEventSource.instances[0].closed).toBe(false);
  });
});

describe('workspace changes on the event channel', () => {
  it('turns a workspace_changed frame into the workspace-refresh event, naming its folder, folders and files', async () => {
    const { runtimes } = await load();
    runtimes.openEventChannel();
    const seen: unknown[] = [];
    const onRefresh = (e: Event) => seen.push((e as CustomEvent).detail);
    window.addEventListener('whisper-workspace-refresh', onRefresh);
    try {
      FakeEventSource.instances[0].emit({
        session_id: '',
        workspace_changed: { root: '/w', dirs: ['', 'app'], files: ['app/main.py'] },
      });
    } finally {
      window.removeEventListener('whisper-workspace-refresh', onRefresh);
    }
    expect(seen).toEqual([{ root: '/w', dirs: ['', 'app'], files: ['app/main.py'] }]);
  });
});

describe('background commands and the terminal on the event channel', () => {
  it('adds a finished command as a task_report row and asks for a wake', async () => {
    const requestWake = vi.fn();
    vi.doMock('@/hooks/chatStream/backgroundWake', () => ({ requestWake, flushPendingWakes: vi.fn() }));
    try {
      const { runtimes } = await load();
      runtimes.openEventChannel();
      const chat = runtimes.getChatStore('sess-w');
      const report = { task_id: 't1', command: 'make', status: 'completed', timestamp: '2026-10-28T17:00:00Z' };
      FakeEventSource.instances[0].emit({ session_id: 'sess-w', row_id: 'row-stored', task_report: report });
      FakeEventSource.instances[0].emit({ session_id: 'sess-w', task_wake: { task_ids: ['t1'] } });
      expect(chat.getState().messages).toEqual([
        // The row takes the id the server stored it under.
        { id: 'row-stored', role: 'task_report', content: '', timestamp: report.timestamp, taskReport: report },
      ]);
      await vi.waitFor(() => expect(requestWake).toHaveBeenCalledWith('sess-w', ['t1']));
    } finally {
      vi.doUnmock('@/hooks/chatStream/backgroundWake');
    }
  });

  it('drops the wake of a result the running turn has read, and asks for no wake', async () => {
    const requestWake = vi.fn();
    const dropWakes = vi.fn();
    vi.doMock('@/hooks/chatStream/backgroundWake', () => ({ requestWake, dropWakes, flushPendingWakes: vi.fn() }));
    try {
      const { runtimes } = await load();
      runtimes.openEventChannel();
      runtimes.getChatStore('sess-r');
      FakeEventSource.instances[0].emit({
        session_id: 'sess-r',
        task_wake: { task_ids: [], read_task_ids: ['t1'] },
      });
      await vi.waitFor(() => expect(dropWakes).toHaveBeenCalledWith('sess-r', ['t1']));
      expect(requestWake).not.toHaveBeenCalled();
    } finally {
      vi.doUnmock('@/hooks/chatStream/backgroundWake');
    }
  });

  it('asks the UI to show the terminal a command runs in, with no session runtime', async () => {
    const { runtimes } = await load();
    const { useUIStore } = await import('./uiStore');
    runtimes.openEventChannel();
    FakeEventSource.instances[0].emit({
      session_id: '',
      terminal_show: { terminal_id: 'p1', cwd: '/w', opened: true },
    });
    await vi.waitFor(() =>
      expect(useUIStore.getState().terminalShow).toMatchObject({ terminalId: 'p1', cwd: '/w' }),
    );
  });

  it('puts a background summary at its place, once, before a message sent since', async () => {
    const { runtimes } = await load();
    runtimes.openEventChannel();
    const chat = runtimes.getChatStore('sess-c');
    chat.getState().setHistory(
      [
        { id: 'u1', role: 'user', content: 'build', timestamp: '2026-12-06T10:00:00.000Z' },
        { id: 'a1', role: 'assistant', content: 'done', timestamp: '2026-12-06T10:00:10.000Z' },
        { id: 'u2', role: 'user', content: 'next', timestamp: '2026-12-06T10:00:12.000Z' },
      ],
      {},
      2,
    );
    const frame = { session_id: 'sess-c', compact_summary: { row: SUMMARY_ROW, history_rev: 2 } };
    FakeEventSource.instances[0].emit(frame);
    FakeEventSource.instances[0].emit(frame);
    expect(chat.getState().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'sum-1', 'u2']);
  });

  it('does not add a background summary to a window that holds another revision', async () => {
    const { runtimes } = await load();
    runtimes.openEventChannel();
    const chat = runtimes.getChatStore('sess-d');
    const first = { id: 'u1', role: 'user' as const, content: 'build', timestamp: '2026-12-06T10:00:00.000Z' };
    // An edit, a delete, a switch or a Clear came between.
    chat.getState().setHistory([first], {}, 3);
    FakeEventSource.instances[0].emit({
      session_id: 'sess-d',
      compact_summary: { row: SUMMARY_ROW, history_rev: 2 },
    });
    expect(chat.getState().messages.map((m) => m.id)).toEqual(['u1']);
  });

  it('loads the chat history again when another window changed its versions', async () => {
    const reloadHistory = vi.fn().mockResolvedValue(undefined);
    vi.doMock('./sessionStore', async (importOriginal) => ({
      ...(await importOriginal<typeof import('./sessionStore')>()),
      reloadHistory,
    }));
    try {
      const { runtimes } = await load();
      runtimes.openEventChannel();
      runtimes.getChatStore('sess-v').getState().setHistory([], {}, 3);
      // This window has that version already (it ran the operation).
      FakeEventSource.instances[0].emit({ session_id: 'sess-v', versions_changed: { history_rev: 3 } });
      FakeEventSource.instances[0].emit({ session_id: 'sess-v', versions_changed: { history_rev: 4 } });
      await vi.waitFor(() => expect(reloadHistory).toHaveBeenCalledWith('sess-v'));
      expect(reloadHistory).toHaveBeenCalledTimes(1);
    } finally {
      vi.doUnmock('./sessionStore');
    }
  });
});

describe('background agent cards on the event channel', () => {
  const card = (cardId: string, sessionId: string) => ({
    card_id: cardId, tool_use_id: `tu-${cardId}`, action: 'ws_edit_file', tool: 'Edit', category: 'write',
    preview: 'text', summary: 'Edit notes.md', payload: { path: 'notes.md' }, always_asks: true,
    session_id: sessionId, agent_id: 'a1', agent_name: 'notes-writer',
  });

  it('adds a card for a chat with no runtime, marks that chat, and drops the card when it closes', async () => {
    const { runtimes } = await load();
    const { useAgentApprovalStore } = await import('./agentApprovalStore');
    const { renderHook } = await import('@testing-library/react');
    runtimes.openEventChannel();
    const es = FakeEventSource.instances[0];
    const activity = renderHook(() => runtimes.useSessionActivity('never-opened'));
    expect(activity.result.current).toBeNull();

    es.emit({ session_id: 'never-opened', agent_approval: card('c1', 'never-opened') });
    expect(useAgentApprovalStore.getState().cards.map((c) => [c.cardId, c.sessionId, c.agentName]))
      .toEqual([['c1', 'never-opened', 'notes-writer']]);
    activity.rerender();
    expect(activity.result.current).toBe('approval');

    es.emit({ session_id: 'never-opened', agent_approval_closed: { card_id: 'c1', agent_id: 'a1', reason: 'stopped' } });
    expect(useAgentApprovalStore.getState().cards).toEqual([]);
    activity.rerender();
    expect(activity.result.current).toBeNull();
  });

  it('reloads the waiting cards on every open, so a card sent while it was down still shows', async () => {
    const { runtimes } = await load();
    const { useAgentApprovalStore } = await import('./agentApprovalStore');
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) =>
      String(input).endsWith('/api/approval/agent-cards')
        ? new Response(JSON.stringify({ cards: [card('c9', 'sess-a')] }), {
          status: 200, headers: { 'Content-Type': 'application/json' },
        })
        : new Response('{}', { status: 200 }),
    );
    try {
      runtimes.openEventChannel();
      FakeEventSource.instances[0].open();
      await vi.waitFor(() => expect(useAgentApprovalStore.getState().cards.map((c) => c.cardId)).toEqual(['c9']));
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
