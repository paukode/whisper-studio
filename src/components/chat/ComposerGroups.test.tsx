import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

// settingsStore imports the api client; stub so rendering is inert.
vi.mock('@/api/client', () => ({
  get: vi.fn(), put: vi.fn(() => Promise.resolve({})), post: vi.fn(), del: vi.fn(),
  patch: vi.fn(() => Promise.resolve({ ok: true })),
}));
// The Context row of an on-device model needs the theme provider; these tests
// are about the rows around it.
vi.mock('./LocalContextWindowSlider', () => ({ LocalContextWindowSlider: () => null }));

import { PermissionGroup, ThinkGroup } from './ComposerGroups';
import { put } from '@/api/client';
import { getActiveChatStore } from '@/stores/sessionRuntimes';
import { useSettingsStore } from '@/stores/settingsStore';
import { useSessionStore } from '@/stores/sessionStore';
import type { ModelSettings, Session } from '@/types/session';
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
      sessionId={null}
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
      <ThinkGroup sessionId={null} open={false} onToggle={vi.fn()} onClose={vi.fn()} modelOpen={false} onToggleModel={vi.fn()} onSelectModel={vi.fn()} />,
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
      expect(turnModelSettings(null), level).toEqual({ model: LUNA.key, effort_level: level, ultracode: true });
    }
    fireEvent.click(ultracodeSwitch());
    expect(useSettingsStore.getState().effortLevel).toBe(CLOUD_TIERS[CLOUD_TIERS.length - 1]);
    expect(turnModelSettings(null).ultracode).toBe(false);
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
    expect(turnModelSettings(null).ultracode).toBe(false);
    expect(useSettingsStore.getState().ultracode).toBe(true);
    expect(vi.mocked(put)).not.toHaveBeenCalled();
  });

  it('applies the stored choice again on a model that can orchestrate', () => {
    useSettingsStore.setState({ ultracode: true });
    const { rerender } = renderThink();
    const again = () => rerender(
      <ThinkGroup sessionId={null} open onToggle={vi.fn()} onClose={vi.fn()} modelOpen={false} onToggleModel={vi.fn()} onSelectModel={vi.fn()} />,
    );
    useSettingsStore.getState().setSelectedModel(HAIKU.key);
    again();
    expect(ultracodeSwitch()).not.toBeChecked();
    useSettingsStore.getState().setSelectedModel(LUNA.key);
    again();
    expect(ultracodeSwitch()).toBeChecked();
    expect(ultracodeSwitch()).toBeEnabled();
    expect(turnModelSettings(null).ultracode).toBe(true);
  });
});

describe('ThinkGroup panel', () => {
  beforeEach(() => setCloudModel('max'));

  it('labels every row, with no description beside the obvious ones', () => {
    renderThink();
    const panel = screen.getByTestId('think-panel');
    for (const text of ['Model', 'Thinking', 'Ultracode']) expect(panel).toHaveTextContent(text);
    expect(panel.querySelector('.cg-row-label small')).toBeNull();
    expect(panel.querySelector('.cg-note')).toBeNull();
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

describe('ThinkGroup in a session', () => {
  const session = (id: string, modelSettings?: ModelSettings): Session => ({
    id, title: id, customTitle: false, generatedTitle: false, createdAt: '', updatedAt: 'then',
    segments: [], chatHistory: [], speakerNames: {}, ...(modelSettings ? { modelSettings } : {}),
  });
  const think = (sessionId: string | null) => (
    <ThinkGroup sessionId={sessionId} open onToggle={vi.fn()} onClose={vi.fn()} modelOpen={false} onToggleModel={vi.fn()} onSelectModel={vi.fn()} />
  );
  const shown = () => ({
    model: screen.getByTitle(/^Model:/).textContent,
    level: screen.getByRole('radio', { checked: true }).textContent,
    ultracode: (screen.getByRole('switch', { name: 'Ultracode' }) as HTMLInputElement).checked,
  });

  beforeEach(() => {
    setCloudModel('medium');
    useSettingsStore.setState({ localThinkingLevel: 'medium' });
    useSessionStore.setState({
      liveSessions: {
        A: session('A', { model: 'luna', effortLevel: 'max', localThinkingLevel: 'low', ultracode: true }),
        B: session('B', { model: 'haiku', effortLevel: 'low', localThinkingLevel: 'low', ultracode: false }),
        OLD: session('OLD'),
      },
    });
  });

  it('shows each session its own model, level and Ultracode switch', () => {
    const { rerender } = render(think('A'));
    expect(shown()).toEqual({ model: 'GPT-6 Luna', level: 'Max', ultracode: true });
    rerender(think('B'));
    expect(shown()).toEqual({ model: 'Haiku', level: 'Low', ultracode: false });
    rerender(think('A'));
    expect(shown()).toEqual({ model: 'GPT-6 Luna', level: 'Max', ultracode: true });
  });

  it('a change in one session leaves the other as it was', () => {
    const { rerender } = render(think('A'));
    fireEvent.click(screen.getByTestId('effort-option-low'));
    fireEvent.click(screen.getByRole('switch', { name: 'Ultracode' }));
    expect(shown()).toEqual({ model: 'GPT-6 Luna', level: 'Low', ultracode: false });
    rerender(think('B'));
    expect(shown()).toEqual({ model: 'Haiku', level: 'Low', ultracode: false });
    expect(useSessionStore.getState().liveSessions.B.modelSettings).toEqual(
      { model: 'haiku', effortLevel: 'low', localThinkingLevel: 'low', ultracode: false });
  });

  it('a session with no stored settings shows the latest pick, and its first change stores the full record', () => {
    useSettingsStore.setState({ ultracode: true });
    render(think('OLD'));
    expect(shown()).toEqual({ model: 'GPT-6 Luna', level: 'Medium', ultracode: true });
    fireEvent.click(screen.getByTestId('effort-option-high'));
    expect(useSessionStore.getState().liveSessions.OLD.modelSettings).toEqual(
      { model: 'luna', effortLevel: 'high', localThinkingLevel: 'medium', ultracode: true });
    // The settings change does not reorder the session list.
    expect(useSessionStore.getState().liveSessions.OLD.updatedAt).toBe('then');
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
    // The explanation is in the "?" beside the option, not in the option.
    expect(screen.getByTestId('mode-option-plan')).not.toHaveTextContent(/changes come back as a proposal/);
    const tip = screen.getByTestId('mode-option-plan').parentElement!.querySelector('[role="tooltip"]');
    expect(tip).toHaveTextContent(/changes come back as a proposal/);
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
