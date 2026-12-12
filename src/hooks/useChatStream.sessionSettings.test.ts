/**
 * Each session runs on its own model settings (stores/sessionModelSettings):
 * a turn sends the settings of the session it is bound to, never those of
 * the session in view, and the welcome composer starts its session on the
 * latest pick.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { sendChatTurn } from './useChatStream';
import { requestWake, _resetPendingWakes } from './chatStream/backgroundWake';
import { turnModelSettings } from './chatStream/turnSettings';
import { dropRuntime, getChatStore, getRuntime, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { setSessionModel, setSessionUltracode } from '@/stores/sessionModelSettings';
import type { ModelSettings, Session } from '@/types/session';
import type { ModelEntry } from '@/types/settings';

vi.mock('@/components/chat/dataRetentionConsent', () => ({ ensureRetentionEnabled: vi.fn(async () => true) }));

const OPUS: ModelEntry = { key: 'opus', name: 'Opus', effort_levels: ['low', 'high', 'max'], supports_ultracode: true };
const SONNET: ModelEntry = { key: 'sonnet', name: 'Sonnet', effort_levels: ['low', 'high'], supports_ultracode: true };

function sseResponse(): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

type Body = Record<string, unknown>;
type FetchSpy = { mock: { calls: unknown[][] } };

const requests = (spy: FetchSpy, part: string): Array<{ method: string; body: Body }> =>
  spy.mock.calls
    .filter((c) => String(c[0]).includes(part))
    .map((c) => {
      const init = c[1] as RequestInit | undefined;
      return { method: init?.method ?? 'GET', body: JSON.parse(String(init?.body ?? '{}')) as Body };
    });

function live(id: string, modelSettings?: ModelSettings): Session {
  return {
    id, title: id, customTitle: false, generatedTitle: false, createdAt: '', updatedAt: 'then',
    segments: [], chatHistory: [], speakerNames: {}, ...(modelSettings ? { modelSettings } : {}),
  };
}

describe('turns and per-session model settings', () => {
  let settings: ReturnType<typeof useSettingsStore.getState>;
  let spy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    settings = useSettingsStore.getState();
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    _resetPendingWakes();
    useSettingsStore.setState({
      models: [OPUS, SONNET],
      selectedModel: 'sonnet',
      effortLevel: 'high',
      localThinkingLevel: 'medium',
      ultracode: false,
      dataRetentionEnabled: true,
    });
    useSessionStore.setState({
      currentSessionId: 'A',
      sessions: [],
      liveSessions: {
        A: live('A', { model: 'sonnet', effortLevel: 'low', localThinkingLevel: 'medium', ultracode: false }),
        B: live('B', { model: 'opus', effortLevel: 'max', localThinkingLevel: 'medium', ultracode: true }),
        OLD: live('OLD'),
      },
    });
    spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => sseResponse());
  });

  afterEach(() => {
    useSettingsStore.setState(settings);
    useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
    vi.restoreAllMocks();
  });

  it('a wake in B while A is in view with another model sends B\'s settings', async () => {
    getRuntime('B').hydrated = true;
    requestWake('B', ['task-1']);
    await vi.waitFor(() => expect(requests(spy, '/api/chat')).toHaveLength(1));
    expect(requests(spy, '/api/chat')[0].body).toMatchObject({
      session_id: 'B', model: 'opus', effort_level: 'max', ultracode: true,
      runtime_wake: { task_ids: ['task-1'] },
    });
  });

  it('a send bound to B runs on B\'s settings, whatever the session in view shows', async () => {
    await sendChatTurn('hi', { sessionId: 'B' });
    expect(requests(spy, '/api/chat')[0].body).toMatchObject({ model: 'opus', effort_level: 'max', ultracode: true });
  });

  it('a change in B does not change A, and A\'s next turn runs on its own settings', async () => {
    const before = turnModelSettings('A');
    setSessionModel('B', 'opus');
    setSessionUltracode('B', false);
    expect(turnModelSettings('A')).toEqual(before);
    await sendChatTurn('hi', { sessionId: 'A' });
    expect(requests(spy, '/api/chat')[0].body).toMatchObject({ model: 'sonnet', effort_level: 'low', ultracode: false });
  });

  it('a change in B while A streams leaves A\'s running turn on its own settings', async () => {
    let release: (r: Response) => void = () => {};
    spy.mockImplementationOnce(() => new Promise<Response>((resolve) => { release = resolve; }));
    const running = sendChatTurn('hi', { sessionId: 'A' });
    await vi.waitFor(() => expect(getChatStore('A').getState().isStreaming).toBe(true));
    setSessionModel('B', 'sonnet');
    setSessionUltracode('B', true);
    release(sseResponse());
    await running;
    expect(requests(spy, '/api/chat')[0].body).toMatchObject({ model: 'sonnet', effort_level: 'low', ultracode: false });
    expect(useSessionStore.getState().liveSessions.A.modelSettings).toEqual(
      { model: 'sonnet', effortLevel: 'low', localThinkingLevel: 'medium', ultracode: false });
  });

  it('an old session shows the latest pick and stores it at its next turn', async () => {
    expect(useSessionStore.getState().liveSessions.OLD.modelSettings).toBeUndefined();
    expect(turnModelSettings('OLD')).toEqual({ model: 'sonnet', effort_level: 'high', ultracode: false });
    await sendChatTurn('hi', { sessionId: 'OLD' });
    expect(useSessionStore.getState().liveSessions.OLD.modelSettings).toEqual(
      { model: 'sonnet', effortLevel: 'high', localThinkingLevel: 'medium', ultracode: false });
    // The latest pick moves on; the old session keeps what it stored.
    setSessionModel(null, 'opus');
    expect(turnModelSettings('OLD').model).toBe('sonnet');
  });

  it('a send into a session still loading waits for its settings, not the latest pick', async () => {
    // Opened from the sidebar: switchSession set it current and its GET runs.
    let loaded: () => void = () => {};
    const entry = getRuntime('S');
    entry.hydrating = new Promise<void>((resolve) => {
      loaded = () => {
        useSessionStore.setState((s) => ({
          liveSessions: { ...s.liveSessions, S: live('S', { model: 'opus', effortLevel: 'max', ultracode: true }) },
        }));
        entry.hydrated = true;
        entry.hydrating = null;
        resolve();
      };
    });
    useSessionStore.setState({ currentSessionId: 'S' });
    const sent = sendChatTurn('hi');
    await Promise.resolve();
    expect(requests(spy, '/api/chat')).toHaveLength(0);
    loaded();
    expect(await sent).toBe(true);
    expect(requests(spy, '/api/chat')[0].body).toMatchObject({
      session_id: 'S', model: 'opus', effort_level: 'max', ultracode: true,
    });
  });

  it('a session whose metadata did not load is not sent into', async () => {
    useSessionStore.setState({ currentSessionId: 'FAILED' });
    expect(await sendChatTurn('hi')).toBe(false);
    expect(requests(spy, '/api/chat')).toHaveLength(0);
    expect(getChatStore('FAILED').getState().messages).toEqual([]);
  });

  it('the welcome composer starts its session on exactly the latest pick', async () => {
    useSettingsStore.setState({ selectedModel: 'opus', effortLevel: 'max', ultracode: true });
    await sendChatTurn('hello', { sessionId: null });
    const id = useSessionStore.getState().currentSessionId!;
    const expected = { model: 'opus', effortLevel: 'max', localThinkingLevel: 'medium', ultracode: true };
    expect(useSessionStore.getState().liveSessions[id].modelSettings).toEqual(expected);
    const created = requests(spy, `/api/sessions/${id}`).find((r) => r.method === 'PUT');
    expect(created?.body.modelSettings).toEqual(expected);
    expect(requests(spy, '/api/chat')[0].body).toMatchObject({ model: 'opus', effort_level: 'max', ultracode: true });
  });
});
