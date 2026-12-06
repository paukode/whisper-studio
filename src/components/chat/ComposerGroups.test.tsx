import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

// settingsStore imports the api client; stub so rendering is inert.
vi.mock('@/api/client', () => ({ get: vi.fn(), put: vi.fn(() => Promise.resolve({})), post: vi.fn(), del: vi.fn() }));
// The Context row of an on-device model needs the theme provider; these tests
// are about the rows around it.
vi.mock('./LocalContextWindowSlider', () => ({ LocalContextWindowSlider: () => null }));

import { PermissionGroup, ThinkGroup, WorkspaceGroup } from './ComposerGroups';
import { put } from '@/api/client';
import { getActiveChatStore } from '@/stores/sessionRuntimes';
import { useSettingsStore } from '@/stores/settingsStore';
import type { ModelEntry } from '@/types/settings';
import { turnModelSettings } from '@/hooks/chatStream/turnSettings';
import { EFFORT_NOTES, ULTRACODE_NOTE, ULTRACODE_UNAVAILABLE_NOTE } from '@/utils/effortNotes';

const CLOUD_TIERS = ['low', 'medium', 'high', 'extra', 'max'];

/** A cloud model that can orchestrate, one that cannot, and an on-device one. */
const LUNA: ModelEntry = { key: 'luna', name: 'GPT-6 Luna', effort_levels: CLOUD_TIERS, supports_ultracode: true };
const HAIKU: ModelEntry = { key: 'haiku', name: 'Haiku', effort_levels: ['low', 'high'], supports_ultracode: false };
const GEMMA: ModelEntry = { key: 'gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'low', 'max'], supports_ultracode: false };

function setCloudModel(effortLevel = 'max', tiers: string[] = CLOUD_TIERS) {
  useSettingsStore.setState({
    models: [{ ...LUNA, effort_levels: tiers }, HAIKU, GEMMA],
    selectedModel: 'luna',
    effortLevel,
    ultracode: false,
  });
}

function renderThink(open = true) {
  return render(
    <ThinkGroup
      open={open}
      onToggle={vi.fn()}
      onClose={vi.fn()}
      modelOpen={false}
      onToggleModel={vi.fn()}
      onSelectModel={vi.fn()}
    />,
  );
}

function renderPerm(props: Partial<React.ComponentProps<typeof PermissionGroup>> = {}) {
  return render(
    <PermissionGroup
      open
      onToggle={vi.fn()}
      onClose={vi.fn()}
      permissionMode="default"
      onSelectMode={vi.fn()}
      {...props}
    />,
  );
}

function renderWorkspace(props: Partial<React.ComponentProps<typeof WorkspaceGroup>> = {}) {
  return render(
    <WorkspaceGroup
      open
      onToggle={vi.fn()}
      onClose={vi.fn()}
      connected
      wsPath="/Users/me/code/whisper-studio"
      recentPaths={['/Users/me/code/whisper-studio', '/Users/me/code/other']}
      onBrowse={vi.fn()}
      onConnect={vi.fn()}
      {...props}
    />,
  );
}

describe('ThinkGroup capsule', () => {
  beforeEach(() => setCloudModel());

  it('names the model and the thinking level, each with its setting', () => {
    renderThink(false);
    expect(screen.getByTitle('Model: GPT-6 Luna')).toHaveTextContent('GPT-6 Luna');
    expect(screen.getByTitle('Thinking: Max')).toHaveTextContent('Max');
    expect(screen.queryByTestId('think-panel')).toBeNull();
  });

  it('drops the thinking segment for a model with no levels', () => {
    setCloudModel('high', []);
    renderThink(false);
    expect(screen.queryByTitle(/^Thinking:/)).toBeNull();
  });

  it('shows Off for an on-device model', () => {
    useSettingsStore.setState({
      models: [{ key: 'gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'low', 'max'] }] as never,
      selectedModel: 'gemma',
      localThinkingLevel: 'none',
    });
    renderThink(false);
    expect(screen.getByTitle('Thinking: Off')).toBeTruthy();
  });

  it('shows Ultracode beside the level only while it is active', () => {
    const { rerender } = renderThink(false);
    const capsule = () => screen.getByRole('button', { name: /^How it thinks:/ });
    const again = () => rerender(
      <ThinkGroup open={false} onToggle={vi.fn()} onClose={vi.fn()} modelOpen={false} onToggleModel={vi.fn()} onSelectModel={vi.fn()} />,
    );
    expect(screen.queryByTestId('ultracode-chip')).toBeNull();
    expect(capsule().getAttribute('aria-label')).not.toMatch(/Ultracode/);

    useSettingsStore.setState({ ultracode: true });
    again();
    // The level stays a real level; Ultracode is its own segment.
    expect(screen.getByTitle('Thinking: Max')).toHaveTextContent('Max');
    expect(screen.getByTestId('ultracode-chip')).toHaveTextContent('Ultracode');
    expect(capsule().getAttribute('aria-label')).toMatch(/thinking Max, Ultracode on$/);

    // The same stored choice on models that cannot orchestrate: not shown.
    for (const key of [HAIKU.key, GEMMA.key]) {
      useSettingsStore.setState({ selectedModel: key });
      again();
      expect(screen.queryByTestId('ultracode-chip'), key).toBeNull();
      expect(capsule().getAttribute('aria-label'), key).not.toMatch(/Ultracode/);
    }
  });

  it('keeps the Ultracode text out of the segment that a narrow composer hides', () => {
    // static/style.css hides `.cg-think .cg-t` under 600px. The indication
    // must not sit inside that segment, or a narrow composer would hide it.
    useSettingsStore.setState({ ultracode: true });
    renderThink(false);
    expect(screen.getByTestId('ultracode-chip').closest('.cg-think')).toBeNull();
  });
});

describe('ThinkGroup Ultracode switch', () => {
  beforeEach(() => {
    setCloudModel('high');
    vi.mocked(put).mockClear();
  });

  const ultracodeSwitch = () => screen.getByRole('switch', { name: 'Ultracode' });

  it('is the row directly under Thinking and says what it costs', () => {
    renderThink();
    const row = screen.getByTestId('ultracode-row');
    expect(row.previousElementSibling).toHaveTextContent('Thinking');
    expect(row.previousElementSibling).toContainElement(screen.getByRole('radiogroup', { name: 'Thinking level' }));
    expect(row).toHaveTextContent('Ultracode');
    expect(screen.getByTestId('ultracode-note')).toHaveTextContent(ULTRACODE_NOTE);
    expect(ultracodeSwitch()).toBeEnabled();
    expect(ultracodeSwitch()).not.toBeChecked();
  });

  it('turns the stored switch on and off and saves the config key each time', () => {
    renderThink();
    for (const on of [true, false]) {
      fireEvent.click(ultracodeSwitch());
      expect(useSettingsStore.getState().ultracode).toBe(on);
      expect(vi.mocked(put)).toHaveBeenLastCalledWith('/api/config', { ultracode: on });
      expect((ultracodeSwitch() as HTMLInputElement).checked).toBe(on);
    }
  });

  it('is independent of the thinking level: neither control moves the other', () => {
    renderThink();
    fireEvent.click(ultracodeSwitch());
    for (const level of CLOUD_TIERS) {
      fireEvent.click(screen.getByTestId(`effort-option-${level}`));
      expect(useSettingsStore.getState().ultracode, level).toBe(true);
      // The turn carries the selected level and the switch, at every level.
      expect(turnModelSettings(), level).toEqual({ model: LUNA.key, effort_level: level, ultracode: true });
    }
    fireEvent.click(ultracodeSwitch());
    expect(useSettingsStore.getState().effortLevel).toBe(CLOUD_TIERS[CLOUD_TIERS.length - 1]);
    expect(turnModelSettings().ultracode).toBe(false);
  });

  it.each([
    ['a model that cannot run workflows', HAIKU],
    ['an on-device model', GEMMA],
  ])('stays visible but disabled, with the reason, for %s', (_name, model) => {
    useSettingsStore.setState({ ultracode: true, selectedModel: model.key });
    renderThink();
    expect(screen.getByTestId('ultracode-row')).toBeVisible();
    expect(ultracodeSwitch()).toBeDisabled();
    expect(ultracodeSwitch()).not.toBeChecked();
    expect(screen.getByTestId('ultracode-note')).toHaveTextContent(ULTRACODE_UNAVAILABLE_NOTE);
    // The turn sends false, the stored choice is kept.
    expect(turnModelSettings().ultracode).toBe(false);
    expect(useSettingsStore.getState().ultracode).toBe(true);
    expect(vi.mocked(put)).not.toHaveBeenCalled();
  });

  it('applies the stored choice again on a model that can orchestrate', () => {
    useSettingsStore.setState({ ultracode: true });
    const { rerender } = renderThink();
    const again = () => rerender(
      <ThinkGroup open onToggle={vi.fn()} onClose={vi.fn()} modelOpen={false} onToggleModel={vi.fn()} onSelectModel={vi.fn()} />,
    );
    useSettingsStore.getState().setSelectedModel(HAIKU.key);
    again();
    expect(ultracodeSwitch()).not.toBeChecked();
    useSettingsStore.getState().setSelectedModel(LUNA.key);
    again();
    expect(ultracodeSwitch()).toBeChecked();
    expect(ultracodeSwitch()).toBeEnabled();
    expect(turnModelSettings().ultracode).toBe(true);
  });
});

describe('ThinkGroup panel', () => {
  beforeEach(() => setCloudModel('max'));

  it('labels every row with what it controls', () => {
    renderThink();
    const panel = screen.getByTestId('think-panel');
    for (const text of ['Model', 'who answers', 'Thinking', 'how hard it works']) {
      expect(panel).toHaveTextContent(text);
    }
  });

  it('sets the effort level and explains it', () => {
    renderThink();
    expect(screen.getByTestId('effort-note')).toHaveTextContent(EFFORT_NOTES.max);
    fireEvent.click(screen.getByTestId('effort-option-low'));
    expect(useSettingsStore.getState().effortLevel).toBe('low');
    expect(screen.getByTestId('effort-option-low')).toHaveAttribute('aria-checked', 'true');
    expect(screen.getByTestId('effort-note')).toHaveTextContent(/Light reasoning\. Fast and cheap/);
  });

  it('mentions speed or cost in every effort note', () => {
    for (const note of Object.values(EFFORT_NOTES)) expect(note).toMatch(/fast|slow|speed/i);
  });

});

describe('ThinkGroup usage', () => {
  beforeEach(() => setCloudModel());

  it('closes the panel with this chat\'s tokens and cost once there are any', () => {
    getActiveChatStore().setState({ sessionInputTokens: 303_000, sessionOutputTokens: 3_500, sessionCost: 0.0011 });
    renderThink();
    const panel = screen.getByTestId('think-panel');
    expect(panel).toHaveTextContent('This chat');
    expect(panel.querySelector('.cg-usage .token-counter')).toHaveTextContent(/303K in/);
  });

  it('renders no readout before the first turn', () => {
    getActiveChatStore().setState({ sessionInputTokens: 0, sessionOutputTokens: 0, sessionCost: 0 });
    renderThink();
    expect(screen.getByTestId('think-panel').querySelector('.token-counter')).toBeNull();
  });
});

describe('PermissionGroup', () => {
  it('shows the friendly mode label', () => {
    renderPerm({ open: false });
    expect(screen.getByTitle('Permission mode: Asks first')).toHaveTextContent('Asks first');
  });

  it('tints risky modes amber and red, and safe ones green', () => {
    const { rerender } = renderPerm({ open: false, permissionMode: 'acceptEdits' });
    expect(screen.getByTitle('Permission mode: Accept edits').className).toContain('tone-warn');
    rerender(<PermissionGroup open={false} onToggle={vi.fn()} onClose={vi.fn()} permissionMode="bypassPermissions" onSelectMode={vi.fn()} />);
    expect(screen.getByTitle('Permission mode: Bypass').className).toContain('tone-danger');
    rerender(<PermissionGroup open={false} onToggle={vi.fn()} onClose={vi.fn()} permissionMode="default" onSelectMode={vi.fn()} />);
    expect(screen.getByTitle('Permission mode: Asks first').className).toContain('tone-safe');
  });

  it('lists every mode with its explanation, keyed by value', () => {
    renderPerm();
    for (const value of ['default', 'auto', 'plan', 'acceptEdits', 'bypassPermissions', 'dontAsk']) {
      expect(screen.getByTestId(`mode-option-${value}`)).toBeTruthy();
    }
    expect(screen.getByTestId('mode-option-plan')).toHaveTextContent(/changes come back as a proposal/);
    expect(screen.getByTestId('mode-option-default')).toHaveAttribute('aria-pressed', 'true');
  });

  it('selecting Plan calls onSelectMode with "plan" once', () => {
    const onSelectMode = vi.fn();
    renderPerm({ onSelectMode });
    fireEvent.click(screen.getByTestId('mode-option-plan'));
    expect(onSelectMode).toHaveBeenCalledWith('plan');
    expect(onSelectMode).toHaveBeenCalledTimes(1);
  });
});

describe('WorkspaceGroup', () => {
  it('shows the workspace folder name', () => {
    renderWorkspace({ open: false });
    expect(screen.getByTitle('/Users/me/code/whisper-studio')).toHaveTextContent('whisper-studio');
  });

  it('says so when no workspace is connected', () => {
    renderWorkspace({ open: false, connected: false, wsPath: '' });
    expect(screen.getByTitle('No workspace connected')).toHaveTextContent('No workspace');
  });

  it('offers Browse and the other recent folders, not the connected one', () => {
    const onConnect = vi.fn();
    const onBrowse = vi.fn();
    renderWorkspace({ onConnect, onBrowse });
    expect(screen.queryByTestId('workspace-option-/Users/me/code/whisper-studio')).toBeNull();
    fireEvent.click(screen.getByTestId('workspace-option-/Users/me/code/other'));
    expect(onConnect).toHaveBeenCalledWith('/Users/me/code/other');
    fireEvent.click(screen.getByTestId('workspace-option-browse'));
    expect(onBrowse).toHaveBeenCalledTimes(1);
  });
});
