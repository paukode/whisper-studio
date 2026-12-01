/**
 * Cover the parts of chatStore that drive the most user-visible behaviour:
 * message append, approval queue ordering, and finishStream atomicity.
 *
 * Each test resets the store so cases stay isolated.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { createChatStore, type PendingApproval } from './chatStore';
import type { ChatMessage, Delivery, ToolUseEvent } from '@/types/chat';

let store: ReturnType<typeof createChatStore>;

function reset() {
  // A fresh store per test — exactly how the runtime registry hands one
  // to each session.
  store = createChatStore();
}

const userMessage = (text: string): ChatMessage => ({
  role: 'user',
  content: text,
  timestamp: new Date().toISOString(),
});

beforeEach(reset);
afterEach(reset);

describe('chatStore — messages', () => {
  it('addMessage appends to the messages list', () => {
    store.getState().addMessage(userMessage('hello'));
    store.getState().addMessage(userMessage('world'));
    expect(store.getState().messages.map((m) => m.content)).toEqual(['hello', 'world']);
  });

  it('clearMessages wipes messages and stream state', () => {
    store.getState().addMessage(userMessage('hello'));
    store.setState({
      isStreaming: true,
      currentStreamContent: 'partial',
      currentThinkingContent: 'partial-thinking',
    });
    store.getState().clearMessages();
    const s = store.getState();
    expect(s.messages).toEqual([]);
    expect(s.isStreaming).toBe(false);
    expect(s.currentStreamContent).toBe('');
    expect(s.currentThinkingContent).toBe('');
  });

  it('deleteMessages removes exactly the given rows, in any order, in one update', () => {
    for (const text of ['q', 'a1', 'a2', 'a3', 'next']) store.getState().addMessage(userMessage(text));
    let updates = 0;
    const off = store.subscribe(() => { updates += 1; });
    store.getState().deleteMessages([1, 3, 2, 3, 99]);
    off();
    expect(updates).toBe(1);
    expect(store.getState().messages.map((m) => m.content)).toEqual(['q', 'next']);
  });
});

describe('chatStore — finishStream atomicity', () => {
  it('clears stream state and appends the final message in one update', () => {
    store.setState({
      isStreaming: true,
      currentStreamContent: 'streaming...',
      currentThinkingContent: 'thinking...',
    });
    const final: ChatMessage = {
      role: 'assistant',
      content: 'final answer',
      timestamp: new Date().toISOString(),
    };
    store.getState().finishStream(final);
    const s = store.getState();
    expect(s.isStreaming).toBe(false);
    expect(s.currentStreamContent).toBe('');
    expect(s.currentThinkingContent).toBe('');
    expect(s.messages).toHaveLength(1);
    expect(s.messages[0]).toBe(final);
  });

  it('without a message argument it just clears stream state', () => {
    store.setState({ isStreaming: true, currentStreamContent: 'x' });
    store.getState().finishStream();
    expect(store.getState().isStreaming).toBe(false);
    expect(store.getState().messages).toEqual([]);
  });
});

describe('chatStore: updateStreamToolUse', () => {
  const row = (
    toolId: string,
    toolName: string,
    status: ToolUseEvent['status'] = 'running',
  ): ToolUseEvent => ({ toolId, toolName, input: {}, status });
  const rows = () => store.getState().currentStreamToolUse;

  it('two parallel same-named calls each take their own result by id', () => {
    store.setState({ currentStreamToolUse: [row('tu_1', 'ws_read_file'), row('tu_2', 'ws_read_file')] });
    store.getState().updateStreamToolUse('tu_2', { status: 'complete', result: 'B' });
    store.getState().updateStreamToolUse('tu_1', { status: 'error', result: 'A', isError: true, exitCode: null });
    expect(rows()).toMatchObject([
      { toolId: 'tu_1', status: 'error', result: 'A', isError: true, exitCode: null },
      { toolId: 'tu_2', status: 'complete', result: 'B' },
    ]);
  });

  it('rows from untagged frames are keyed by name: the first still running takes the update', () => {
    store.setState({ currentStreamToolUse: [row('task_create', 'task_create'), row('task_create', 'task_create')] });
    store.getState().updateStreamToolUse('task_create', { status: 'complete', result: 'created 1' });
    store.getState().updateStreamToolUse('task_create', { status: 'complete', result: 'created 2' });
    expect(rows().map((r) => r.result)).toEqual(['created 1', 'created 2']);
  });

  it('a key that matches no running row changes nothing', () => {
    const done: ToolUseEvent = { ...row('tu_1', 'ws_read_file', 'complete'), result: 'A' };
    store.setState({ currentStreamToolUse: [done] });
    store.getState().updateStreamToolUse('tu_1', { result: 'late' });
    // The name is not the key of a row from a tagged frame.
    store.getState().updateStreamToolUse('ws_read_file', { result: 'by name' });
    expect(rows()).toEqual([done]);
  });
});

describe('chatStore — approval queue', () => {
  const make = (id: string, action = 'write'): PendingApproval => ({
    cardId: 'card-1',
    toolUseId: id,
    action,
    category: action === 'cli' || action === 'command' ? 'cli' : action === 'delete' ? 'delete' : 'write',
    preview: 'diff',
    summary: `Write /tmp/${id}`,
    payload: { path: '/tmp/' + id },
    sessionId: 'sess1',
    alwaysAsks: false,
    turnSettings: { model: 'm', effort_level: 'normal' },
  });

  it('first enqueued approval becomes the current; siblings queue', () => {
    store.getState().enqueueApproval(make('a'));
    store.getState().enqueueApproval(make('b'));
    store.getState().enqueueApproval(make('c'));
    const s = store.getState();
    expect(s.currentApproval?.toolUseId).toBe('a');
    expect(s.approvalQueue.map((a) => a.toolUseId)).toEqual(['b', 'c']);
  });

  it('showNextApproval drains the queue in FIFO order', () => {
    store.getState().enqueueApproval(make('a'));
    store.getState().enqueueApproval(make('b'));
    store.getState().enqueueApproval(make('c'));

    store.getState().showNextApproval();
    expect(store.getState().currentApproval?.toolUseId).toBe('b');
    expect(store.getState().approvalQueue.map((a) => a.toolUseId)).toEqual(['c']);

    store.getState().showNextApproval();
    expect(store.getState().currentApproval?.toolUseId).toBe('c');
    expect(store.getState().approvalQueue).toEqual([]);

    store.getState().showNextApproval();
    expect(store.getState().currentApproval).toBeNull();
  });

  // Routing on session memory (allow → execute, deny → refuse) is the CALLER's
  // job — sseStream decides before it ever enqueues. enqueueApproval used to
  // re-check `sessionApprovals` and return early for those two modes, so
  // anything that reached it with a pre-approved (or pre-blocked) category
  // vanished: no card, no queue entry, and a paused turn with nothing left to
  // resume it. Showing a card the user may not have needed is the safe failure.
  it('shows an approval whose category is already allowed rather than dropping it', () => {
    store.setState({
      sessionApprovals: { write: 'allow', delete: 'ask', cli: 'ask' },
    });
    store.getState().enqueueApproval(make('write-1', 'write'));
    expect(store.getState().currentApproval?.toolUseId).toBe('write-1');
  });

  it('shows an approval whose category is blocked rather than dropping it', () => {
    store.setState({
      sessionApprovals: { write: 'deny', delete: 'ask', cli: 'ask' },
    });
    store.getState().enqueueApproval(make('write-2', 'write'));
    expect(store.getState().currentApproval?.toolUseId).toBe('write-2');
  });
});

describe('chatStore — session usage totals', () => {
  it('accumulates each turn into the session totals', () => {
    // Turn 1, streamed as two usage frames (running totals within the turn).
    store.getState().setUsage(40_000, 500, 0.2, 40_000, 200_000);
    store.getState().setUsage(60_000, 2_000, 0.3, 60_000, 200_000);
    expect(store.getState().sessionInputTokens).toBe(60_000);
    expect(store.getState().sessionOutputTokens).toBe(2_000);
    expect(store.getState().sessionCost).toBeCloseTo(0.3, 6);

    // Turn 2: startTurn clears the per-turn fields, so the next frame's
    // totals must add to the session rather than replace it.
    store.getState().startTurn('streaming');
    store.getState().setUsage(58_400, 2_012, 0.1679, 58_400, 200_000);
    expect(store.getState().inputTokens).toBe(58_400);
    expect(store.getState().sessionInputTokens).toBe(118_400);
    expect(store.getState().sessionOutputTokens).toBe(4_012);
    expect(store.getState().sessionCost).toBeCloseTo(0.4679, 6);
  });

  it('accumulates the cached part of each turn, and starts a turn with it unknown', () => {
    expect(store.getState().cacheReadTokens).toBeNull();
    store.getState().setUsage(40_000, 500, 0.2, 40_000, 200_000, 30_000);
    store.getState().setUsage(60_000, 2_000, 0.3, 60_000, 200_000, 45_000);
    expect(store.getState().cacheReadTokens).toBe(45_000);
    expect(store.getState().sessionCacheReadTokens).toBe(45_000);

    store.getState().startTurn('streaming');
    expect(store.getState().cacheReadTokens).toBeNull();
    store.getState().setUsage(58_400, 2_012, 0.1679, 58_400, 200_000, 58_000);
    expect(store.getState().sessionCacheReadTokens).toBe(103_000);
  });

  it('never subtracts when a turn restarts mid-flight', () => {
    store.getState().setUsage(50_000, 1_000, 0.25);
    // An approval resume re-enters the loop and starts its own count lower;
    // the session total holds and grows from there.
    store.getState().setUsage(10_000, 100, 0.05);
    expect(store.getState().sessionInputTokens).toBe(50_000);
    expect(store.getState().sessionCost).toBeCloseTo(0.25, 6);
  });

  it('hydrateSessionUsage seeds totals without lowering a live count', () => {
    store.getState().hydrateSessionUsage(500_000, 20_000, 3.5);
    expect(store.getState().sessionInputTokens).toBe(500_000);
    expect(store.getState().sessionOutputTokens).toBe(20_000);
    expect(store.getState().sessionCost).toBeCloseTo(3.5, 6);

    // A turn that streamed while the fetch was in flight stays counted.
    store.getState().hydrateSessionUsage(400_000, 10_000, 2.0);
    expect(store.getState().sessionInputTokens).toBe(500_000);
    expect(store.getState().sessionCost).toBeCloseTo(3.5, 6);
  });
});

describe('chatStore: live deliveries', () => {
  const report: Delivery = { kind: 'file', target: '/tmp/report.html', label: 'report.html' };
  const push: Delivery = { kind: 'push', target: 'main', label: 'main' };
  const reply = (content: string): ChatMessage => ({
    role: 'assistant',
    content,
    timestamp: new Date().toISOString(),
  });

  it('go to the last assistant message when a stream ends with no message to take them', () => {
    store.getState().addMessage(userMessage('write it'));
    store.getState().startTurn('streaming');
    store.getState().flushStreamSegment(reply('Saved report.html.'));
    // The frame came after its text was committed, and no text followed.
    store.getState().addLiveDeliveries([report]);
    store.getState().addMessage({ role: 'cron_event', content: '', timestamp: 't' });
    store.getState().finishStream();
    const s = store.getState();
    expect(s.messages[1].deliveries).toEqual([report]);
    expect(s.messages[2].deliveries).toBeUndefined();
    expect(s.liveDeliveries).toEqual([]);
  });

  it('never carry over into the next stream: what one left is settled on its reply first', () => {
    store.getState().startTurn('streaming');
    store.getState().addMessage(reply('Pushed main.'));
    store.getState().addLiveDeliveries([push]);
    store.getState().addMessage(userMessage('and tag it'));
    store.getState().startTurn('streaming');
    expect(store.getState().messages[0].deliveries).toEqual([push]);
    expect(store.getState().liveDeliveries).toEqual([]);

    store.getState().finishStream(reply('Tagged v1.0.'));
    expect(store.getState().messages[2].deliveries).toBeUndefined();
  });

  it('read after their stream was finalized go straight to its reply', () => {
    store.getState().startTurn('streaming');
    store.getState().finishStream({ ...reply('Saved report.html. (Stopped)'), stopped: true });
    store.getState().addLiveDeliveries([report]);
    expect(store.getState().messages[0].deliveries).toEqual([report]);
    expect(store.getState().liveDeliveries).toEqual([]);
  });

  it('are taken once: a message built outside the store gets them, the next commit does not', () => {
    store.getState().startTurn('streaming');
    store.getState().addLiveDeliveries([report]);
    expect(store.getState().takeDeliveries()).toEqual([report]);
    expect(store.getState().takeDeliveries()).toBeUndefined();
    store.getState().finishStream(reply('Done.'));
    expect(store.getState().messages[0].deliveries).toBeUndefined();
  });
});

describe('chatStore: wait tools close their wait', () => {
  const tool = (toolId: string, toolName: string): ToolUseEvent => ({ toolId, toolName, input: {}, status: 'running' });
  const segment: ChatMessage = { role: 'assistant', content: 'part', timestamp: new Date().toISOString() };
  const openSpans = () => store.getState().waitSpans.filter((s) => s.end === null);

  it('a sleep whose row a segment flush committed still ends its wait', () => {
    store.getState().addStreamToolUse(tool('tu_sleep', 'sleep'));
    expect(openSpans()).toHaveLength(1);
    // A card frame from a parallel call commits the rows above it.
    store.getState().flushStreamSegment(segment);
    expect(store.getState().currentStreamToolUse).toEqual([]);
    store.getState().updateStreamToolUse('tu_sleep', { status: 'complete', result: 'slept' });
    expect(store.getState().waitReasons).toEqual({});
    expect(openSpans()).toHaveLength(0);
  });

  it('two untagged sleeps keep the wait open until the second one ends', () => {
    store.getState().addStreamToolUse(tool('sleep', 'sleep'));
    store.getState().addStreamToolUse(tool('sleep', 'sleep'));
    store.getState().updateStreamToolUse('sleep', { status: 'complete', result: 'one' });
    expect(openSpans()).toHaveLength(1);
    store.getState().updateStreamToolUse('sleep', { status: 'complete', result: 'two' });
    expect(store.getState().waitReasons).toEqual({});
    expect(openSpans()).toHaveLength(0);
  });

  it('a result for a tool that does not wait leaves an open wait alone', () => {
    store.getState().addStreamToolUse(tool('tu_sleep', 'sleep'));
    store.getState().addStreamToolUse(tool('tu_read', 'ws_read_file'));
    store.getState().updateStreamToolUse('tu_read', { status: 'complete', result: 'A' });
    expect(openSpans()).toHaveLength(1);
  });

  describe('turn phase', () => {
    it('isStreaming follows the phase, and every startTurn counts a new leg', () => {
      const store = createChatStore();
      expect(store.getState().turnPhase).toBe('idle');
      const a = store.getState().startTurn('starting');
      expect(store.getState()).toEqual(expect.objectContaining({ turnPhase: 'starting', isStreaming: true }));
      const b = store.getState().startTurn('streaming');
      expect(b).toBeGreaterThan(a);
      store.getState().finishStream();
      expect(store.getState()).toEqual(expect.objectContaining({ turnPhase: 'idle', isStreaming: false }));
    });

    it('a replaced leg adds its last message but cannot end the leg that replaced it', () => {
      const store = createChatStore();
      const old = store.getState().startTurn('streaming');
      const newer = store.getState().startTurn('streaming');
      store.getState().appendStreamToken('the newer reply');

      store.getState().finishStream({ role: 'assistant', content: '(Stopped)', timestamp: 't1' }, old);

      expect(store.getState().turnPhase).toBe('streaming');
      expect(store.getState().currentStreamContent).toBe('the newer reply');
      expect(store.getState().messages.map((m) => m.content)).toEqual(['(Stopped)']);
      store.getState().finishStream(undefined, newer);
      expect(store.getState().turnPhase).toBe('idle');
    });
  });
});
