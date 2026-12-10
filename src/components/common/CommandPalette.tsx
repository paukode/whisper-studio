import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useUIStore } from '@/stores/uiStore';
import { activeUltracode, modelCanOrchestrate, useSettingsStore } from '@/stores/settingsStore';
import { useSessionStore } from '@/stores/sessionStore';
import { useTheme } from '@/providers/ThemeProvider';
import { useDismiss } from '@/hooks/useDismiss';
import { requestModelChange } from '@/components/chat/dataRetentionConsent';
import { effortLabel, thinkingLabel } from '@/utils/effort';
import { PERMISSION_MODES } from '@/utils/permissionModes';
import { SETTINGS_TABS } from '@/components/settings/SettingsModal';
import { toError } from '@/utils/toError';

/**
 * ⌘K command palette: the connective tissue the app was missing.
 * A searchable list over actions that already exist in the stores, so every
 * capability (new session, connect workspace, switch model/mode/theme, open
 * a settings tab, toggle panels) is reachable without hunting for its button.
 *
 * Purely additive: opens from a uiStore flag, runs existing store actions,
 * and dismisses via the shared useDismiss hook. Model switches route through
 * requestModelChange so the Fable-5 retention gate still applies.
 */

interface Command {
  id: string;
  title: string;
  group: string;
  keywords?: string;
  run: () => void;
}

export const CommandPalette: React.FC = () => {
  const open = useUIStore((s) => s.commandPaletteOpen);
  const close = useUIStore((s) => s.closeCommandPalette);
  const models = useSettingsStore((s) => s.models);
  const selectedModel = useSettingsStore((s) => s.selectedModel);
  const ultracodeOn = useSettingsStore(activeUltracode);
  const { themes, setTheme } = useTheme();

  const panelRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(0);

  useDismiss(panelRef, close, { enabled: open, outsideClick: true });

  // Keep the highlighted row visible as the user arrows through a long list.
  useEffect(() => {
    listRef.current?.children[active]?.scrollIntoView({ block: 'nearest' });
  }, [active]);

  const commands = useMemo<Command[]>(() => {
    const ui = useUIStore.getState();
    const settings = useSettingsStore.getState();
    const run = (fn: () => void) => () => { close(); fn(); };

    const list: Command[] = [
      { id: 'new-session', group: 'Session', title: 'New conversation', keywords: 'chat start',
        run: run(() => useSessionStore.getState().createSession()) },
      { id: 'connect-ws', group: 'Workspace', title: 'Connect a workspace', keywords: 'folder open project',
        run: run(() => ui.openWorkspaceConnect()) },
      // Lands on the connected folder's overview; without a workspace it opens
      // the connect dialog, whose indexed-folder menu carries the same action.
      // Reads the store fresh at run time — the memoized `ui` snapshot predates
      // any workspace connected while the palette list was already built.
      { id: 'explore-index', group: 'Workspace', title: 'Explore index (people, topics, connections)', keywords: 'graph entities search folder',
        run: run(() => {
          const s = useUIStore.getState();
          if (s.wsPath) s.openIndexExplorer(s.wsPath);
          else s.openWorkspaceConnect();
        }) },
      { id: 'toggle-transcript', group: 'View', title: 'Toggle transcript panel', keywords: 'transcribe record',
        run: run(() => ui.toggleTranscript()) },
      { id: 'toggle-sidebar', group: 'View', title: 'Toggle sessions sidebar', keywords: 'conversations list',
        run: run(() => ui.toggleSidebar()) },
      { id: 'edit-memory', group: 'Workspace', title: 'Edit project instructions (WHISPER.md)', keywords: 'instructions notes',
        run: run(() => ui.openMemoryEditor()) },
    ];

    // Settings tabs — derived from the modal's own list so the palette can
    // never drift from the tabs that actually exist.
    for (const { id, label } of SETTINGS_TABS) {
      list.push({ id: `settings-${id}`, group: 'Settings', title: `Settings: ${label}`, keywords: 'preferences config',
        run: run(() => ui.openSettings(id)) });
    }

    // Models — routed through the retention gate.
    for (const m of models) {
      list.push({ id: `model-${m.key}`, group: 'Model', title: `Switch model: ${m.name}`, keywords: 'llm',
        run: run(() => { void requestModelChange(m.key); }) });
    }

    // Permission modes. Same write path as ChatInput's Mode dropdown: the
    // server write first, then the store; a failed write keeps the old mode
    // on screen and says why.
    for (const { value, label } of PERMISSION_MODES) {
      list.push({ id: `mode-${label}`, group: 'Mode', title: `Set permission mode: ${label}`, keywords: 'permission',
        run: run(() => {
          settings.setPermissionMode(value).catch((err: unknown) => {
            ui.addToast({ type: 'error', message: `Could not switch the permission mode: ${toError(err).message}` });
          });
        }) });
    }

    // Effort levels — only those the selected model supports. On an on-device
    // model they are its Thinking levels, kept apart from the cloud effort.
    const picked = models.find((m) => m.key === selectedModel);
    const effortLevels = picked?.effort_levels ?? [];
    for (const lvl of effortLevels) {
      if (picked?.is_local) {
        list.push({ id: `effort-${lvl}`, group: 'Thinking', title: `Set thinking: ${thinkingLabel(lvl)}`, keywords: 'effort reasoning depth',
          run: run(() => settings.setLocalThinkingLevel(lvl)) });
      } else {
        list.push({ id: `effort-${lvl}`, group: 'Effort', title: `Set effort: ${effortLabel(lvl)}`, keywords: 'thinking depth',
          run: run(() => settings.setEffortLevel(lvl)) });
      }
    }

    // Ultracode: one entry that turns the composer's switch on or off, only
    // for a model that can run workflows (the switch is disabled elsewhere).
    if (modelCanOrchestrate(picked)) {
      list.push({ id: 'ultracode', group: 'Ultracode', title: ultracodeOn ? 'Ultracode: turn off' : 'Ultracode: turn on',
        keywords: 'workflow orchestration parallel agents',
        run: run(() => settings.setUltracode(!ultracodeOn)) });
    }

    // Themes: keep keywords generic ("appearance") so the distinguishing
    // word (System/Light/Dark) comes from the label, not a shared keyword
    // that would make every theme match "light".
    for (const t of themes) {
      list.push({ id: `theme-${t.key}`, group: 'Theme', title: `Theme: ${t.label}`, keywords: 'appearance color',
        run: run(() => setTheme(t.key)) });
    }

    return list;
  }, [models, selectedModel, ultracodeOn, themes, setTheme, close]);

  const filtered = useMemo(() => {
    const tokens = query.trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (tokens.length === 0) return commands;
    // Every whitespace-separated token must appear somewhere in the
    // command's searchable text, so "theme light" matches "Theme: Light".
    return commands.filter((c) => {
      const hay = `${c.title} ${c.group} ${c.keywords ?? ''}`.toLowerCase();
      return tokens.every((t) => hay.includes(t));
    });
  }, [commands, query]);

  if (!open) return null;

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setActive((i) => Math.min(i + 1, filtered.length - 1)); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setActive((i) => Math.max(i - 1, 0)); }
    else if (e.key === 'Enter') { e.preventDefault(); filtered[active]?.run(); }
    else if (e.key === 'Escape') { e.preventDefault(); close(); }
  };

  return (
    <div className="cmdk-overlay" role="presentation">
      <div ref={panelRef} className="cmdk-panel" role="dialog" aria-modal="true" aria-label="Command palette">
        <div className="cmdk-input-row">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
            <circle cx="11" cy="11" r="7" /><line x1="21" y1="21" x2="16.5" y2="16.5" />
          </svg>
          <input
            className="cmdk-input"
            autoFocus
            placeholder="Type a command or search…"
            value={query}
            onChange={(e) => { setQuery(e.target.value); setActive(0); }}
            onKeyDown={onKeyDown}
          />
          <kbd className="cmdk-esc">esc</kbd>
        </div>
        <div className="cmdk-list" ref={listRef}>
          {filtered.length === 0 ? (
            <div className="cmdk-empty">No matching commands</div>
          ) : (
            filtered.map((c, i) => (
              <button
                key={c.id}
                type="button"
                className={`cmdk-item${i === active ? ' active' : ''}`}
                onMouseEnter={() => setActive(i)}
                onClick={() => c.run()}
              >
                <span className="cmdk-item-title">{c.title}</span>
                <span className="cmdk-item-group">{c.group}</span>
              </button>
            ))
          )}
        </div>
      </div>
    </div>
  );
};
