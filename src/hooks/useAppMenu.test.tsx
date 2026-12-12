import { act, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const pickFolder = vi.hoisted(() => vi.fn());
vi.mock('@/services/workspaceConnection', () => ({ pickFolder }));
const recording = vi.hoisted(() => ({
  startRecordingHere: vi.fn(),
  stopRecording: vi.fn(),
  goToRecording: vi.fn(),
}));
vi.mock('@/services/recordingActions', () => recording);
const settings = vi.hoisted(() => ({
  setTranscriptionModel: vi.fn(),
  setTranslation: vi.fn(),
  setSpeakerCount: vi.fn(),
}));
vi.mock('@/services/transcriptSettings', () => settings);
const clearActions = vi.hoisted(() => ({ confirmClearTranscript: vi.fn() }));
vi.mock('@/services/clearActions', () => clearActions);

import { runAppMenuAction, useAppMenu } from './useAppMenu';
import { APP_MENU_EVENT, type AppMenuState } from '@/services/appMenuBridge';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { useUIStore } from '@/stores/uiStore';
import { useSessionStore } from '@/stores/sessionStore';
import { useDockStore } from '@/stores/dockStore';
import { useBackgroundTaskStore } from '@/stores/backgroundTaskStore';
import { knownFolders } from '@/components/layout/sessionGroups';
import { useRecordingStore } from '@/stores/recordingStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { MODEL_OPTIONS, targetsFor } from '@/components/transcription/TranscriptionPanel';

const summary = (id: string, over: Record<string, unknown> = {}) => ({
  id,
  title: id,
  date: new Date().toISOString(),
  segmentCount: 0,
  chatCount: 1,
  workspacePath: '',
  pinned: false,
  archived: false,
  ...over,
});

function Harness() {
  useAppMenu();
  return null;
}

let posted: AppMenuState[] = [];

beforeEach(() => {
  posted = [];
  (window as unknown as { webkit: unknown }).webkit = {
    messageHandlers: { appMenu: { postMessage: (m: AppMenuState) => posted.push(m) } },
  };
  useUIStore.setState({
    sidebarCollapsed: false, transcriptVisible: false, wsConnected: false,
    workspacePanelCollapsed: false, terminalOpen: false, terminalLive: false, terminalShow: null,
  });
  useDockStore.setState({ panels: [], sizes: [], open: false, liveSession: null });
  useBackgroundTaskStore.setState({ panelOpen: false });
  useRecordingStore.setState({
    isRecording: false, recordingSessionId: null, nativeSource: null, micEnabled: true,
    takeSources: null, speakerCount: 0,
  });
  useSettingsStore.setState((s) => ({
    config: { ...s.config, transcriptionBackend: 'streaming', translateMode: 'off', translateTarget: 'en' },
  }));
  Object.values(recording).forEach((f) => f.mockClear());
  Object.values(settings).forEach((f) => f.mockClear());
  useSessionStore.setState({
    currentSessionId: 'a',
    sessions: [summary('a', { workspacePath: '/p/zeta' }), summary('b', { workspacePath: '/p/eta' })] as never,
  });
});

afterEach(() => {
  delete (window as unknown as { webkit?: unknown }).webkit;
  vi.restoreAllMocks();
});

const mount = () =>
  render(
    <ThemeProvider>
      <Harness />
    </ThemeProvider>,
  );

describe('useAppMenu state', () => {
  it('tells the menu the session pane folders, the session in view and the panes', () => {
    mount();
    const last = posted[posted.length - 1];
    const { sessions } = useSessionStore.getState();
    expect(last.folders).toEqual(knownFolders(sessions, new Set()));
    expect(last.hasSession).toBe(true);
    expect(last.panes.sidebar).toEqual({ shown: true, available: true });
    // No workspace: no workspace pane and no terminal to show.
    expect(last.panes.workspace.available).toBe(false);
    expect(last.panes.terminal.available).toBe(false);
  });

  it('posts again when a pane changes, and not when nothing the menu shows changes', () => {
    mount();
    const before = posted.length;
    act(() => useUIStore.getState().toggleSidebar());
    expect(posted.length).toBe(before + 1);
    expect(posted[posted.length - 1].panes.sidebar.shown).toBe(false);
    // A new array with the same sessions moves nothing on the menu.
    act(() => useSessionStore.setState({ sessions: [...useSessionStore.getState().sessions] }));
    expect(posted.length).toBe(before + 1);
  });

  it('runs an action the shell sends', () => {
    mount();
    act(() => {
      window.dispatchEvent(new CustomEvent(APP_MENU_EVENT, { detail: { action: 'toggle-sidebar', arg: '' } }));
    });
    expect(useUIStore.getState().sidebarCollapsed).toBe(true);
  });
});

describe('runAppMenuAction', () => {
  const setTheme = vi.fn();

  it('starts a session in the chosen folder, or none when the picker is cancelled', async () => {
    const create = vi.spyOn(useSessionStore.getState(), 'createSession').mockReturnValue('x');
    runAppMenuAction('new-session', '/p/zeta', setTheme);
    expect(create).toHaveBeenLastCalledWith('/p/zeta');
    pickFolder.mockResolvedValueOnce(null);
    runAppMenuAction('new-session-choose', '', setTheme);
    await Promise.resolve();
    expect(create).toHaveBeenCalledTimes(1);
    pickFolder.mockResolvedValueOnce('/p/new');
    runAppMenuAction('new-session-choose', '', setTheme);
    await vi.waitFor(() => expect(create).toHaveBeenLastCalledWith('/p/new'));
  });

  it('flips each pane: workspace, terminal, docs', () => {
    runAppMenuAction('toggle-workspace', '', setTheme);
    expect(useUIStore.getState().workspacePanelCollapsed).toBe(true);
    runAppMenuAction('toggle-workspace', '', setTheme);
    expect(useUIStore.getState().workspacePanelCollapsed).toBe(false);
    runAppMenuAction('toggle-terminal', '', setTheme);
    expect(useUIStore.getState().terminalOpen).toBe(true);
    runAppMenuAction('toggle-docs', '', setTheme);
    expect(useDockStore.getState().panels.some((p) => p.kind === 'docs')).toBe(true);
    runAppMenuAction('toggle-docs', '', setTheme);
    expect(useDockStore.getState().panels.some((p) => p.kind === 'docs')).toBe(false);
  });

  it('opens a docs page, and sets only a theme it knows', () => {
    runAppMenuAction('docs', 'ref-shortcuts.html', setTheme);
    expect(useDockStore.getState().panels.find((p) => p.kind === 'docs')?.meta?.page).toBe('ref-shortcuts.html');
    runAppMenuAction('theme', 'dark', setTheme);
    runAppMenuAction('theme', 'neon', setTheme);
    expect(setTheme.mock.calls).toEqual([['dark']]);
  });

  it('archives the session in view, and unarchives it on the next call', () => {
    const flags = vi.spyOn(useSessionStore.getState(), 'setSessionFlags').mockImplementation(() => {});
    runAppMenuAction('archive-session', '', setTheme);
    expect(flags).toHaveBeenLastCalledWith('a', { archived: true });
    useSessionStore.setState({ sessions: [summary('a', { archived: true })] as never });
    runAppMenuAction('archive-session', '', setTheme);
    expect(flags).toHaveBeenLastCalledWith('a', { archived: false });
  });
});

describe('the Record menu', () => {
  const setTheme = vi.fn();
  const last = () => posted[posted.length - 1];

  it('tells the menu whether this session or another one records', () => {
    mount();
    expect(last().recording).toEqual({ here: false, elsewhere: false });
    act(() => useRecordingStore.setState({ isRecording: true, recordingSessionId: 'a' }));
    expect(last().recording).toEqual({ here: true, elsewhere: false });
    act(() => useRecordingStore.setState({ recordingSessionId: 'b' }));
    expect(last().recording).toEqual({ here: false, elsewhere: true });
    expect(last().sources.locked).toBe(true);
  });

  it('sends the panel lists and the checked entries', () => {
    mount();
    expect(last().lists.model.map((c) => c.value)).toEqual(MODEL_OPTIONS.map((o) => o.value));
    expect(last().lists.translate[0]).toMatchObject({ value: 'off', label: 'Off' });
    expect(last().lists.target.map((c) => c.value)).toEqual(targetsFor('off').map((t) => t.code));
    expect(last().choices).toMatchObject({ model: 'streaming', translate: 'off', target: 'en', speakers: '0' });
    act(() => useSettingsStore.setState((s) => ({ config: { ...s.config, translateMode: 'canary' } })));
    expect(last().lists.target.map((c) => c.value)).toEqual(targetsFor('canary').map((t) => t.code));
  });

  it('shows the sources the next take captures: the mic stands in with no Mac source', () => {
    mount();
    expect(last().sources).toMatchObject({ mic: true, micToggleable: false, systemAudio: false, app: '' });
    act(() => useRecordingStore.getState().setNativeSource({ pid: 7, name: 'Zoom', bundleID: 'us.zoom' }));
    expect(last().sources).toMatchObject({ micToggleable: true, systemAudio: false, app: 'Zoom' });
  });

  it('starts here when idle, stops a take here, and never starts beside another take', () => {
    runAppMenuAction('toggle-recording', '', setTheme);
    expect(recording.startRecordingHere).toHaveBeenCalledTimes(1);
    useRecordingStore.setState({ isRecording: true, recordingSessionId: 'a' });
    runAppMenuAction('toggle-recording', '', setTheme);
    expect(recording.stopRecording).toHaveBeenCalledTimes(1);
    useRecordingStore.setState({ recordingSessionId: 'b' });
    runAppMenuAction('toggle-recording', '', setTheme);
    expect(recording.startRecordingHere).toHaveBeenCalledTimes(1);
    expect(recording.stopRecording).toHaveBeenCalledTimes(1);
  });

  it('turns system audio on and off, and leaves the sources of a running take alone', () => {
    runAppMenuAction('toggle-system-audio', '', setTheme);
    expect(useRecordingStore.getState().nativeSource?.pid).toBe(-1);
    runAppMenuAction('toggle-system-audio', '', setTheme);
    expect(useRecordingStore.getState().nativeSource).toBeNull();
    useRecordingStore.setState({ isRecording: true });
    runAppMenuAction('toggle-system-audio', '', setTheme);
    expect(useRecordingStore.getState().nativeSource).toBeNull();
  });

  it('changes a transcript setting only to a value the panel offers', () => {
    runAppMenuAction('transcription-model', 'whisper', setTheme);
    runAppMenuAction('transcription-model', 'gpt', setTheme);
    expect(settings.setTranscriptionModel.mock.calls).toEqual([['whisper']]);
    runAppMenuAction('translation', 'canary', setTheme);
    expect(settings.setTranslation).toHaveBeenLastCalledWith('canary', 'en');
    useSettingsStore.setState((s) => ({ config: { ...s.config, translateMode: 'canary' } }));
    runAppMenuAction('translate-target', 'de', setTheme);
    expect(settings.setTranslation).toHaveBeenLastCalledWith('canary', 'de');
    runAppMenuAction('translate-target', 'xx', setTheme);
    expect(settings.setTranslation).toHaveBeenCalledTimes(2);
    runAppMenuAction('speakers', '3', setTheme);
    runAppMenuAction('speakers', '9', setTheme);
    expect(settings.setSpeakerCount.mock.calls).toEqual([[3]]);
  });

  it('asks before it clears the transcript of the session in view', () => {
    runAppMenuAction('clear-transcript', '', setTheme);
    expect(clearActions.confirmClearTranscript).toHaveBeenCalledWith(useSessionStore.getState().currentSessionId);
  });
});
