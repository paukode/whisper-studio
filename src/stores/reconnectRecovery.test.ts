/**
 * A fresh send in a chat that was open while the event channel was down
 * waits until the chat loaded its stored history again: the rows the channel
 * missed (a summary, a report) travel in that send, one time. A failed or
 * slow recovery refuses the send with a toast. An answer to a card does not
 * wait.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/types/chat';
import type { Session } from '@/types/session';

vi.mock('@/api/sessions', () => ({
  getSessions: vi.fn(),
  getSession: vi.fn(),
  createSession: vi.fn(),
  updateSession: vi.fn().mockResolvedValue({ ok: true, stale: false }),
  deleteSession: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  setSessionFlags: vi.fn(),
  branchSession: vi.fn(),
}));

import * as api from '@/api/sessions';
import { sendChatTurn } from '@/hooks/useChatStream';
import { dropRuntime, getRuntime, useRuntimeIndex } from './sessionRuntimes';
import { noteServerHolds, useSessionStore } from './sessionStore';
import { useUIStore } from './uiStore';
import {
  _resetRecoveries,
  awaitRecovery,
  markChannelDown,
  RECOVERY_WAIT_MS,
  recoverOnReconnect,
} from './reconnectRecovery';

const SID = 'recover-sess';
const LOADED: ChatMessage[] = [
  { id: 'u1', role: 'user', content: 'build it', timestamp: '2026-12-07T10:00:00Z' },
  { id: 'a1', role: 'assistant', content: 'Started.', timestamp: '2026-12-07T10:00:01Z' },
];
const REPORT: ChatMessage = {
  id: 'rep-1', role: 'task_report', content: '', timestamp: '2026-12-07T10:00:20Z',
  taskReport: { task_id: 't1', command: 'make', status: 'completed', timestamp: '2026-12-07T10:00:20Z' },
};
const stored = { id: SID, title: 'T', chatHistory: [...LOADED, REPORT], forks: {}, historyRev: 2 } as unknown as Session;

function emptySSEResponse(): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

describe('a send after the event channel dropped', () => {
  let bodies: Array<Record<string, unknown>>;
  beforeEach(() => {
    _resetRecoveries();
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    useSessionStore.setState({ currentSessionId: SID, sessions: [], liveSessions: {
      [SID]: { id: SID, title: 'T', customTitle: false, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
        segments: [], chatHistory: LOADED, speakerNames: {} },
    } });
    const entry = getRuntime(SID);
    entry.chat.getState().setHistory(LOADED, {}, 2);
    entry.hydrated = true;
    noteServerHolds(SID);
    bodies = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
      if (String(url).includes('/api/chat')) bodies.push(JSON.parse(String(init?.body ?? '{}')));
      return emptySSEResponse();
    });
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.mocked(api.getSession).mockReset();
  });

  it('waits for the reload, then carries the missed row one time', async () => {
    let answer: (s: Session) => void = () => {};
    vi.mocked(api.getSession).mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    markChannelDown([SID]);
    recoverOnReconnect([SID]);

    const sent = sendChatTurn('what did make print?', { sessionId: SID });
    await new Promise((r) => setTimeout(r, 0));
    expect(bodies).toEqual([]);
    expect(getRuntime(SID).chat.getState().messages.map((m) => m.id)).toEqual(['u1', 'a1']);

    answer(stored);
    expect(await sent).toBe(true);
    const history = bodies[0].history as Array<{ id?: string; role: string }>;
    expect(history.filter((m) => m.role === 'task_report')).toHaveLength(1);
    expect(history.map((m) => m.role)).toEqual(['user', 'assistant', 'task_report']);
  });

  it.each(['down', 'up'] as const)('waits for the second outage even if the first read finishes while %s', async (channel) => {
    vi.useFakeTimers();
    const answers: Array<(s: Session) => void> = [];
    vi.mocked(api.getSession).mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
    markChannelDown([SID]);
    const sent = sendChatTurn('what did make print?', { sessionId: SID });
    recoverOnReconnect([SID]);
    await vi.advanceTimersByTimeAsync(0);
    expect(answers).toHaveLength(1);

    markChannelDown([SID]);
    if (channel === 'up') recoverOnReconnect([SID]);
    answers[0]({ ...stored, chatHistory: LOADED });
    await vi.advanceTimersByTimeAsync(0);
    expect(bodies).toEqual([]);
    if (channel === 'down') {
      expect(answers).toHaveLength(1);
      recoverOnReconnect([SID]);
      await vi.advanceTimersByTimeAsync(0);
    }
    expect(answers).toHaveLength(2);
    answers[1](stored);
    expect(await sent).toBe(true);
    const history = bodies[0].history as Array<{ role: string }>;
    expect(history.map((m) => m.role)).toEqual(['user', 'assistant', 'task_report']);
  });

  it('does not refuse a waiting send when the obsolete read fails', async () => {
    let fail!: (e: Error) => void;
    vi.mocked(api.getSession).mockReturnValueOnce(new Promise((_, reject) => { fail = reject; })).mockResolvedValueOnce(stored);
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    const waiting = awaitRecovery(SID);
    await new Promise((r) => setTimeout(r, 0));
    expect(api.getSession).toHaveBeenCalledTimes(1);
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    fail(new Error('old request failed'));
    expect(await waiting).toBe(true);
    expect(api.getSession).toHaveBeenCalledTimes(2);
  });

  it('waits for the next open if the chat becomes quiet during another outage', async () => {
    vi.mocked(api.getSession).mockResolvedValue(stored);
    const chat = getRuntime(SID).chat;
    chat.setState({ versionsBusy: true });
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    const waiting = awaitRecovery(SID);
    markChannelDown([SID]);
    chat.setState({ versionsBusy: false });
    await new Promise((r) => setTimeout(r, 0));
    expect(api.getSession).not.toHaveBeenCalled();
    recoverOnReconnect([SID]);
    expect(await waiting).toBe(true);
    expect(api.getSession).toHaveBeenCalledTimes(1);
  });

  it('a failed reload sends nothing and says why', async () => {
    vi.mocked(api.getSession).mockRejectedValue(new Error('offline'));
    const toast = vi.spyOn(useUIStore.getState(), 'addToast');
    markChannelDown([SID]);
    recoverOnReconnect([SID]);

    expect(await sendChatTurn('hello', { sessionId: SID })).toBe(false);

    expect(bodies).toEqual([]);
    expect(getRuntime(SID).chat.getState().messages.map((m) => m.id)).toEqual(['u1', 'a1']);
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining('Your text is kept') }));
  });

  it('a channel that stays down refuses after the wait', async () => {
    vi.useFakeTimers();
    markChannelDown([SID]);
    const waited = awaitRecovery(SID);
    await vi.advanceTimersByTimeAsync(RECOVERY_WAIT_MS + 1);
    expect(await waited).toBe(false);
    expect(api.getSession).not.toHaveBeenCalled();
  });

  it('a chat left out of the reconnect loads when its next send waits', async () => {
    vi.mocked(api.getSession).mockResolvedValueOnce(stored);
    markChannelDown([SID]);
    recoverOnReconnect([]);
    expect(await awaitRecovery(SID)).toBe(true);
    expect(api.getSession).toHaveBeenCalledTimes(1);
  });

  it('a dropped chat forgets its recovery', async () => {
    markChannelDown([SID]);
    const waiting = awaitRecovery(SID);
    dropRuntime(SID);
    recoverOnReconnect([]);
    expect(await waiting).toBe(true);
    expect(api.getSession).not.toHaveBeenCalled();
  });

  it('a failed reload is tried again by the next send', async () => {
    vi.mocked(api.getSession).mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(stored);
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    expect(await awaitRecovery(SID)).toBe(false);
    expect(await awaitRecovery(SID)).toBe(true);
    expect(api.getSession).toHaveBeenCalledTimes(2);
  });

  it('waits on a new outage instead of reusing the last failure', async () => {
    vi.mocked(api.getSession).mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(stored);
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    expect(await awaitRecovery(SID)).toBe(false);

    markChannelDown([SID]);
    const waiting = awaitRecovery(SID);
    recoverOnReconnect([SID]);
    expect(await waiting).toBe(true);
    expect(api.getSession).toHaveBeenCalledTimes(2);
  });

  it('a turn that starts while the reload is on its way makes it load again once quiet', async () => {
    const answers: Array<(s: Session) => void> = [];
    vi.mocked(api.getSession).mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    await new Promise((r) => setTimeout(r, 0));
    expect(answers).toHaveLength(1);

    const chat = getRuntime(SID).chat;
    chat.setState({ isStreaming: true });
    answers[0](stored);
    await new Promise((r) => setTimeout(r, 0));
    expect(chat.getState().messages.map((m) => m.id)).toEqual(['u1', 'a1']);

    chat.setState({ isStreaming: false });
    await new Promise((r) => setTimeout(r, 0));
    expect(answers).toHaveLength(2);
    answers[1](stored);
    expect(await awaitRecovery(SID)).toBe(true);
    expect(chat.getState().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'rep-1']);
  });

  it('an answer to a card does not wait for the reload', async () => {
    vi.mocked(api.getSession).mockReturnValue(new Promise(() => {}));
    markChannelDown([SID]);
    recoverOnReconnect([SID]);

    await sendChatTurn('', { sessionId: SID, approvedToolResult: { tool_use_id: 'tu_q', content: 'sqlite' } });

    expect(bodies).toHaveLength(1);
  });
});
