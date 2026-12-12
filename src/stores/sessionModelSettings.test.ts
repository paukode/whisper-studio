/**
 * A session's own model settings: what it stores, what it shows, and what
 * never changes them (a model-list load, a change in another session).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({
  getSession: vi.fn(),
  createSession: vi.fn(async (): Promise<unknown> => ({ ok: true })),
  updateSession: vi.fn(async (): Promise<unknown> => ({ ok: true })),
  patchSessionSettings: vi.fn(async (): Promise<unknown> => ({ ok: true })),
}));
vi.mock('@/api/sessions', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/sessions')>()),
  ...api,
}));
const client = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(async () => ({})) }));
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  ...client,
}));

import { ApiError } from '@/types/api';
import type { ModelSettings, Session } from '@/types/session';
import type { ModelEntry } from '@/types/settings';
import { dropRuntime, useRuntimeIndex } from './sessionRuntimes';
import { useSessionStore } from './sessionStore';
import { useSettingsStore } from './settingsStore';
import {
  sessionModelView,
  setSessionEffortLevel,
  setSessionModel,
  setSessionUltracode,
} from './sessionModelSettings';

const OPUS: ModelEntry = { key: 'opus', name: 'Opus', effort_levels: ['low', 'high', 'extra', 'max'], supports_ultracode: true };
const SONNET: ModelEntry = { key: 'sonnet', name: 'Sonnet', effort_levels: ['low', 'high'], supports_ultracode: true };
const GEMMA: ModelEntry = { key: 'gemma', name: 'Gemma', is_local: true, effort_levels: ['none', 'low', 'max'] };

function session(id: string, modelSettings?: ModelSettings): Session {
  return {
    id, title: id, customTitle: false, generatedTitle: false, createdAt: '', updatedAt: 'then',
    segments: [], chatHistory: [], speakerNames: {}, ...(modelSettings ? { modelSettings } : {}),
  };
}

const stored = (id: string) => useSessionStore.getState().liveSessions[id]?.modelSettings;
const flush = () => new Promise((r) => setTimeout(r, 0));

beforeEach(() => {
  vi.clearAllMocks();
  for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
  localStorage.clear();
  useSettingsStore.setState({
    models: [OPUS, SONNET, GEMMA],
    needsLocalModel: false,
    selectedModel: 'opus',
    effortLevel: 'high',
    localThinkingLevel: 'medium',
    ultracode: false,
  });
  useSessionStore.setState({
    currentSessionId: 'A',
    sessions: [],
    liveSessions: {
      A: session('A', { model: 'sonnet', effortLevel: 'low', localThinkingLevel: 'max', ultracode: true }),
      B: session('B', { model: 'opus', effortLevel: 'max', localThinkingLevel: 'low', ultracode: false }),
    },
  });
});

afterEach(() => {
  useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
});

describe('a session owns its model settings', () => {
  it('a change in B leaves A as it was and becomes the latest pick', () => {
    const a = stored('A');
    setSessionModel('B', 'sonnet');
    setSessionUltracode('B', true);
    expect(stored('A')).toBe(a);
    // Max is not offered by Sonnet: the level is reconciled with the model.
    expect(stored('B')).toEqual({ model: 'sonnet', effortLevel: 'high', localThinkingLevel: 'low', ultracode: true });
    expect(useSettingsStore.getState()).toMatchObject({ selectedModel: 'sonnet', ultracode: true });
    expect(api.patchSessionSettings).toHaveBeenCalledWith('B', { model: 'sonnet', effortLevel: 'high' });
    expect(api.patchSessionSettings).toHaveBeenCalledWith('B', { ultracode: true });
  });

  it('a new session starts on the latest pick, as a full record', () => {
    setSessionEffortLevel('B', 'low');
    const id = useSessionStore.getState().createSession('');
    expect(stored(id)).toEqual({ model: 'opus', effortLevel: 'low', localThinkingLevel: 'medium', ultracode: false });
    expect(api.createSession).toHaveBeenCalledWith(expect.objectContaining({ modelSettings: stored(id) }));
  });

  it('a settings change does not move the session in the list', () => {
    useSessionStore.setState({ sessions: [{ id: 'A', title: 'A', date: 'then', segmentCount: 0, chatCount: 0, workspacePath: '', pinned: false, archived: false }] });
    setSessionEffortLevel('A', 'high');
    expect(useSessionStore.getState().liveSessions.A.updatedAt).toBe('then');
    expect(useSessionStore.getState().sessions[0].date).toBe('then');
  });

  it('a change the server stored needs no save of the session', async () => {
    const store = useSessionStore.getState();
    store.saveSession('A');
    await flush();
    expect(store.isSaved('A')).toBe(true);
    setSessionUltracode('A', false);
    expect(useSessionStore.getState().isSaved('A')).toBe(false);
    await flush();
    expect(useSessionStore.getState().isSaved('A')).toBe(true);
  });

  it('loadModels never rewrites a session\'s choice; the view falls back while the model is gone', async () => {
    const serve = (models: ModelEntry[]) => client.get.mockImplementation(async (url: string) =>
      (url === '/api/models' ? { models, default: 'opus', needs_local_model: false } : {}));
    const a = stored('A');
    serve([OPUS, GEMMA]);
    await useSettingsStore.getState().loadModels();
    expect(stored('A')).toBe(a);
    expect(sessionModelView('A').selectedModel).toBe('opus');
    serve([OPUS, SONNET, GEMMA]);
    await useSettingsStore.getState().loadModels();
    expect(stored('A')).toBe(a);
    expect(sessionModelView('A')).toMatchObject({ selectedModel: 'sonnet', effortLevel: 'low', ultracode: true });
  });

  it('a level is clamped to the session\'s model when read, and stored as chosen', () => {
    useSessionStore.setState((s) => ({ liveSessions: { ...s.liveSessions, C: session('C', { model: 'sonnet', effortLevel: 'max' }) } }));
    expect(sessionModelView('C').effortLevel).toBe('high');
    expect(stored('C')?.effortLevel).toBe('max');
  });
});

describe('loading and creating sessions', () => {
  it('reads the stored settings from the server and drops a bad value', async () => {
    api.getSession.mockResolvedValue({
      ...session('L'), date: 'then',
      modelSettings: { model: 'opus', effortLevel: 'turbo', localThinkingLevel: 'low', ultracode: 'yes' },
    });
    await useSessionStore.getState().switchSession('L');
    expect(stored('L')).toEqual({ model: 'opus', localThinkingLevel: 'low' });
  });

  it('keeps a picker change made while the session loads', async () => {
    let answer: (s: Session) => void = () => {};
    api.getSession.mockReturnValue(new Promise<Session>((resolve) => { answer = resolve; }));
    const switching = useSessionStore.getState().switchSession('H');
    setSessionModel('H', 'gemma');
    // Shown meanwhile: the latest pick, which the change moved.
    expect(sessionModelView('H').selectedModel).toBe('gemma');
    answer(session('H', { model: 'opus', effortLevel: 'max', localThinkingLevel: 'low', ultracode: true }));
    await switching;
    expect(stored('H')).toEqual({ model: 'gemma', effortLevel: 'max', localThinkingLevel: 'low', ultracode: true });
    expect(api.patchSessionSettings).toHaveBeenCalledWith('H', { model: 'gemma' });
  });

  it('a change before the session file exists is sent again once it is created', async () => {
    let created: (v: unknown) => void = () => {};
    api.createSession.mockReturnValueOnce(new Promise((resolve) => { created = resolve; }));
    api.patchSessionSettings.mockRejectedValueOnce(new ApiError(404, 'Session not found', '/x', 'PATCH'));
    const id = useSessionStore.getState().createSession('');
    setSessionUltracode(id, true);
    await flush();
    expect(api.patchSessionSettings).toHaveBeenCalledTimes(1);
    created({ ok: true });
    await vi.waitFor(() => expect(api.patchSessionSettings).toHaveBeenCalledTimes(2));
    expect(api.patchSessionSettings).toHaveBeenLastCalledWith(id, { ultracode: true });
  });
});
