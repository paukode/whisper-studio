import React from 'react';
import type { MenuItem } from '@/components/common/ContextMenu';
import { SessionIcon, VerticalDots } from './SessionIcon';

interface SessionFolderHeaderProps {
  name: string;
  path: string;
  count: number;
  missing: boolean;
  /** The user pinned the folder: it sits at the top of the pane. */
  pinned: boolean;
  collapsed: boolean;
  /** The session in view belongs to this folder. */
  active: boolean;
  menuOpen: boolean;
  onToggle: () => void;
  onNewSession: () => void;
  onMenu: (e: React.MouseEvent) => void;
}

/** One folder row of the session pane: fold it, start a session in it (+),
 *  or open its menu (the vertical dots). The two buttons show on hover. */
export const SessionFolderHeader: React.FC<SessionFolderHeaderProps> = ({
  name, path, count, missing, pinned, collapsed, active, menuOpen, onToggle, onNewSession, onMenu,
}) => (
  <div
    className={`session-folder${active ? ' active' : ''}${menuOpen ? ' menu-open' : ''}`}
    onClick={onToggle}
    role="button"
    tabIndex={0}
    aria-expanded={!collapsed}
    title={missing ? `${path} (not found on disk)` : path}
    onKeyDown={(e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onToggle();
      }
    }}
  >
    <SessionIcon name={collapsed ? 'chevronRight' : 'chevronDown'} size={12} className="session-folder-chevron" />
    <SessionIcon name="folder" size={15} className="session-folder-icon" />
    <span className="session-folder-name">{name}</span>
    {pinned && (
      <span className="session-folder-pin" title="Pinned" aria-label="Pinned">
        <SessionIcon name="pin" size={12} />
      </span>
    )}
    {missing && <span className="session-folder-missing">missing</span>}
    <span className="session-folder-count">{count}</span>
    <button
      type="button"
      className="session-folder-btn"
      title={`New session in ${name}`}
      aria-label={`New session in ${name}`}
      onClick={(e) => {
        e.stopPropagation();
        onNewSession();
      }}
      disabled={missing}
    >
      <SessionIcon name="plus" size={14} />
    </button>
    <button
      type="button"
      className={`session-folder-btn${menuOpen ? ' active' : ''}`}
      title="Folder options"
      aria-label="Folder options"
      aria-haspopup="menu"
      aria-expanded={menuOpen}
      onClick={(e) => {
        e.stopPropagation();
        onMenu(e);
      }}
    >
      <VerticalDots />
    </button>
  </div>
);

export interface FolderMenuActions {
  togglePin: () => void;
  newSession: () => void;
  openWorkspace: () => void;
  openIn: (app: 'finder' | 'vscode' | 'kiro') => void;
  remove: () => void;
}

/** The folder menu: pin it, start a session, show the folder, open it
 *  elsewhere, or remove it from the list (its sessions stay on disk). Pin
 *  comes first, as in the session menu. */
export function folderMenuItems(
  { missing, pinned }: { missing: boolean; pinned: boolean },
  act: FolderMenuActions,
): MenuItem[] {
  return [
    { label: pinned ? 'Unpin' : 'Pin', icon: <SessionIcon name="pin" />, onClick: act.togglePin },
    { label: 'New session here', icon: <SessionIcon name="plus" />, onClick: act.newSession, disabled: missing },
    { label: 'Open workspace', icon: <SessionIcon name="sidebar" />, onClick: act.openWorkspace, disabled: missing },
    { label: 'Show in Finder', icon: <SessionIcon name="folderOpen" />, onClick: () => act.openIn('finder'), disabled: missing },
    { label: 'Open in VS Code', icon: <SessionIcon name="code" />, onClick: () => act.openIn('vscode'), disabled: missing },
    { label: 'Open in Kiro', icon: <SessionIcon name="code" />, onClick: () => act.openIn('kiro'), disabled: missing },
    { separator: true, label: '' },
    { label: 'Remove from list', icon: <SessionIcon name="eyeOff" />, onClick: act.remove },
  ];
}

/** "Move to": the other folders of the pane, no folder, or a folder to pick. */
export function moveToItems(
  current: string,
  folders: { path: string; name: string }[],
  move: (folder: string) => void,
  chooseFolder: () => void,
): MenuItem[] {
  return [
    ...folders
      .filter((f) => f.path !== current)
      .map((f) => ({ label: f.name, icon: <SessionIcon name="folder" />, onClick: () => move(f.path) })),
    ...(current ? [{ label: 'No folder', icon: <SessionIcon name="laptop" />, onClick: () => move('') }] : []),
    { separator: true, label: '' },
    { label: 'Choose folder…', icon: <SessionIcon name="folderPlus" />, onClick: chooseFolder },
  ];
}
