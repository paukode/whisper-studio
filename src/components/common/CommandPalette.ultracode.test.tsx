import { describe, expect, it, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

// The palette's Ultracode entry is the same switch as the composer's
// Ultracode row: same store action, same config write, and offered only for
// a model that can run workflows.
vi.mock('@/api/client', () => ({
  put: vi.fn(() => Promise.resolve({})),
  patch: vi.fn(() => Promise.resolve({ ok: true })),
}));
vi.mock('@/providers/ThemeProvider', () => ({
  useTheme: () => ({ themes: [], setTheme: vi.fn(), resolvedTheme: 'dark', themeKey: 'dark' }),
}));
vi.mock('@/hooks/useDismiss', () => ({ useDismiss: () => {} }));
vi.mock('@/components/chat/dataRetentionConsent', () => ({ requestModelChange: vi.fn() }));

import { CommandPalette } from './CommandPalette';
import { useUIStore } from '@/stores/uiStore';
import { useSettingsStore, type ModelEntry } from '@/stores/settingsStore';
import { patch, put } from '@/api/client';
import { useSessionStore } from '@/stores/sessionStore';

const CAPABLE: ModelEntry = { key: 'opus', name: 'Opus', effort_levels: ['low', 'high', 'max'], supports_ultracode: true };
const INCAPABLE: ModelEntry = { key: 'haiku', name: 'Haiku', effort_levels: [], supports_ultracode: false };
const ON_DEVICE: ModelEntry = { key: 'gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'max'] };

const titles = () => screen.queryAllByRole('button').map((b) => b.querySelector('.cmdk-item-title')?.textContent ?? '');

describe('CommandPalette: Ultracode entry', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useUIStore.setState({ commandPaletteOpen: true, toasts: [] });
    useSettingsStore.setState({
      models: [CAPABLE, INCAPABLE, ON_DEVICE],
      selectedModel: CAPABLE.key,
      effortLevel: 'high',
      ultracode: false,
    });
  });

  it('turns the switch on, then offers to turn it off', () => {
    const { unmount } = render(<CommandPalette />);
    expect(screen.queryByText('Ultracode: turn off')).toBeNull();
    fireEvent.click(screen.getByText('Ultracode: turn on'));
    expect(useSettingsStore.getState().ultracode).toBe(true);
    expect(put).toHaveBeenLastCalledWith('/api/config', { ultracode: true });
    unmount();

    useUIStore.setState({ commandPaletteOpen: true });
    render(<CommandPalette />);
    expect(screen.queryByText('Ultracode: turn on')).toBeNull();
    fireEvent.click(screen.getByText('Ultracode: turn off'));
    expect(useSettingsStore.getState().ultracode).toBe(false);
    expect(put).toHaveBeenLastCalledWith('/api/config', { ultracode: false });
  });

  it('leaves the thinking level alone', () => {
    render(<CommandPalette />);
    const before = useSettingsStore.getState().effortLevel;
    fireEvent.click(screen.getByText('Ultracode: turn on'));
    expect(useSettingsStore.getState().effortLevel).toBe(before);
  });

  it('is one entry, and no effort entry carries the name', () => {
    render(<CommandPalette />);
    expect(titles().filter((t) => /ultracode/i.test(t))).toEqual(['Ultracode: turn on']);
    // One "Set effort" entry per level of the model, none of them Ultracode.
    const effort = titles().filter((t) => t.startsWith('Set effort:'));
    expect(effort).toHaveLength((CAPABLE.effort_levels ?? []).length);
  });

  it.each([
    ['a model that cannot run workflows', INCAPABLE],
    ['an on-device model', ON_DEVICE],
  ])('has no entry for %s, even with the stored switch on', (_name, model) => {
    useSettingsStore.setState({ selectedModel: model.key, ultracode: true });
    render(<CommandPalette />);
    expect(titles().some((t) => /ultracode/i.test(t))).toBe(false);
  });
});

describe('CommandPalette: the session in view', () => {
  const live = (id: string, ultracode: boolean) => ({
    id, title: id, customTitle: false, generatedTitle: false, createdAt: '', updatedAt: '',
    segments: [], chatHistory: [], speakerNames: {},
    modelSettings: { model: CAPABLE.key, effortLevel: 'low', ultracode },
  });

  beforeEach(() => {
    vi.clearAllMocks();
    useUIStore.setState({ commandPaletteOpen: true, toasts: [] });
    useSettingsStore.setState({ models: [CAPABLE, INCAPABLE, ON_DEVICE], selectedModel: CAPABLE.key, effortLevel: 'high', ultracode: false });
    useSessionStore.setState({ currentSessionId: 'A', liveSessions: { A: live('A', true), B: live('B', true) } });
  });

  it('offers what the session in view has, and changes that session only', () => {
    render(<CommandPalette />);
    fireEvent.click(screen.getByText('Ultracode: turn off'));
    const { A, B } = useSessionStore.getState().liveSessions;
    expect(A.modelSettings?.ultracode).toBe(false);
    expect(B.modelSettings?.ultracode).toBe(true);
    expect(patch).toHaveBeenCalledWith('/api/sessions/A/settings', expect.objectContaining({ ultracode: false }));
    useSessionStore.setState({ currentSessionId: null, liveSessions: {} });
  });
});
