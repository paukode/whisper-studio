import { beforeEach, describe, it, expect, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

vi.mock('@/api/client', () => ({ get: vi.fn(), put: vi.fn(() => Promise.resolve({})) }));
vi.mock('@/providers/ThemeProvider', () => ({
  useTheme: () => ({ setTheme: vi.fn(), themeKey: 'light', resolvedTheme: 'light', themes: [] }),
}));

import { useSlashCommands, type UseSlashCommandsOptions } from './useSlashCommands';
import { useSettingsStore, type ModelEntry } from '@/stores/settingsStore';
import { turnModelSettings } from '@/hooks/chatStream/turnSettings';
import { ULTRACODE_UNAVAILABLE_NOTE } from '@/utils/effortNotes';
import { put } from '@/api/client';

const CAPABLE: ModelEntry = { key: 'opus', name: 'Opus', effort_levels: ['low', 'medium', 'high', 'extra', 'max'], supports_ultracode: true };
const INCAPABLE: ModelEntry = { key: 'haiku', name: 'Haiku', effort_levels: ['low', 'high'], supports_ultracode: false };
const ON_DEVICE: ModelEntry = { key: 'gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'max'] };
const MODELS = [CAPABLE, INCAPABLE, ON_DEVICE];

/** The hook as ChatInput mounts it: the store's model list and selection. */
function mount(selected: ModelEntry, addToast = vi.fn()) {
  useSettingsStore.setState({ selectedModel: selected.key });
  const setEffortLevel = vi.fn();
  const opts = {
    models: MODELS,
    setEffortLevel,
    selectedModel: selected.key,
    memoryOn: false,
    setMemoryOn: vi.fn(),
    openSettings: vi.fn(),
    addToast,
    sessionId: null,
    handleNativeBrowse: vi.fn(),
    handlePlanToggle: vi.fn(),
    chatStream: {} as UseSlashCommandsOptions['chatStream'],
    slashCommands: [],
  } as unknown as UseSlashCommandsOptions;
  const { result } = renderHook(() => useSlashCommands(opts));
  return { run: (text: string) => result.current.handleSlashCommand(text), addToast, setEffortLevel };
}

const messages = (addToast: ReturnType<typeof vi.fn>) =>
  addToast.mock.calls.map((c) => (c[0] as { message: string }).message);

describe('useSlashCommands: /ultracode', () => {
  beforeEach(() => {
    vi.mocked(put).mockClear();
    useSettingsStore.setState({ models: MODELS, effortLevel: 'medium', ultracode: false });
  });

  it('on and off set the same switch the composer shows, and save it', () => {
    const { run } = mount(CAPABLE);
    for (const [arg, on] of [['on', true], ['off', false]] as const) {
      expect(run(`/ultracode ${arg}`)).toBe(true);
      expect(useSettingsStore.getState().ultracode).toBe(on);
      expect(turnModelSettings().ultracode).toBe(on);
      expect(put).toHaveBeenLastCalledWith('/api/config', { ultracode: on });
    }
    // The thinking level is another setting.
    expect(useSettingsStore.getState().effortLevel).toBe('medium');
  });

  it('status reports what a turn would send', () => {
    const { run, addToast } = mount(CAPABLE);
    run('/ultracode status');
    run('/ultracode on');
    run('/ultracode status');
    const said = messages(addToast);
    expect(said[0]).toBe('Ultracode is off');
    expect(said[said.length - 1]).toBe('Ultracode is on');
    expect(vi.mocked(put)).toHaveBeenCalledTimes(1); // status writes nothing
  });

  it.each([
    ['a model that cannot run workflows', INCAPABLE],
    ['an on-device model', ON_DEVICE],
  ])('on is refused with the reason for %s', (_name, model) => {
    const { run, addToast } = mount(model);
    expect(run('/ultracode on')).toBe(true);
    expect(useSettingsStore.getState().ultracode).toBe(false);
    expect(put).not.toHaveBeenCalled();
    expect(messages(addToast)).toEqual([ULTRACODE_UNAVAILABLE_NOTE]);
  });

  it('status on a model that cannot orchestrate says off and why, while the stored choice is kept', () => {
    useSettingsStore.setState({ ultracode: true });
    const { run, addToast } = mount(INCAPABLE);
    run('/ultracode status');
    const [message] = messages(addToast);
    expect(message).toMatch(/^Ultracode is off/);
    expect(message).toContain(ULTRACODE_UNAVAILABLE_NOTE);
    expect(useSettingsStore.getState().ultracode).toBe(true);
  });

  it('off works on any model', () => {
    useSettingsStore.setState({ ultracode: true });
    const { run } = mount(INCAPABLE);
    run('/ultracode off');
    expect(useSettingsStore.getState().ultracode).toBe(false);
  });

  it('anything else prints the usage and changes nothing', () => {
    const { run, addToast } = mount(CAPABLE);
    for (const text of ['/ultracode', '/ultracode max', '/ultracode yes']) run(text);
    expect(new Set(messages(addToast))).toEqual(new Set(['Usage: /ultracode on|off|status']));
    expect(useSettingsStore.getState().ultracode).toBe(false);
    expect(put).not.toHaveBeenCalled();
  });
});

describe('useSlashCommands: /effort ultracode', () => {
  beforeEach(() => {
    vi.mocked(put).mockClear();
    useSettingsStore.setState({ models: MODELS, effortLevel: 'medium', ultracode: false });
  });

  it('is refused as an unknown level: no level change, no clamp, no switch', () => {
    const { run, addToast, setEffortLevel } = mount(CAPABLE);
    expect(run('/effort ultracode')).toBe(true);
    // The usage line lists the model's own levels, the same answer as for a typo.
    const [message] = messages(addToast);
    const typo = mount(CAPABLE);
    typo.run('/effort nonsense');
    expect(message).toBe(messages(typo.addToast)[0]);
    expect(message).toMatch(/^Usage: \/effort /);
    expect(message).not.toMatch(/ultracode/i);
    expect(setEffortLevel).not.toHaveBeenCalled();
    expect(useSettingsStore.getState().ultracode).toBe(false);
    expect(put).not.toHaveBeenCalled();
  });

  it('a real level still works with the switch on, and does not move it', () => {
    useSettingsStore.setState({ ultracode: true });
    const { run, setEffortLevel } = mount(CAPABLE);
    run('/effort max');
    expect(setEffortLevel).toHaveBeenCalledWith('max');
    expect(useSettingsStore.getState().ultracode).toBe(true);
  });
});
