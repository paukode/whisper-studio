import { useCallback, useMemo, useRef, useState } from 'react';
import { useUIStore } from '@/stores/uiStore';
import { useDismiss, useFocusTrap } from '@/hooks/useDismiss';
import { useResizableDialog, type ResizeEdges } from '@/hooks/useResizableDialog';
import { useLocalStorage } from '@/hooks/useLocalStorage';
import { useSlidingIndicator } from '@/hooks/useSlidingIndicator';
import { STORAGE_KEYS } from '@/utils/storageKeys';
import { trackSheen } from '@/utils/sheen';
import { GeneralSettings } from './GeneralSettings';
import { MCPSettings } from './MCPSettings';
import { CodeToolsPanel } from './CodeToolsPanel';
import { ImportPanel } from './ImportPanel';
import { SkillsPanel } from './SkillsPanel';
import { CostsPanel } from './CostsPanel';
import { HooksPanel } from './HooksPanel';
import { CronPanel } from './CronPanel';
import { PluginsPanel } from './PluginsPanel';
import { ModelModePanel } from './ModelModePanel';
import { ModelsPanel } from './ModelsPanel';
import { FeatureFlagsPanel } from './FeatureFlagsPanel';
import { AppearancePanel } from './AppearancePanel';

/** The flat tab ids. Each is a valid `settingsTab` value: every
 *  `openSettings(<id>)` caller (ChatPanel, MoreMenu, the command palette,
 *  slash commands, tests) lands on its rail item + sub-tab through
 *  {@link TAB_ROUTE}. An unknown id opens the default. */
export type SettingsTabId =
  | 'general'
  | 'model-mode'
  | 'models'
  | 'feature-flags'
  | 'skills'
  | 'mcp'
  | 'import'
  | 'hooks'
  | 'code-tools'
  | 'cron'
  | 'plugins'
  | 'costs'
  | 'appearance';

interface SettingsTab {
  id: SettingsTabId;
  label: string;
}

/** The flat destination list. The command palette derives its "Settings: …"
 *  entries from this, so every one of these ids still resolves to a real place
 *  in the dialog (via {@link TAB_ROUTE}) and stays reachable in one click. */
export const SETTINGS_TABS: SettingsTab[] = [
  { id: 'general', label: 'General' },
  { id: 'model-mode', label: 'Model mode' },
  { id: 'models', label: 'Models' },
  { id: 'feature-flags', label: 'Feature flags' },
  { id: 'skills', label: 'Skills' },
  { id: 'mcp', label: 'MCP servers' },
  { id: 'import', label: 'Import project' },
  { id: 'hooks', label: 'Hooks' },
  { id: 'code-tools', label: 'Code tools' },
  { id: 'cron', label: 'Scheduled tasks' },
  { id: 'plugins', label: 'Plugins' },
  { id: 'costs', label: 'Costs' },
  { id: 'appearance', label: 'Appearance' },
];

/* ────────────────────────────────────────────────────────────────────────
   Grouped left rail. Each rail item renders one or more panels under a
   secondary sub-tab strip. Single-panel items (every item but Models)
   render their one panel with no sub-tab strip.
   ──────────────────────────────────────────────────────────────────────── */

type RailItemId =
  | 'general'
  | 'model-mode'
  | 'models'
  | 'skills'
  | 'plugins'
  | 'mcp'
  | 'code-tools'
  | 'hooks'
  | 'cron'
  | 'import'
  | 'appearance'
  | 'costs'
  | 'feature-flags';

interface SubTab {
  /** A `settingsTab` value: deep-linking to this id opens this exact sub-tab. */
  id: string;
  label: string;
  render: () => React.ReactNode;
}

interface RailItem {
  id: RailItemId;
  label: string;
  icon: React.ReactNode;
  subTabs: SubTab[];
}

interface RailGroup {
  label: string;
  items: RailItem[];
}

/* Small stroke icons in the app's line-art style (16px, currentColor). */
const icon = (paths: React.ReactNode): React.ReactNode => (
  <svg
    width="16"
    height="16"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="2"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
  >
    {paths}
  </svg>
);

const RAIL_GROUPS: RailGroup[] = [
  {
    label: 'General',
    items: [
      {
        id: 'general',
        label: 'General',
        icon: icon(<><circle cx="7.5" cy="15.5" r="4.5" /><path d="M10.7 12.3L20 3M17 6l2 2M14 9l2 2" /></>),
        subTabs: [{ id: 'general', label: 'General', render: () => <GeneralSettings /> }],
      },
      {
        id: 'appearance',
        label: 'Appearance',
        icon: icon(<><circle cx="13.5" cy="6.5" r="1.5" /><circle cx="17.5" cy="10.5" r="1.5" /><circle cx="8.5" cy="7.5" r="1.5" /><circle cx="6.5" cy="12.5" r="1.5" /><path d="M12 2a10 10 0 0 0 0 20c1.1 0 2-.9 2-2 0-.5-.2-1-.5-1.3-.3-.4-.5-.8-.5-1.3 0-1.1.9-2 2-2h2.3A5.7 5.7 0 0 0 22 9.7C22 5.4 17.5 2 12 2z" /></>),
        subTabs: [{ id: 'appearance', label: 'Appearance', render: () => <AppearancePanel /> }],
      },
    ],
  },
  {
    label: 'Chat and models',
    items: [
      {
        id: 'model-mode',
        label: 'Model mode',
        icon: icon(<><circle cx="12" cy="12" r="3" /><path d="M12 3v2M12 19v2M3 12h2M19 12h2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M18.4 5.6L17 7M7 17l-1.4 1.4" /></>),
        subTabs: [{ id: 'model-mode', label: 'Model mode', render: () => <ModelModePanel /> }],
      },
      {
        id: 'models',
        label: 'Models',
        icon: icon(<><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z" /><path d="M3.27 6.96L12 12l8.73-5.04M12 22V12" /></>),
        subTabs: [
          { id: 'models', label: 'Chat', render: () => <ModelsPanel section="chat" /> },
          { id: 'models-discover', label: 'Discover', render: () => <ModelsPanel section="discover" /> },
          { id: 'models-transcription', label: 'Transcription', render: () => <ModelsPanel section="transcription" /> },
          { id: 'models-indexing', label: 'Indexing', render: () => <ModelsPanel section="indexing" /> },
        ],
      },
    ],
  },
  {
    label: 'Tools and automation',
    // What the assistant can use (skills, plugins, MCP servers, code tools),
    // then what runs on its own (hooks around tool calls, scheduled tasks),
    // then the one-time import that brings skills and MCP servers in.
    items: [
      {
        id: 'skills',
        label: 'Skills',
        icon: icon(<><path d="M12 2l2.4 4.9 5.4.8-3.9 3.8.9 5.4L12 14.8 7.2 17.3l.9-5.4L4.2 8.1l5.4-.8z" /></>),
        subTabs: [{ id: 'skills', label: 'Skills', render: () => <SkillsPanel /> }],
      },
      {
        id: 'plugins',
        label: 'Plugins',
        icon: icon(<><path d="M9 2v6M15 2v6" /><path d="M6 8h12v3a6 6 0 0 1-12 0z" /><path d="M12 17v5" /></>),
        subTabs: [{ id: 'plugins', label: 'Plugins', render: () => <PluginsPanel /> }],
      },
      {
        id: 'mcp',
        label: 'MCP servers',
        icon: icon(<><rect x="3" y="3" width="7" height="7" rx="1" /><rect x="14" y="3" width="7" height="7" rx="1" /><rect x="3" y="14" width="7" height="7" rx="1" /><rect x="14" y="14" width="7" height="7" rx="1" /></>),
        subTabs: [{ id: 'mcp', label: 'MCP servers', render: () => <MCPSettings /> }],
      },
      {
        id: 'code-tools',
        label: 'Code tools',
        icon: icon(<><path d="M8 7l-5 5 5 5" /><path d="M16 7l5 5-5 5" /><path d="M14 4l-4 16" /></>),
        subTabs: [{ id: 'code-tools', label: 'Code tools', render: () => <CodeToolsPanel /> }],
      },
      {
        id: 'hooks',
        label: 'Hooks',
        icon: icon(<><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7" /><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7" /></>),
        subTabs: [{ id: 'hooks', label: 'Hooks', render: () => <HooksPanel /> }],
      },
      {
        id: 'cron',
        label: 'Scheduled tasks',
        icon: icon(<><circle cx="12" cy="12" r="9" /><path d="M12 7v5l3 2" /></>),
        subTabs: [{ id: 'cron', label: 'Scheduled tasks', render: () => <CronPanel /> }],
      },
      {
        id: 'import',
        label: 'Import project',
        icon: icon(<><path d="M12 3v12" /><path d="M7 10l5 5 5-5" /><path d="M4 21h16" /></>),
        subTabs: [{ id: 'import', label: 'Import project', render: () => <ImportPanel /> }],
      },
    ],
  },
  {
    label: 'Usage and advanced',
    items: [
      {
        id: 'costs',
        label: 'Costs',
        icon: icon(<><path d="M3 3v18h18" /><path d="M7 14l3-3 3 3 5-6" /></>),
        subTabs: [{ id: 'costs', label: 'Costs', render: () => <CostsPanel /> }],
      },
      {
        id: 'feature-flags',
        label: 'Feature flags',
        icon: icon(<><path d="M4 21V4" /><path d="M4 4h12l-2 4 2 4H4" /></>),
        subTabs: [{ id: 'feature-flags', label: 'Feature flags', render: () => <FeatureFlagsPanel /> }],
      },
    ],
  },
];

const ALL_RAIL_ITEMS: RailItem[] = RAIL_GROUPS.flatMap((g) => g.items);

/** Resolve any `settingsTab` value to its rail item + sub-tab. Built from the
 *  rail so it can never drift: every rail id and every sub-tab id (which
 *  include every flat tab id) is routable. Unknown values fall back to the
 *  first destination (General). */
export const TAB_ROUTE: Record<string, { rail: RailItemId; sub: string }> = (() => {
  const map: Record<string, { rail: RailItemId; sub: string }> = {};
  for (const item of ALL_RAIL_ITEMS) {
    // The rail id itself lands on the item's first sub-tab.
    map[item.id] = { rail: item.id, sub: item.subTabs[0].id };
    for (const st of item.subTabs) {
      map[st.id] = { rail: item.id, sub: st.id };
    }
  }
  return map;
})();

const DEFAULT_ROUTE = TAB_ROUTE['general'];

/** Every edge and corner resizes the dialog; corners sit above the edges. */
const RESIZE_HANDLES: ReadonlyArray<{ side: string; edges: ResizeEdges }> = [
  { side: 'n', edges: { n: true } },
  { side: 'e', edges: { e: true } },
  { side: 's', edges: { s: true } },
  { side: 'w', edges: { w: true } },
  { side: 'ne', edges: { n: true, e: true } },
  { side: 'se', edges: { s: true, e: true } },
  { side: 'sw', edges: { s: true, w: true } },
  { side: 'nw', edges: { n: true, w: true } },
];

/** A press on the header's own buttons (Close) must not move the dialog. */
const onHeaderButton = (e: React.SyntheticEvent) =>
  (e.target as HTMLElement).closest('button') !== null;

export const SettingsModal: React.FC = () => {
  const settingsOpen = useUIStore((s) => s.settingsOpen);
  const settingsTab = useUIStore((s) => s.settingsTab);
  const closeSettings = useUIStore((s) => s.closeSettings);
  const openSettings = useUIStore((s) => s.openSettings);
  // Resizable from every edge and movable by the header, like the other
  // resizable dialogs; the size and place persist, and a double-click on the
  // header puts it back. The Costs tab needs the room most.
  const {
    dialogRef: modalRef,
    style: dialogStyle,
    onMoveStart,
    onResizeStart,
    reset: resetDialog,
    sized,
  } = useResizableDialog(STORAGE_KEYS.SETTINGS_GEOMETRY, { defaultW: 960, minW: 640, minH: 420 });
  const railRef = useRef<HTMLElement>(null);
  const subTabsRef = useRef<HTMLDivElement>(null);
  // The rail folds to a strip of icons; the choice is kept across opens.
  const [railCollapsed, setRailCollapsed] = useLocalStorage<boolean>(
    STORAGE_KEYS.SETTINGS_RAIL_COLLAPSED,
    false,
  );
  const toggleRail = useCallback(() => setRailCollapsed((was) => !was), [setRailCollapsed]);

  const route = TAB_ROUTE[settingsTab] ?? DEFAULT_ROUTE;
  const activeItem = useMemo(
    () => ALL_RAIL_ITEMS.find((i) => i.id === route.rail) ?? ALL_RAIL_ITEMS[0],
    [route.rail],
  );
  const activeSub =
    activeItem.subTabs.find((st) => st.id === route.sub) ?? activeItem.subTabs[0];
  const hasSubTabs = activeItem.subTabs.length > 1;

  // The selection is one shape that slides between items: the rail's pill
  // flows into the content panel, the sub-tab pill moves along its strip.
  useSlidingIndicator(railRef, '.settings-rail-item.active', [settingsOpen, activeItem.id], {
    stretch: true,
  });
  useSlidingIndicator(subTabsRef, '.settings-subtab.active', [
    settingsOpen,
    activeItem.id,
    activeSub.id,
  ]);

  // Which way the new panel comes in: from below when the selection moved
  // down the rail (or right along the sub-tabs), from above otherwise.
  const order =
    ALL_RAIL_ITEMS.indexOf(activeItem) * 100 + activeItem.subTabs.indexOf(activeSub);
  const [entered, setEntered] = useState<{ order: number; dir: 'down' | 'up' }>({
    order,
    dir: 'down',
  });
  const enterDir = order === entered.order ? entered.dir : order > entered.order ? 'down' : 'up';
  if (order !== entered.order) setEntered({ order, dir: enterDir });

  // Escape closes (a deliberate, explicit gesture). The modal does NOT close on
  // a backdrop click, a mouse-leave, or focus loss — the overlay has no dismiss
  // handler — so selecting text and releasing the mouse outside the window can
  // never make Settings disappear. It closes only via the × button or Escape.
  // The focus trap keeps Tab inside and restores focus to the trigger
  // (e.g. the header gear) on close — it owns initial focus too.
  useDismiss(modalRef, closeSettings, { enabled: settingsOpen, outsideClick: false });
  useFocusTrap(modalRef, settingsOpen);

  // Arrow-key roving for the vertical rail (Up/Down) and, when present, the
  // horizontal sub-tab strip (Left/Right + Home/End). Both activate on move,
  // the conventional tab-strip behaviour.
  const onRailKey = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
      e.preventDefault();
      const idx = ALL_RAIL_ITEMS.findIndex((i) => i.id === activeItem.id);
      const next =
        e.key === 'ArrowDown'
          ? (idx + 1) % ALL_RAIL_ITEMS.length
          : (idx - 1 + ALL_RAIL_ITEMS.length) % ALL_RAIL_ITEMS.length;
      openSettings(ALL_RAIL_ITEMS[next].id);
      requestAnimationFrame(() => {
        const btns = railRef.current?.querySelectorAll<HTMLButtonElement>('.settings-rail-item');
        btns?.[next]?.focus();
      });
    },
    [activeItem.id, openSettings],
  );

  const onSubTabKey = useCallback(
    (e: React.KeyboardEvent) => {
      const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
      if (!keys.includes(e.key)) return;
      e.preventDefault();
      const subs = activeItem.subTabs;
      const idx = subs.findIndex((st) => st.id === activeSub.id);
      let next = idx;
      if (e.key === 'ArrowRight') next = (idx + 1) % subs.length;
      else if (e.key === 'ArrowLeft') next = (idx - 1 + subs.length) % subs.length;
      else if (e.key === 'Home') next = 0;
      else if (e.key === 'End') next = subs.length - 1;
      openSettings(subs[next].id);
      requestAnimationFrame(() => {
        const btns = subTabsRef.current?.querySelectorAll<HTMLButtonElement>('.settings-subtab');
        btns?.[next]?.focus();
      });
    },
    [activeItem.subTabs, activeSub.id, openSettings],
  );

  if (!settingsOpen) return null;

  const panelId = `settings-panel-${activeItem.id}-${activeSub.id}`;
  const subTabId = (id: string) => `settings-subtab-${activeItem.id}-${id}`;

  return (
    <div className="settings-overlay" role="presentation">
      <div
        className={`settings-container settings-container--rail${sized ? ' is-sized' : ''}${
          railCollapsed ? ' rail-collapsed' : ''
        }`}
        ref={modalRef}
        style={dialogStyle}
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-title"
      >
        <div
          className="settings-header"
          onPointerDown={(e) => {
            if (!onHeaderButton(e)) onMoveStart(e);
          }}
          onDoubleClick={(e) => {
            if (!onHeaderButton(e)) resetDialog();
          }}
        >
          <div className="settings-header-lead">
            <button
              className="btn-icon settings-rail-toggle"
              onClick={toggleRail}
              aria-label={railCollapsed ? 'Show section names' : 'Show icons only'}
              aria-expanded={!railCollapsed}
              title={railCollapsed ? 'Show section names' : 'Show icons only'}
              type="button"
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M15 6l-6 6 6 6" />
              </svg>
            </button>
            <h2 id="settings-title">Settings</h2>
          </div>
          <button
            className="btn-icon settings-close"
            onClick={closeSettings}
            aria-label="Close settings"
            type="button"
          >
            ✕
          </button>
        </div>

        <div className="settings-layout">
          <nav
            className="settings-rail"
            aria-label="Settings sections"
            ref={railRef}
            onKeyDown={onRailKey}
            onMouseMove={(e) => trackSheen(e, '.settings-rail-item')}
          >
            <div className="settings-rail-pill" aria-hidden="true" />
            {RAIL_GROUPS.map((group) => (
              <div className="settings-group" role="group" aria-label={group.label} key={group.label}>
                <div className="settings-group-title" aria-hidden="true">
                  {group.label}
                </div>
                {group.items.map((item) => {
                  const active = item.id === activeItem.id;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      className={`settings-rail-item${active ? ' active' : ''}`}
                      aria-current={active ? 'page' : undefined}
                      title={railCollapsed ? item.label : undefined}
                      onClick={() => openSettings(item.id)}
                    >
                      <span className="settings-rail-icon">{item.icon}</span>
                      <span className="settings-rail-label">{item.label}</span>
                    </button>
                  );
                })}
              </div>
            ))}
          </nav>

          <div className="settings-main">
            {hasSubTabs && (
              <div
                className="settings-subtabs"
                role="tablist"
                aria-label={`${activeItem.label} sections`}
                ref={subTabsRef}
                onKeyDown={onSubTabKey}
              >
                {activeItem.subTabs.map((st) => {
                  const active = st.id === activeSub.id;
                  return (
                    <button
                      key={st.id}
                      id={subTabId(st.id)}
                      type="button"
                      role="tab"
                      aria-selected={active}
                      aria-controls={panelId}
                      tabIndex={active ? 0 : -1}
                      className={`settings-subtab${active ? ' active' : ''}`}
                      onClick={() => openSettings(st.id)}
                    >
                      {st.label}
                    </button>
                  );
                })}
              </div>
            )}

            <div
              key={panelId}
              className={`settings-body settings-body--from-${enterDir}`}
              role="tabpanel"
              id={panelId}
              aria-labelledby={hasSubTabs ? subTabId(activeSub.id) : undefined}
              aria-label={hasSubTabs ? undefined : activeItem.label}
              tabIndex={0}
            >
              {activeSub.render()}
            </div>
          </div>
        </div>

        {RESIZE_HANDLES.map((h) => (
          <div
            key={h.side}
            className={`ws-rz ws-rz-${h.side}`}
            onPointerDown={onResizeStart(h.edges)}
            aria-hidden="true"
          />
        ))}
      </div>
    </div>
  );
};
