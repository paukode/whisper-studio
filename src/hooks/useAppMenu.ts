/**
 * The page side of the Mac app's menu bar (macapp/shell/AppMenu.swift).
 *
 * It sends the menu the state it shows (which panes are on screen and which
 * the page can show now, the theme, the folders of the session pane, the
 * session in view, the recording, its audio sources and the transcript
 * settings) each time that state changes, and it runs the menu's actions.
 * Import, Export and Rename act on the session pane's own controls, so
 * Sidebar.tsx runs those, and CaptureSourceMenu.tsx opens its own list.
 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { useRecordingStore } from '@/stores/recordingStore';
import { useActiveTranscriptionStore } from '@/stores/sessionRuntimes';
import { useSettingsStore } from '@/stores/settingsStore';
import { useBackgroundTaskStore } from '@/stores/backgroundTaskStore';
import { useDockStore } from '@/stores/dockStore';
import { useHiddenFoldersStore } from '@/stores/hiddenFoldersStore';
import { useTheme } from '@/providers/ThemeProvider';
import { pickFolder } from '@/services/workspaceConnection';
import { goToRecording, startRecordingHere, stopRecording } from '@/services/recordingActions';
import { confirmClearTranscript } from '@/services/clearActions';
import { setSpeakerCount, setTranscriptionModel, setTranslation } from '@/services/transcriptSettings';
import { isNativeTranslationAvailable } from '@/services/nativeTranslation';
import { MODEL_OPTIONS, targetsFor, translatorOptions } from '@/components/transcription/TranscriptionPanel';
import { knownFolders } from '@/components/layout/sessionGroups';
import {
  hasAppMenu,
  onAppMenuAction,
  postAppMenuState,
  type AppMenuAction,
  type AppMenuChoice,
  type AppMenuState,
} from '@/services/appMenuBridge';
import type { ThemeKey } from '@/types/theme';

const THEME_KEYS: readonly string[] = ['auto', 'light', 'dark'];

/** The speaker counts the transcript panel offers; 0 is automatic. */
const SPEAKER_COUNTS = [0, 1, 2, 3, 4, 5, 6, 7, 8];

const SYSTEM_AUDIO = { pid: -1, name: 'System audio' };

const modelChoices: AppMenuChoice[] = MODEL_OPTIONS.map((o) => ({ value: o.value, label: o.label }));

const speakerChoices: AppMenuChoice[] = SPEAKER_COUNTS.map((n) => ({
  value: String(n),
  label: n === 0 ? 'Auto' : `${n} Speaker${n > 1 ? 's' : ''}`,
}));

/** The translators of the panel's Translate list. Its "off" entry reads
 *  "Translate: off" there; under Record > Translation it reads "Off". */
function translatorChoices(appleAvailable: boolean): AppMenuChoice[] {
  return translatorOptions(appleAvailable).map((o) => ({
    value: o.value,
    label: o.value === 'off' ? 'Off' : o.label,
    disabled: o.disabled ?? false,
  }));
}

/** The sources the recorder captures: those of the running take, or when
 *  idle those the next take will capture (the mic stands in whenever no Mac
 *  audio source is armed). Same rule as CaptureSourceMenu.tsx. */
function shownSources() {
  const rec = useRecordingStore.getState();
  const native = rec.takeSources ? rec.takeSources.native : rec.nativeSource;
  const mic = rec.takeSources ? rec.takeSources.mic : rec.micEnabled || !native;
  return { native, mic };
}

/** Run one menu action. `setTheme` comes from the theme context. */
export function runAppMenuAction(action: AppMenuAction, arg: string, setTheme: (key: ThemeKey) => void): void {
  const ui = useUIStore.getState();
  const sessions = useSessionStore.getState();
  const dock = useDockStore.getState();
  const current = sessions.sessions.find((s) => s.id === sessions.currentSessionId);
  switch (action) {
    case 'new-session':
      sessions.createSession(arg);
      return;
    case 'new-session-choose':
      void pickFolder().then((folder) => {
        if (folder) useSessionStore.getState().createSession(folder);
      });
      return;
    case 'settings':
      ui.openSettings(arg || undefined);
      return;
    case 'command-palette':
      ui.openCommandPalette();
      return;
    case 'toggle-sidebar':
      ui.toggleSidebar();
      return;
    case 'toggle-transcript':
      ui.toggleTranscript();
      return;
    case 'toggle-workspace':
      if (ui.workspacePanelCollapsed) ui.expandWorkspacePanel();
      else ui.collapseWorkspacePanel();
      return;
    case 'toggle-terminal':
      ui.toggleTerminal();
      return;
    case 'toggle-tasks': {
      const tasks = useBackgroundTaskStore.getState();
      tasks.setPanelOpen(!tasks.panelOpen);
      return;
    }
    case 'toggle-docs':
      if (dock.open && dock.panels.some((p) => p.kind === 'docs')) dock.closePanel('docs');
      else dock.openDocs();
      return;
    case 'toggle-live':
      if (dock.open && dock.panels.some((p) => p.kind === 'live')) dock.closeLive();
      else dock.openLive();
      return;
    case 'theme':
      if (THEME_KEYS.includes(arg)) setTheme(arg as ThemeKey);
      return;
    case 'docs':
      dock.openDocs(arg || undefined);
      return;
    case 'branch-session':
      if (current) void sessions.branchSession(current.id);
      return;
    case 'archive-session':
      if (current) sessions.setSessionFlags(current.id, { archived: !current.archived });
      return;
    case 'toggle-recording': {
      const rec = useRecordingStore.getState();
      if (rec.isRecording && rec.recordingSessionId === sessions.currentSessionId) stopRecording();
      else if (!rec.isRecording) startRecordingHere();
      return;
    }
    case 'go-to-recording':
      goToRecording();
      return;
    case 'toggle-mic': {
      const rec = useRecordingStore.getState();
      if (!rec.isRecording) rec.setMicEnabled(!rec.micEnabled);
      return;
    }
    case 'toggle-system-audio': {
      const rec = useRecordingStore.getState();
      if (rec.isRecording) return;
      rec.setNativeSource(shownSources().native?.pid === -1 ? null : SYSTEM_AUDIO);
      return;
    }
    case 'clear-app-audio': {
      const rec = useRecordingStore.getState();
      if (!rec.isRecording) rec.setNativeSource(null);
      return;
    }
    case 'transcription-model': {
      const option = MODEL_OPTIONS.find((o) => o.value === arg);
      if (option) setTranscriptionModel(option.backend);
      return;
    }
    case 'translation': {
      const choice = translatorChoices(isNativeTranslationAvailable()).find((c) => c.value === arg);
      if (choice && !choice.disabled) setTranslation(arg, useSettingsStore.getState().config.translateTarget);
      return;
    }
    case 'translate-target': {
      const mode = useSettingsStore.getState().config.translateMode;
      if (targetsFor(mode).some((t) => t.code === arg)) setTranslation(mode, arg);
      return;
    }
    case 'speakers': {
      const count = Number(arg);
      if (SPEAKER_COUNTS.includes(count)) setSpeakerCount(count);
      return;
    }
    case 'clear-transcript':
      void confirmClearTranscript(sessions.currentSessionId);
      return;
    case 'open-audio-sources': // CaptureSourceMenu.tsx
    case 'import-sessions':
    case 'export-session':
    case 'rename-session':
      return; // Sidebar.tsx
  }
}

export function useAppMenu(): void {
  const sidebarCollapsed = useUIStore((s) => s.sidebarCollapsed);
  const transcriptVisible = useUIStore((s) => s.transcriptVisible);
  const wsConnected = useUIStore((s) => s.wsConnected);
  const workspacePanelCollapsed = useUIStore((s) => s.workspacePanelCollapsed);
  const terminalOpen = useUIStore((s) => s.terminalOpen);
  const terminalLive = useUIStore((s) => s.terminalLive);
  const terminalShown = useUIStore((s) => s.terminalShow !== null);
  const isRecording = useRecordingStore((s) => s.isRecording);
  const recordingSessionId = useRecordingStore((s) => s.recordingSessionId);
  const nativeSource = useRecordingStore((s) => s.nativeSource);
  const micEnabled = useRecordingStore((s) => s.micEnabled);
  const takeSources = useRecordingStore((s) => s.takeSources);
  const speakerCount = useRecordingStore((s) => s.speakerCount);
  const transcriptionBackend = useSettingsStore((s) => s.config.transcriptionBackend);
  const translateMode = useSettingsStore((s) => s.config.translateMode);
  const translateTarget = useSettingsStore((s) => s.config.translateTarget);
  const hasSegments = useActiveTranscriptionStore((s) => s.segments.length > 0);
  const taskRows = useBackgroundTaskStore((s) => Object.keys(s.tasks).length);
  const tasksOpen = useBackgroundTaskStore((s) => s.panelOpen);
  const dockOpen = useDockStore((s) => s.open);
  const docsOpen = useDockStore((s) => s.panels.some((p) => p.kind === 'docs'));
  const liveOpen = useDockStore((s) => s.panels.some((p) => p.kind === 'live'));
  const hasLive = useDockStore((s) => s.liveSession !== null);
  const sessions = useSessionStore((s) => s.sessions);
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  const hidden = useHiddenFoldersStore((s) => s.hidden);
  const { themeKey, setTheme } = useTheme();
  // The shell injects the translation bridge before the page loads, so one
  // probe holds for the page's life (as in TranscriptionPanel.tsx).
  const [appleAvailable] = useState(isNativeTranslationAvailable);

  const state = useMemo<AppMenuState>(() => {
    const current = sessions.find((s) => s.id === currentSessionId);
    const recordingHere = isRecording && recordingSessionId === currentSessionId;
    const native = takeSources ? takeSources.native : nativeSource;
    const mic = takeSources ? takeSources.mic : micEnabled || !native;
    // The terminal panel is mounted on these terms (AppShell.tsx).
    const terminalMounted = wsConnected || terminalLive || terminalShown;
    return {
      panes: {
        sidebar: { shown: !sidebarCollapsed, available: true },
        transcript: { shown: transcriptVisible, available: isRecording || hasSegments },
        workspace: { shown: wsConnected && !workspacePanelCollapsed, available: wsConnected },
        terminal: { shown: terminalMounted && terminalOpen, available: terminalMounted },
        tasks: { shown: tasksOpen && taskRows > 0, available: taskRows > 0 },
        docs: { shown: dockOpen && docsOpen, available: true },
        live: { shown: dockOpen && liveOpen, available: hasLive },
      },
      hasSession: current !== undefined,
      sessionArchived: current?.archived ?? false,
      folders: knownFolders(sessions, new Set(hidden)),
      recording: { here: recordingHere, elsewhere: isRecording && !recordingHere },
      sources: {
        mic,
        micToggleable: native !== null,
        systemAudio: native?.pid === -1,
        app: native && native.pid !== -1 ? native.name : '',
        locked: isRecording,
      },
      hasTranscript: hasSegments,
      choices: {
        theme: themeKey,
        model: transcriptionBackend,
        translate: translateMode,
        target: translateTarget,
        speakers: String(speakerCount),
      },
      lists: {
        model: modelChoices,
        translate: translatorChoices(appleAvailable),
        target: targetsFor(translateMode).map((t) => ({ value: t.code, label: t.name })),
        speakers: speakerChoices,
      },
    };
  }, [
    sidebarCollapsed, transcriptVisible, wsConnected, workspacePanelCollapsed, terminalOpen,
    terminalLive, terminalShown, isRecording, hasSegments, taskRows, tasksOpen, dockOpen,
    docsOpen, liveOpen, hasLive, sessions, currentSessionId, hidden, themeKey,
    recordingSessionId, nativeSource, micEnabled, takeSources, speakerCount,
    transcriptionBackend, translateMode, translateTarget, appleAvailable,
  ]);

  // Send only a change: a session list update that moves nothing the menu
  // shows posts nothing.
  const lastSent = useRef('');
  useEffect(() => {
    if (!hasAppMenu()) return;
    const key = JSON.stringify(state);
    if (key === lastSent.current) return;
    lastSent.current = key;
    postAppMenuState(state);
  }, [state]);

  useEffect(() => onAppMenuAction((action, arg) => runAppMenuAction(action, arg, setTheme)), [setTheme]);
}
