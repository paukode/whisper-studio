/**
 * An answered question card resumes its turn on the settings saved with the
 * card (./chatStream/turnSettings), not on the picker. The data-retention
 * consent gate tests that same model: the model the turn runs on, in both
 * card shapes (the `userQuestions` list and the singular `userQuestion` of
 * an imported row).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { sendChatTurn } from './useChatStream';
import { dropRuntime, getChatStore, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import type { ChatMessage, TurnModelSettings } from '@/types/chat';
import { loadedSessions } from '@/test/loadedSessions';

const ensureRetentionEnabled = vi.hoisted(() => vi.fn(async () => true));
vi.mock('@/components/chat/dataRetentionConsent', () => ({ ensureRetentionEnabled }));

function emptySSEResponse(): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

const SAVED: TurnModelSettings = { model: 'card-model', effort_level: 'max', ultracode: false };
const CARD = { question: 'Which DB?', options: ['sqlite', 'pg'], toolUseId: 'tu_card' };

/** A chat paused on a question card that carries the settings of its turn. */
function pausedOn(shape: 'list' | 'singular'): void {
  const row: ChatMessage = {
    role: 'assistant', content: 'Which DB?', timestamp: 't1', turnSettings: SAVED,
    ...(shape === 'list' ? { userQuestions: [CARD] } : { userQuestion: CARD }),
  };
  getChatStore('card-sess').getState().setHistory(
    [{ role: 'user', content: 'set it up', timestamp: 't0' }, row], {}, 1,
  );
}

type FetchSpy = { mock: { calls: unknown[][] } };

function chatBodies(spy: FetchSpy): Array<Record<string, unknown>> {
  return spy.mock.calls
    .filter((c) => String(c[0]).includes('/api/chat'))
    .map((c) => JSON.parse(String((c[1] as RequestInit | undefined)?.body ?? '{}')) as Record<string, unknown>);
}

const answer = () => sendChatTurn('', {
  sessionId: 'card-sess',
  approvedToolResult: [{ tool_use_id: 'tu_card', content: 'sqlite' }],
});

describe('an answered card and the data-retention consent', () => {
  let settings: ReturnType<typeof useSettingsStore.getState>;
  beforeEach(() => {
    settings = useSettingsStore.getState();
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    useSessionStore.setState({ currentSessionId: 'card-sess', liveSessions: loadedSessions('card-sess'), sessions: [] });
    ensureRetentionEnabled.mockClear();
  });
  afterEach(() => {
    useSettingsStore.setState(settings);
    vi.restoreAllMocks();
  });

  it.each(['list', 'singular'] as const)('%s card: resumes on its saved model, effort and switch', async (shape) => {
    useSettingsStore.setState({
      models: [{ key: 'card-model', name: 'A' }, { key: 'picker-model', name: 'B' }],
      selectedModel: 'picker-model',
      effortLevel: 'low',
    } as unknown as Partial<typeof settings>);
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => emptySSEResponse());
    pausedOn(shape);

    await answer();

    const [body] = chatBodies(spy);
    expect(body).toMatchObject({ model: 'card-model', effort_level: 'max', ultracode: false });
  });

  it.each(['list', 'singular'] as const)('%s card: asks for consent when the saved model needs it', async (shape) => {
    useSettingsStore.setState({
      models: [{ key: 'card-model', requires_data_retention: true }, { key: 'picker-model' }],
      selectedModel: 'picker-model',
      dataRetentionEnabled: false,
    } as unknown as Partial<typeof settings>);
    ensureRetentionEnabled.mockResolvedValueOnce(false);
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => emptySSEResponse());
    pausedOn(shape);

    const ran = await answer();

    expect(ensureRetentionEnabled).toHaveBeenCalledTimes(1);
    expect(ran).toBe(false);
    expect(chatBodies(spy)).toEqual([]);
  });

  it.each(['list', 'singular'] as const)('%s card: asks nothing when only the picker model needs consent', async (shape) => {
    useSettingsStore.setState({
      models: [{ key: 'card-model' }, { key: 'picker-model', requires_data_retention: true }],
      selectedModel: 'picker-model',
      dataRetentionEnabled: false,
    } as unknown as Partial<typeof settings>);
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => emptySSEResponse());
    pausedOn(shape);

    const ran = await answer();

    expect(ensureRetentionEnabled).not.toHaveBeenCalled();
    expect(ran).toBe(true);
    expect(chatBodies(spy)[0]).toMatchObject({ model: 'card-model' });
  });
});
