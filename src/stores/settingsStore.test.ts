import { describe, it, expect, vi, beforeEach } from 'vitest';

// settingsStore.setMemoryOn persists via put() from the api client.
const { putMock, getMock } = vi.hoisted(() => ({ putMock: vi.fn(), getMock: vi.fn() }));
vi.mock('@/api/client', () => ({ get: getMock, put: putMock }));

import { activeEffortLevel, activeUltracode, chatModelBlockReason, modelCanOrchestrate, pickActiveModel, useSettingsStore } from './settingsStore';
import { turnModelSettings } from '@/hooks/chatStream/turnSettings';
import { clampEffort } from '@/utils/effort';
import { useUIStore } from './uiStore';
import type { ModelEntry } from './settingsStore';

const cloud = (key: string): ModelEntry => ({ key, name: key });
const local = (key: string): ModelEntry => ({ key, name: key, is_local: true });

const MODELS: ModelEntry[] = [cloud('opus4.8'), cloud('sonnet'), local('local_gemma')];

describe('pickActiveModel', () => {
  it('keeps the persisted choice when it is still a valid model (survives refresh)', () => {
    expect(pickActiveModel(MODELS, 'opus4.8', 'sonnet')).toBe('sonnet');
    expect(pickActiveModel(MODELS, 'opus4.8', 'local_gemma')).toBe('local_gemma');
  });

  it('defaults to the on-device model in the UI when nothing is persisted', () => {
    expect(pickActiveModel(MODELS, 'opus4.8', null)).toBe('local_gemma');
  });

  it('ignores a stale persisted model that no longer exists, preferring local', () => {
    expect(pickActiveModel(MODELS, 'opus4.8', 'removed-model')).toBe('local_gemma');
  });

  it('falls back to the backend default when there is no local model (cloud build)', () => {
    const cloudOnly = [cloud('opus4.8'), cloud('sonnet')];
    expect(pickActiveModel(cloudOnly, 'opus4.8', null)).toBe('opus4.8');
    expect(pickActiveModel(cloudOnly, 'opus4.8', 'removed')).toBe('opus4.8');
  });
});

describe('loadModels catalog refresh (live picker updates)', () => {
  const respond = (models: ModelEntry[], def = 'opus4.8') =>
    getMock.mockResolvedValue({ models, default: def });

  beforeEach(() => {
    getMock.mockReset();
    localStorage.clear();
    useSettingsStore.setState({ models: [], selectedModel: 'opus4.8' });
  });

  it('keeps a still-valid selection when the catalog is re-fetched', async () => {
    respond(MODELS);
    await useSettingsStore.getState().loadModels();
    useSettingsStore.getState().setSelectedModel('sonnet'); // persists the choice

    // Config change adds a model; the selection must not move.
    respond([...MODELS, local('local_llama')]);
    await useSettingsStore.getState().loadModels();

    const s = useSettingsStore.getState();
    expect(s.selectedModel).toBe('sonnet');
    expect(s.models.map((m) => m.key)).toContain('local_llama');
  });

  it('falls back like initial selection when the selected model disappears', async () => {
    respond(MODELS);
    await useSettingsStore.getState().loadModels();
    useSettingsStore.getState().setSelectedModel('sonnet');

    // sonnet was disabled/removed from the catalog: fall back local-first.
    respond([cloud('opus4.8'), local('local_gemma')]);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');
  });

  it('falls back to the backend default on a cloud-only catalog', async () => {
    respond(MODELS);
    await useSettingsStore.getState().loadModels();
    useSettingsStore.getState().setSelectedModel('local_gemma');

    respond([cloud('opus4.8'), cloud('haiku')]);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('opus4.8');
  });

  it('keeps an unpersisted default selection stable across a refresh', async () => {
    // The user never clicked a model: nothing in localStorage, selection is
    // whatever the initial load picked. A catalog refresh (config save adding
    // a local model) must NOT yank the selection to the local-first default.
    respond([cloud('opus4.8'), cloud('sonnet')]);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('opus4.8');

    respond([cloud('opus4.8'), cloud('sonnet'), local('local_gemma')]);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('opus4.8');
  });

  it('after a fallback, a refresh keeps the fallback; a fresh initial load restores the persisted choice', async () => {
    respond(MODELS);
    await useSettingsStore.getState().loadModels();
    useSettingsStore.getState().setSelectedModel('sonnet');

    // Disabled: selection falls back …
    respond([cloud('opus4.8'), local('local_gemma')]);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');

    // … re-enabled: the LIVE selection stays stable (no surprise jump) …
    respond(MODELS);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('local_gemma');

    // … while a page reload (initial load: empty list) restores the user's
    // persisted choice, which the fallback never overwrote.
    useSettingsStore.setState({ models: [], selectedModel: 'opus4.8' });
    respond(MODELS);
    await useSettingsStore.getState().loadModels();
    expect(useSettingsStore.getState().selectedModel).toBe('sonnet');
  });
});

describe('setMemoryOn persistence', () => {
  beforeEach(() => {
    putMock.mockReset();
    useSettingsStore.setState({ memoryOn: true });
  });

  it('optimistically flips the switch and saves the memory setting', () => {
    putMock.mockResolvedValue({});
    useSettingsStore.getState().setMemoryOn(false);
    expect(useSettingsStore.getState().memoryOn).toBe(false);
    expect(putMock).toHaveBeenCalledWith('/api/config', { memory: false });
  });

  it('rolls the toggle back when the write fails', async () => {
    putMock.mockRejectedValue(new Error('network'));
    useSettingsStore.getState().setMemoryOn(false);
    expect(useSettingsStore.getState().memoryOn).toBe(false); // optimistic
    await new Promise((r) => setTimeout(r, 0)); // let the rejection's catch run
    expect(useSettingsStore.getState().memoryOn).toBe(true);  // rolled back
  });
});

// The effort the user picks is the config's effort_level, which every launch
// loads, so a restart or an update keeps it instead of the install default.
describe('effort level persistence', () => {
  it('saves the pick as effort_level', () => {
    putMock.mockReset().mockResolvedValue({});
    useSettingsStore.getState().setEffortLevel('low');
    expect(useSettingsStore.getState().effortLevel).toBe('low');
    expect(putMock).toHaveBeenCalledWith('/api/config', { effort_level: 'low' });
  });

  it('starts a fresh install at medium', async () => {
    const { DEFAULT_EFFORT } = await import('@/utils/effort');
    expect(DEFAULT_EFFORT).toBe('medium');
  });
});

// Local mode with no on-device model: /api/models offers nothing, and the store
// must never put a cloud key back into the selection (no hardcoded stand-in, no
// stale persisted key).
describe('an empty Local-mode model list', () => {
  beforeEach(() => {
    getMock.mockReset();
    localStorage.clear();
    useSettingsStore.setState({ models: [], selectedModel: '', needsLocalModel: false });
  });

  it('selects nothing, even with a cloud key persisted from an earlier session', async () => {
    localStorage.setItem('whisper.selectedModel', 'opus5.0');
    getMock.mockResolvedValue({ models: [], default: '', needs_local_model: true });
    await useSettingsStore.getState().loadModels();
    const s = useSettingsStore.getState();
    expect(s.selectedModel).toBe('');
    expect(s.needsLocalModel).toBe(true);
  });

  it('picks the on-device model once one is installed', async () => {
    getMock.mockResolvedValue({ models: [], default: '', needs_local_model: true });
    await useSettingsStore.getState().loadModels();
    getMock.mockResolvedValue({ models: [local('local_gemma')], default: 'local_gemma', needs_local_model: false });
    await useSettingsStore.getState().loadModels();
    const s = useSettingsStore.getState();
    expect(s.selectedModel).toBe('local_gemma');
    expect(s.needsLocalModel).toBe(false);
  });
});

describe('chatModelBlockReason', () => {
  it('lets a selection the list offers through', () => {
    expect(chatModelBlockReason({ models: MODELS, selectedModel: 'sonnet', needsLocalModel: false })).toBeNull();
  });

  it('refuses in Local mode with no on-device model and says where to get one', () => {
    const reason = chatModelBlockReason({ models: [], selectedModel: '', needsLocalModel: true });
    expect(reason).toMatch(/Discover/);
  });

  it('refuses a selection the loaded list does not offer', () => {
    expect(chatModelBlockReason({ models: MODELS, selectedModel: 'gone', needsLocalModel: false })).toBeTruthy();
  });

  it('leaves an unexplained empty list (not loaded yet) to the server', () => {
    expect(chatModelBlockReason({ models: [], selectedModel: '', needsLocalModel: false })).toBeNull();
  });
});

describe('the picker follows the model mode and the workspace', () => {
  beforeEach(() => {
    getMock.mockReset();
    putMock.mockReset();
    useSettingsStore.setState({ models: [], selectedModel: '' });
  });

  it('re-reads the model list and retention only after the mode change is saved', async () => {
    let savePut: (v: unknown) => void = () => {};
    putMock.mockReturnValue(new Promise((r) => { savePut = r; }));
    getMock.mockResolvedValue({ models: [], default: '', needs_local_model: true, mode: '', enabled: false });

    useSettingsStore.getState().setModelMode('local');
    // The backend filters on the PERSISTED mode, so nothing is fetched early.
    expect(getMock).not.toHaveBeenCalled();

    savePut({});
    await new Promise((r) => setTimeout(r, 0));
    const urls = getMock.mock.calls.map((c) => c[0]);
    expect(urls).toContain('/api/models');
    expect(urls).toContain('/api/data-retention');
  });

  it('re-reads the model list when the connected workspace changes', async () => {
    getMock.mockResolvedValue({ models: [cloud('opus5.0')], default: 'opus5.0', needs_local_model: false });
    useUIStore.getState().setWsConnected(true, '/tmp/project-with-its-own-models');
    await new Promise((r) => setTimeout(r, 0));
    expect(getMock.mock.calls.map((c) => c[0])).toContain('/api/models');
  });
});

describe('setModelMode', () => {
  const flush = () => new Promise((r) => setTimeout(r, 0));

  beforeEach(() => {
    putMock.mockReset();
    useSettingsStore.setState((s) => ({ config: { ...s.config, modelMode: 'cloud' } }));
  });

  it('keeps the new mode once the server holds it', async () => {
    putMock.mockResolvedValue({});
    useSettingsStore.getState().setModelMode('local');
    await flush();
    await flush();
    expect(useSettingsStore.getState().config.modelMode).toBe('local');
  });

  it('rolls the mode back when it was not saved', async () => {
    putMock.mockRejectedValue(new Error('offline'));
    useSettingsStore.getState().setModelMode('local');
    await flush();
    await flush();
    expect(useSettingsStore.getState().config.modelMode).toBe('cloud');
  });
});

describe('thinking level of on-device models', () => {
  const opus = { key: 'opus', name: 'Opus', effort_levels: ['low', 'medium', 'high', 'extra', 'max'] };
  const gemma = { key: 'local_gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'low', 'medium', 'high', 'max'] };
  const mlx = { key: 'local_mlx', name: 'Qwen MLX', is_local: true, effort_levels: ['none', 'max'] };

  beforeEach(() => {
    useSettingsStore.setState({
      models: [opus, gemma, mlx] as never,
      selectedModel: 'opus',
      effortLevel: 'extra',
      localThinkingLevel: 'max',
    });
  });

  it('keeps the cloud effort and the local thinking level apart across switches', () => {
    const store = useSettingsStore.getState();
    store.setSelectedModel('local_gemma');
    store.setLocalThinkingLevel('low');
    store.setSelectedModel('opus');
    const s = useSettingsStore.getState();
    expect(s.effortLevel).toBe('extra'); // not clamped against the local ladder
    expect(s.localThinkingLevel).toBe('low');
  });

  it('keeps thinking on when a local model offers only Off and Max', () => {
    const store = useSettingsStore.getState();
    store.setSelectedModel('local_gemma');
    store.setLocalThinkingLevel('high');
    store.setSelectedModel('local_mlx');
    expect(useSettingsStore.getState().localThinkingLevel).toBe('max');
    expect(clampEffort('none', ['none', 'max'])).toBe('none');
    expect(clampEffort('none', ['low', 'medium', 'high', 'max'])).toBe('low'); // cloud rule kept
  });

  it('sends the level of the model the turn runs on', () => {
    useSettingsStore.getState().setSelectedModel('local_gemma');
    expect(turnModelSettings(null).effort_level).toBe('max');
    expect(activeEffortLevel(useSettingsStore.getState())).toBe('max');
    useSettingsStore.getState().setSelectedModel('opus');
    expect(turnModelSettings(null).effort_level).toBe('extra');
  });

  it('remembers the local level across reloads', () => {
    useSettingsStore.getState().setLocalThinkingLevel('medium');
    expect(localStorage.getItem('whisper.localThinkingLevel')).toBe('medium');
  });
});

// Ultracode is a switch of its own, not a thinking level. The store keeps the
// user's choice; what a turn sends is that choice gated on the selected model.
describe('the Ultracode switch', () => {
  const capable: ModelEntry = { key: 'opus', name: 'Opus', effort_levels: ['low', 'medium', 'high', 'extra', 'max'], supports_ultracode: true };
  const incapable: ModelEntry = { key: 'haiku', name: 'Haiku', effort_levels: [], supports_ultracode: false };
  const onDevice: ModelEntry = { key: 'local_gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'low', 'max'], supports_ultracode: true };
  const flush = () => new Promise((r) => setTimeout(r, 0));
  const serveConfig = (config: Record<string, unknown>) => {
    getMock.mockImplementation((url: string) => Promise.resolve(
      url === '/api/config' ? config
        : url === '/api/models' ? { models: [capable, incapable, onDevice], default: capable.key, needs_local_model: false }
          : {},
    ));
  };

  beforeEach(() => {
    getMock.mockReset();
    putMock.mockReset().mockResolvedValue({});
    localStorage.clear();
    useUIStore.setState({ toasts: [], toastQueue: [] });
    useSettingsStore.setState({
      models: [capable, incapable, onDevice],
      selectedModel: capable.key,
      effortLevel: 'medium',
      localThinkingLevel: 'max',
      ultracode: false,
    });
  });

  it('saves the switch as the config key ultracode, on and off', () => {
    for (const on of [true, false]) {
      useSettingsStore.getState().setUltracode(on);
      expect(useSettingsStore.getState().ultracode).toBe(on);
      expect(putMock).toHaveBeenLastCalledWith('/api/config', { ultracode: on });
    }
  });

  it('rolls the switch back and says so when the write fails', async () => {
    putMock.mockRejectedValue(new Error('network'));
    useSettingsStore.getState().setUltracode(true);
    expect(useSettingsStore.getState().ultracode).toBe(true); // optimistic
    await flush();
    expect(useSettingsStore.getState().ultracode).toBe(false);
    expect(useUIStore.getState().toasts.some((t) => t.type === 'error' && /Ultracode/.test(t.message))).toBe(true);
  });

  it.each([
    [{ effort_level: 'high', ultracode: true }, true],
    [{ effort_level: 'high', ultracode: false }, false],
    [{ effort_level: 'high' }, false],
  ])('loadConfig restores the saved switch: %j', async (config, expected) => {
    useSettingsStore.setState({ ultracode: !expected });
    serveConfig(config);
    await useSettingsStore.getState().loadConfig();
    expect(useSettingsStore.getState().ultracode).toBe(expected);
    // The level is loaded beside it and is never the switch.
    expect(useSettingsStore.getState().effortLevel).toBe(config.effort_level);
  });

  it('carries the gated switch in the turn settings at every thinking level', () => {
    for (const ultracode of [true, false]) {
      useSettingsStore.setState({ ultracode });
      for (const level of capable.effort_levels ?? []) {
        useSettingsStore.setState({ effortLevel: level });
        expect(turnModelSettings(null), `${level} ${ultracode}`).toEqual({
          model: capable.key,
          effort_level: level,
          ultracode,
        });
      }
    }
  });

  it('always sends a boolean, so an explicit false reaches the server', () => {
    for (const key of [capable.key, incapable.key, onDevice.key, 'not-in-the-list']) {
      useSettingsStore.setState({ selectedModel: key, ultracode: false });
      expect(turnModelSettings(null), key).toHaveProperty('ultracode', false);
    }
  });

  it('sends false on a model that cannot orchestrate and keeps the stored choice for the next capable model', () => {
    const store = useSettingsStore.getState();
    store.setUltracode(true);
    putMock.mockClear();
    for (const model of [incapable, onDevice]) {
      store.setSelectedModel(model.key);
      expect(turnModelSettings(null).ultracode, model.key).toBe(false);
      expect(activeUltracode(useSettingsStore.getState()), model.key).toBe(false);
      expect(useSettingsStore.getState().ultracode, model.key).toBe(true);
      store.setSelectedModel(capable.key);
      expect(turnModelSettings(null).ultracode, model.key).toBe(true);
    }
    // A model switch saves nothing: the config keeps the user's choice.
    expect(putMock).not.toHaveBeenCalled();
  });

  it('an on-device model never orchestrates, whatever its row claims', () => {
    // The row says supports_ultracode true; is_local wins.
    expect(modelCanOrchestrate(onDevice)).toBe(false);
    expect(modelCanOrchestrate(capable)).toBe(true);
    expect(modelCanOrchestrate(incapable)).toBe(false);
    expect(modelCanOrchestrate(undefined)).toBe(false);
  });

  it('gives the same answer whichever of loadConfig and loadModels finishes first', async () => {
    // AppShell starts both at once. A value clamped in the store by the first
    // would be written over by the second; the gate is at read time instead.
    const run = async (order: Array<'loadConfig' | 'loadModels'>, selected: string) => {
      localStorage.setItem('whisper.selectedModel', selected);
      useSettingsStore.setState({ models: [], selectedModel: selected, ultracode: false });
      serveConfig({ effort_level: 'high', ultracode: true });
      for (const step of order) await useSettingsStore.getState()[step]();
      return turnModelSettings(null).ultracode;
    };
    for (const [selected, expected] of [[capable.key, true], [incapable.key, false], [onDevice.key, false]] as const) {
      expect(await run(['loadConfig', 'loadModels'], selected), selected).toBe(expected);
      expect(await run(['loadModels', 'loadConfig'], selected), selected).toBe(expected);
    }
  });

  it('sends false before the model list has loaded', () => {
    useSettingsStore.setState({ models: [], ultracode: true });
    expect(turnModelSettings(null).ultracode).toBe(false);
  });
});
