import { describe, expect, it, beforeEach, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

// settingsStore actions PUT via the api client; stub it so rendering is inert.
vi.mock('@/api/client', () => ({
  get: vi.fn().mockResolvedValue({}),
  put: vi.fn().mockResolvedValue({}),
  post: vi.fn(),
  del: vi.fn(),
}));

import { ModelModePanel } from './ModelModePanel';
import { put } from '@/api/client';
import { useSettingsStore } from '@/stores/settingsStore';
import type { ModelEntry } from '@/types/settings';

const WRITER = 'One-shot writer (long summaries)';

const MODELS: ModelEntry[] = [
  { key: 'sonnet', name: 'Claude Sonnet' },
  { key: 'local_qwen35_9b', name: 'Qwen3.5 9B (Local)', is_local: true },
];

function setMode(mode: 'cloud' | 'hybrid' | 'local', backends: Record<string, string> = {}) {
  useSettingsStore.setState((s) => ({ models: MODELS, config: { ...s.config, modelMode: mode, backends } }));
}

const optionTexts = (select: HTMLSelectElement) => Array.from(select.options).map((o) => o.text);

describe('ModelModePanel', () => {
  beforeEach(() => {
    vi.mocked(put).mockClear();
    setMode('cloud');
  });

  it('shows the mode select but no writer picker in cloud mode', () => {
    render(<ModelModePanel />);
    expect((screen.getByLabelText('Mode') as HTMLSelectElement).value).toBe('cloud');
    expect(screen.queryByLabelText(WRITER)).toBeNull();
  });

  it('hides the writer picker in local mode', () => {
    setMode('local');
    render(<ModelModePanel />);
    expect(screen.queryByLabelText(WRITER)).toBeNull();
  });

  it('offers only the one-shot writer in hybrid mode, defaulting to the cloud backend', () => {
    setMode('hybrid');
    render(<ModelModePanel />);
    const writer = screen.getByLabelText(WRITER) as HTMLSelectElement;
    expect(writer.value).toBe('haiku');
    expect(screen.getAllByRole('combobox')).toHaveLength(2);
  });

  it('lists every installed on-device model and no cloud chat model', () => {
    setMode('hybrid');
    render(<ModelModePanel />);
    const texts = optionTexts(screen.getByLabelText(WRITER) as HTMLSelectElement);
    expect(texts).toContain('Qwen3.5 9B (Local)');
    expect(texts).not.toContain('Claude Sonnet');
    expect(texts).toContain('Off');
  });

  it('shows a stored writer that is no longer installed instead of a different one', () => {
    setMode('hybrid', { summary_llm: 'local_gone' });
    render(<ModelModePanel />);
    const writer = screen.getByLabelText(WRITER) as HTMLSelectElement;
    expect(writer.value).toBe('local_gone');
    expect(writer.selectedOptions[0].text).toBe('local_gone (not installed)');
  });

  it('saves the picked writer under summary_llm', () => {
    setMode('hybrid');
    render(<ModelModePanel />);
    fireEvent.change(screen.getByLabelText(WRITER), { target: { value: 'none' } });
    expect(useSettingsStore.getState().config.backends.summary_llm).toBe('none');
    expect(put).toHaveBeenCalledWith('/api/config', { backends: { summary_llm: 'none' } });
  });

  it('says the mode decides the chat picker and where on-device models come from', () => {
    render(<ModelModePanel />);
    const text = document.body.textContent ?? '';
    expect(text).toMatch(/decides which chat models/);
    expect(text).toMatch(/Settings > Models > Discover/);
    expect(text).not.toMatch(/index/i);
  });
});
