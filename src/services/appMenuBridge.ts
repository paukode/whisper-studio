/**
 * The Mac app's menu bar and the page (macapp/shell/AppMenu.swift).
 *
 *  - shell -> page: a menu item fires `window` event `ws-menu` with
 *    `detail: { action, arg }`. `onAppMenuAction` hands it to a handler.
 *  - page -> shell: `postAppMenuState` sends the state the menu needs to
 *    title and dim its items (Show or Hide Sidebar, the folders of New
 *    Session in Folder, the checked theme).
 *
 * In a plain browser there is no shell: no event fires, and the post does
 * nothing.
 */

export const APP_MENU_EVENT = 'ws-menu';

export const APP_MENU_ACTIONS = [
  'new-session',
  'new-session-choose',
  'import-sessions',
  'export-session',
  'rename-session',
  'branch-session',
  'archive-session',
  'settings',
  'command-palette',
  'toggle-sidebar',
  'toggle-transcript',
  'toggle-workspace',
  'toggle-terminal',
  'toggle-tasks',
  'toggle-docs',
  'toggle-live',
  'theme',
  'docs',
  'toggle-recording',
  'go-to-recording',
  'toggle-mic',
  'toggle-system-audio',
  'clear-app-audio',
  'open-audio-sources',
  'transcription-model',
  'translation',
  'translate-target',
  'speakers',
  'clear-transcript',
] as const;

export type AppMenuAction = (typeof APP_MENU_ACTIONS)[number];

export type AppMenuPaneKey = 'sidebar' | 'transcript' | 'workspace' | 'terminal' | 'tasks' | 'docs' | 'live';

export interface AppMenuPane {
  /** The pane is on screen: the menu item says Hide. */
  shown: boolean;
  /** The page can show it now. A pane neither shown nor available is dimmed. */
  available: boolean;
}

/** One entry of a choice list (a submenu with one checked item). */
export interface AppMenuChoice {
  value: string;
  label: string;
  /** Shown but dimmed, with the reason in its label. */
  disabled?: boolean;
}

/** The choice lists the menu builds submenus from, and the checked value of
 *  each. The shell keys both by the same name. */
export type AppMenuChoiceKey = 'theme' | 'model' | 'translate' | 'target' | 'speakers';

export interface AppMenuState {
  panes: Record<AppMenuPaneKey, AppMenuPane>;
  hasSession: boolean;
  sessionArchived: boolean;
  folders: { name: string; path: string }[];
  recording: {
    /** The session in view records: the menu offers Stop. */
    here: boolean;
    /** Another session records: Start is dimmed, Go to Recording works. */
    elsewhere: boolean;
  };
  sources: {
    mic: boolean;
    /** The mic can go off only while a Mac audio source stands in for it. */
    micToggleable: boolean;
    systemAudio: boolean;
    /** The app whose audio is captured; empty for none. */
    app: string;
    /** A take runs: its sources stay as they are until it stops. */
    locked: boolean;
  };
  hasTranscript: boolean;
  choices: Record<AppMenuChoiceKey, string>;
  lists: Record<Exclude<AppMenuChoiceKey, 'theme'>, AppMenuChoice[]>;
}

/** The shell's handler. Window.webkit is declared once (nativeAudioSource.ts)
 *  for one bridge only, so read this one through a local cast, as
 *  nativeTranslation.ts does. */
function appMenuHandler(): { postMessage: (message: unknown) => void } | undefined {
  const w = window as unknown as {
    webkit?: { messageHandlers?: { appMenu?: { postMessage: (m: unknown) => void } } };
  };
  return w.webkit?.messageHandlers?.appMenu;
}

/** True inside the Mac app, where the menu bar listens. */
export function hasAppMenu(): boolean {
  return appMenuHandler() !== undefined;
}

export function postAppMenuState(state: AppMenuState): void {
  appMenuHandler()?.postMessage(state);
}

function isAction(value: unknown): value is AppMenuAction {
  return typeof value === 'string' && (APP_MENU_ACTIONS as readonly string[]).includes(value);
}

/** Call `handler` for each menu action; returns the unsubscribe. An event
 *  with an unknown action or no detail is ignored. */
export function onAppMenuAction(handler: (action: AppMenuAction, arg: string) => void): () => void {
  const listener = (event: Event) => {
    const detail = (event as CustomEvent<unknown>).detail as { action?: unknown; arg?: unknown } | null;
    if (!detail || !isAction(detail.action)) return;
    handler(detail.action, typeof detail.arg === 'string' ? detail.arg : '');
  };
  window.addEventListener(APP_MENU_EVENT, listener);
  return () => window.removeEventListener(APP_MENU_EVENT, listener);
}
