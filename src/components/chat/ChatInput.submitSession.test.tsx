import { act, render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { getChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { pressKey, typeInto } from '@/test/composer';
import { loadedSessions } from '@/test/loadedSessions';
import { sendChatTurn } from '@/hooks/useChatStream';
import { awaitRecovery } from '@/stores/reconnectRecovery';
import { setSessionGoal } from '@/api/goals';
import { ChatInput } from './ChatInput';

vi.mock('@/api/goals', async (original) => ({ ...await original<typeof import('@/api/goals')>(), setSessionGoal: vi.fn() }));
vi.mock('@/stores/reconnectRecovery', async (original) => ({
  ...await original<typeof import('@/stores/reconnectRecovery')>(), awaitRecovery: vi.fn(),
}));

const A = 'submit-owner';
const B = 'viewed-instead';
const requests: Array<{ session_id: string; question: string; midturn?: boolean }> = [];

function renderComposer() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Composer() {
    const id = useSessionStore((s) => s.currentSessionId);
    return <ChatInput sessionId={id} />;
  }
  render(<QueryClientProvider client={client}><ThemeProvider><Composer /></ThemeProvider></QueryClientProvider>);
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => { resolve = res; });
  return { promise, resolve };
}

const switchToB = () => act(() => useSessionStore.setState({ currentSessionId: B }));

beforeEach(() => {
  requests.length = 0;
  vi.mocked(awaitRecovery).mockReset().mockResolvedValue(true);
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    if (url === '/api/chat') {
      requests.push(JSON.parse(String(init?.body)));
      return Response.json({ queued_into_running_turn: true });
    }
    return Response.json({});
  });
  useSessionStore.setState({ currentSessionId: A, liveSessions: loadedSessions(A, B), sessions: [] });
  useSettingsStore.setState({ models: [{ key: 'm', name: 'Model' }], selectedModel: 'm', needsLocalModel: false });
  for (const id of [A, B]) {
    getChatStore(id).getState().finishStream();
    getChatStore(id).getState().setMessages([]);
  }
});
afterEach(() => vi.restoreAllMocks());

describe('a send belongs to the chat that submitted it', () => {
  it('waits for the original chat and posts its message there after a switch', async () => {
    const recovery = deferred<boolean>();
    vi.mocked(awaitRecovery).mockReturnValueOnce(recovery.promise);
    renderComposer();
    typeInto('for A only');
    pressKey('Enter');
    expect(awaitRecovery).toHaveBeenCalledWith(A);
    switchToB();
    expect(requests).toEqual([]);
    await act(async () => recovery.resolve(true));

    expect(requests).toEqual([expect.objectContaining({ session_id: A, question: 'for A only' })]);
    expect(getChatStore(A).getState().messages.map((m) => m.content)).toEqual(['for A only']);
    expect(getChatStore(B).getState().messages).toEqual([]);
  });

  it('binds a send without an explicit session before its own recovery wait', async () => {
    const recovery = deferred<boolean>();
    vi.mocked(awaitRecovery).mockReturnValueOnce(recovery.promise);
    const sent = sendChatTurn('also for A');
    expect(awaitRecovery).toHaveBeenCalledWith(A);
    switchToB();
    recovery.resolve(true);
    expect(await sent).toBe(true);
    expect(requests).toEqual([expect.objectContaining({ session_id: A, question: 'also for A' })]);
  });

  it.each([false, true])('keeps /goal in the chat it updated (streaming: %s)', async (streaming) => {
    const goal = deferred<void>();
    vi.mocked(setSessionGoal).mockReturnValueOnce(goal.promise);
    if (streaming) getChatStore(A).getState().startTurn('streaming');
    renderComposer();
    typeInto('/goal explain the result');
    pressKey('Enter', { metaKey: true });
    expect(setSessionGoal).toHaveBeenCalledWith(A, 'explain the result');
    switchToB();
    await act(async () => goal.resolve());
    expect(requests).toEqual([expect.objectContaining({
      session_id: A, question: 'explain the result', ...(streaming ? { midturn: true } : {}),
    })]);
  });
});
