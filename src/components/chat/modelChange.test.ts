import { describe, it, expect, vi, beforeEach } from 'vitest';

// requestModelChange dynamically imports these; assert the load/unload calls.
const { loadLocalModelMock, unloadLocalModelMock } = vi.hoisted(() => ({
  loadLocalModelMock: vi.fn(async () => true),
  unloadLocalModelMock: vi.fn(async () => {}),
}));
vi.mock('@/api/localModel', () => ({
  loadLocalModel: loadLocalModelMock,
  unloadLocalModel: unloadLocalModelMock,
}));
// The data-retention PUT (cloud Mythos paths): enables retention by default.
const { putMock } = vi.hoisted(() => ({
  putMock: vi.fn(async (): Promise<unknown> => ({ mode: 'provider_data_share', enabled: true })),
}));
const { patchMock } = vi.hoisted(() => ({ patchMock: vi.fn(async (): Promise<unknown> => ({ ok: true })) }));
vi.mock('@/api/client', () => ({ put: putMock, get: vi.fn(), patch: patchMock }));

import { requestModelChange } from './dataRetentionConsent';
import { useSettingsStore, type ModelEntry } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { useSessionStore } from '@/stores/sessionStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import type { Session } from '@/types/session';

const cloud = (key: string): ModelEntry => ({ key, name: key });
const local = (key: string): ModelEntry => ({ key, name: key, is_local: true });

const gated = (key: string): ModelEntry => ({ key, name: key, requires_data_retention: true });

const MODELS: ModelEntry[] = [
  cloud('opus4.8'),
  gated('fable5.2'),
  local('local_gemma'),
  local('local_coder'),
];

beforeEach(() => {
  putMock.mockClear();
  useUIStore.setState({ dialogStack: [], toasts: [] });
  loadLocalModelMock.mockClear();
  loadLocalModelMock.mockResolvedValue(true);
  unloadLocalModelMock.mockClear();
  useSettingsStore.setState({
    models: MODELS,
    selectedModel: 'local_gemma',
    loadedLocalModel: null,
    dataRetentionEnabled: false,
    localContextWindow: 16384,
  });
});

describe('requestModelChange — lazy on-device load', () => {
  it('loads an unloaded local model even when re-selecting the current selection', async () => {
    // The default selection is no longer eager-loaded at startup, so picking it
    // again is exactly how the user starts a session — it must load.
    const ok = await requestModelChange(null, 'local_gemma');
    expect(loadLocalModelMock).toHaveBeenCalledWith('local_gemma', 'local_gemma', 16384);
    expect(ok).toBe(true);
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');
  });

  it('is a no-op when re-selecting a local model that is already resident', async () => {
    useSettingsStore.setState({ loadedLocalModel: 'local_gemma' });
    const ok = await requestModelChange(null, 'local_gemma');
    expect(loadLocalModelMock).not.toHaveBeenCalled();
    expect(ok).toBe(false);
  });

  it('loads a different on-device model when switching local -> local', async () => {
    useSettingsStore.setState({ loadedLocalModel: 'local_gemma' });
    const ok = await requestModelChange(null, 'local_coder');
    expect(loadLocalModelMock).toHaveBeenCalledWith('local_coder', 'local_coder', 16384);
    expect(ok).toBe(true);
  });

  it('aborts (selection unchanged) when the load fails', async () => {
    loadLocalModelMock.mockResolvedValueOnce(false);
    useSettingsStore.setState({ selectedModel: 'opus4.8', loadedLocalModel: null });
    const ok = await requestModelChange(null, 'local_gemma');
    expect(ok).toBe(false);
    expect(useSettingsStore.getState().selectedModel).toBe('opus4.8');
  });

  it('frees the resident local model when switching to a cloud model', async () => {
    useSettingsStore.setState({ selectedModel: 'local_gemma', loadedLocalModel: 'local_gemma' });
    const ok = await requestModelChange(null, 'opus4.8');
    expect(unloadLocalModelMock).toHaveBeenCalled();
    expect(ok).toBe(true);
    expect(useSettingsStore.getState().selectedModel).toBe('opus4.8');
  });

  it('does nothing when re-selecting the same cloud model', async () => {
    useSettingsStore.setState({ selectedModel: 'opus4.8', loadedLocalModel: null });
    const ok = await requestModelChange(null, 'opus4.8');
    expect(ok).toBe(false);
    expect(loadLocalModelMock).not.toHaveBeenCalled();
  });
});

/** Answer the consent screen the switch opens (true = confirm, false = decline). */
async function answerConsent(value: boolean): Promise<void> {
  await vi.waitFor(() => expect(useUIStore.getState().dialogStack.length).toBe(1));
  const { id } = useUIStore.getState().dialogStack[0];
  useUIStore.getState().resolveDialog(id, value);
}

describe('requestModelChange: leaving a local model for a retention-gated one', () => {
  beforeEach(() => {
    useSettingsStore.setState({ selectedModel: 'local_gemma', loadedLocalModel: 'local_gemma' });
  });

  it('keeps the local model loaded when the consent screen is declined', async () => {
    const pending = requestModelChange(null, 'fable5.2');
    await answerConsent(false);
    expect(await pending).toBe(false);
    expect(unloadLocalModelMock).not.toHaveBeenCalled();
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');
  });

  it('keeps the local model loaded when enabling retention fails', async () => {
    putMock.mockRejectedValueOnce(new Error('No AWS credentials'));
    const pending = requestModelChange(null, 'fable5.2');
    await answerConsent(true);
    expect(await pending).toBe(false);
    expect(unloadLocalModelMock).not.toHaveBeenCalled();
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');
  });

  it('frees the local model once the switch commits', async () => {
    const pending = requestModelChange(null, 'fable5.2');
    await answerConsent(true);
    expect(await pending).toBe(true);
    expect(useSettingsStore.getState().selectedModel).toBe('fable5.2');
    expect(unloadLocalModelMock).toHaveBeenCalledTimes(1);
  });
});

/** A live session holding its own model settings. */
function liveSession(id: string, model: string): Session {
  return {
    id, title: id, customTitle: false, generatedTitle: false, createdAt: '', updatedAt: 'then',
    segments: [], chatHistory: [], speakerNames: {},
    modelSettings: { model, effortLevel: 'medium', localThinkingLevel: 'medium', ultracode: false },
  };
}

describe('requestModelChange: one session', () => {
  beforeEach(() => {
    patchMock.mockClear();
    useSessionStore.setState({
      currentSessionId: 'A',
      liveSessions: { A: liveSession('A', 'local_gemma'), B: liveSession('B', 'local_gemma') },
    });
    useSettingsStore.setState({ selectedModel: 'local_gemma', loadedLocalModel: 'local_gemma' });
    getChatStore('A').setState({ isStreaming: false });
    getChatStore('B').setState({ isStreaming: false });
  });

  it('commits to the session it was asked for, even after a switch while the consent screen waits', async () => {
    const pending = requestModelChange('A', 'fable5.2');
    useSessionStore.setState({ currentSessionId: 'B' });
    await answerConsent(true);
    expect(await pending).toBe(true);
    const { liveSessions } = useSessionStore.getState();
    expect(liveSessions.A.modelSettings?.model).toBe('fable5.2');
    expect(liveSessions.B.modelSettings?.model).toBe('local_gemma');
    expect(patchMock).toHaveBeenCalledWith('/api/sessions/A/settings', expect.objectContaining({ model: 'fable5.2' }));
  });

  it('keeps the resident on-device model while another session has a turn running on it', async () => {
    getChatStore('B').setState({ isStreaming: true });
    expect(await requestModelChange('A', 'opus4.8')).toBe(true);
    expect(useSessionStore.getState().liveSessions.A.modelSettings?.model).toBe('opus4.8');
    expect(unloadLocalModelMock).not.toHaveBeenCalled();
  });

  it('frees the resident on-device model when no turn runs on it', async () => {
    expect(await requestModelChange('A', 'opus4.8')).toBe(true);
    expect(unloadLocalModelMock).toHaveBeenCalledTimes(1);
  });

  it('keeps another idle session\'s resident on-device model when leaving a local model that is not resident', async () => {
    // A stores local_coder (not loaded); B runs on local_gemma, resident and idle.
    useSessionStore.setState({
      liveSessions: { A: liveSession('A', 'local_coder'), B: liveSession('B', 'local_gemma') },
    });
    expect(await requestModelChange('A', 'opus4.8')).toBe(true);
    expect(useSessionStore.getState().liveSessions.A.modelSettings?.model).toBe('opus4.8');
    expect(unloadLocalModelMock).not.toHaveBeenCalled();
  });
});

describe('requestModelChange: the welcome composer', () => {
  beforeEach(() => {
    patchMock.mockClear();
    useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
    useSettingsStore.setState({ selectedModel: 'opus4.8', loadedLocalModel: null });
  });

  it('gives an on-device model that loads to the session the welcome composer became meanwhile', async () => {
    let loaded: (ok: boolean) => void = () => {};
    loadLocalModelMock.mockImplementationOnce(() => new Promise<boolean>((resolve) => { loaded = resolve; }));
    const pending = requestModelChange(null, 'local_gemma');
    await vi.waitFor(() => expect(loadLocalModelMock).toHaveBeenCalled());
    // A send during the load starts the chat on the latest pick.
    const id = useSessionStore.getState().createSession('');
    expect(useSessionStore.getState().liveSessions[id].modelSettings?.model).toBe('opus4.8');
    loaded(true);
    expect(await pending).toBe(true);
    expect(useSessionStore.getState().liveSessions[id].modelSettings?.model).toBe('local_gemma');
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');
    // A later new chat is not the welcome composer that asked.
    const next = useSessionStore.getState().createSession('');
    expect(useSessionStore.getState().liveSessions[next].modelSettings?.model).toBe('local_gemma');
  });

  it('changes only the latest pick when the welcome composer stays a draft', async () => {
    expect(await requestModelChange(null, 'local_gemma')).toBe(true);
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');
    expect(patchMock).not.toHaveBeenCalled();
  });
});
