/**
 * `onlyIfIdle` (the /init send): the idle claim runs after the consent
 * prompt, with no await between it and the claim. A turn that started while
 * the prompt was open is never replaced, and a waiting card is never closed.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { sendChatTurn } from './useChatStream';
import { registerStreamController, releaseStreamController } from './chatStream/streamControl';
import { dropRuntime, getChatStore, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { loadedSessions } from '@/test/loadedSessions';

const ensureRetentionEnabled = vi.hoisted(() => vi.fn(async () => true));
vi.mock('@/components/chat/dataRetentionConsent', () => ({ ensureRetentionEnabled }));

const SID = 'idle-sess';

function emptySSEResponse(): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

describe('a send that claims only an idle session', () => {
  let settings: ReturnType<typeof useSettingsStore.getState>;
  let bodies: Array<Record<string, unknown>>;
  beforeEach(() => {
    settings = useSettingsStore.getState();
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    useSessionStore.setState({ currentSessionId: SID, liveSessions: loadedSessions(SID), sessions: [] });
    bodies = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
      if (String(url).includes('/api/chat')) bodies.push(JSON.parse(String(init?.body ?? '{}')));
      return emptySSEResponse();
    });
  });
  afterEach(() => {
    useSettingsStore.setState(settings);
    vi.restoreAllMocks();
  });

  it('sends nothing and stops nothing when a turn started during the consent prompt', async () => {
    useSettingsStore.setState({
      models: [{ key: 'needs-retention', requires_data_retention: true }],
      selectedModel: 'needs-retention',
      dataRetentionEnabled: false,
    } as unknown as Partial<typeof settings>);
    let consent: (ok: boolean) => void = () => {};
    ensureRetentionEnabled.mockReturnValueOnce(new Promise<boolean>((resolve) => { consent = resolve; }));
    const pending = sendChatTurn('init prompt', { sessionId: SID, onlyIfIdle: true, displayText: '/init' });

    // Another turn starts on the session while the prompt is open.
    const other = new AbortController();
    registerStreamController(SID, other, { startsTurn: true });
    const chat = getChatStore(SID);
    chat.getState().addMessage({ role: 'user', content: 'What does the exporter do?', timestamp: 't1' });
    const leg = chat.getState().startTurn('streaming');
    consent(true);

    expect(await pending).toBe(false);
    expect(bodies).toEqual([]);
    expect(other.signal.aborted).toBe(false);
    expect(chat.getState().turnPhase).toBe('streaming');
    expect(chat.getState().turnSeq).toBe(leg);
    expect(chat.getState().messages.map((m) => m.content)).toEqual(['What does the exporter do?']);
    releaseStreamController(SID, other);
    chat.getState().finishStream(undefined, leg);
  });

  it('leaves a waiting question card open and sends nothing', async () => {
    const chat = getChatStore(SID);
    chat.getState().setHistory([
      { role: 'user', content: 'set it up', timestamp: 't0' },
      { role: 'assistant', content: 'Which DB?', timestamp: 't1', userQuestion: { question: 'Which DB?', options: ['a'], toolUseId: 'tu_q' } },
    ], {}, 1);

    expect(await sendChatTurn('init prompt', { sessionId: SID, onlyIfIdle: true })).toBe(false);

    expect(bodies).toEqual([]);
    expect(chat.getState().messages[1].userQuestion?.skipped).toBeFalsy();
    expect(chat.getState().skippedCards).toEqual([]);
  });

  it('sends on an idle session', async () => {
    expect(await sendChatTurn('init prompt', { sessionId: SID, onlyIfIdle: true })).toBe(true);
    expect(bodies).toHaveLength(1);
  });
});
