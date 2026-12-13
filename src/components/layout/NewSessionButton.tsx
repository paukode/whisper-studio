import React, { useCallback, useMemo, useState } from 'react';
import { useSessionStore } from '@/stores/sessionStore';
import { useHiddenFoldersStore } from '@/stores/hiddenFoldersStore';
import { ContextMenu, type MenuItem } from '@/components/common/ContextMenu';
import { pickFolder } from '@/services/workspaceConnection';
import { knownFolders } from './sessionGroups';
import { SessionIcon } from './SessionIcon';

/**
 * The pane's "New session" split button. The main part starts a session with
 * no folder (it sits at the top of the pane and can reach the whole Mac). The
 * arrow lists the folders of the pane and "Choose folder…": a session started
 * there belongs to that folder and works in it.
 */
export const NewSessionButton: React.FC = () => {
  const createSession = useSessionStore((s) => s.createSession);
  const sessions = useSessionStore((s) => s.sessions);
  const hidden = useHiddenFoldersStore((s) => s.hidden);
  const [menuAt, setMenuAt] = useState<{ x: number; y: number } | null>(null);

  const folders = useMemo(() => knownFolders(sessions, new Set(hidden)), [sessions, hidden]);

  const chooseFolder = useCallback(async () => {
    const folder = await pickFolder();
    if (folder) createSession(folder);
  }, [createSession]);

  // The menu opens under the arrow: its right edge meets the arrow's right
  // edge and it grows toward the left, so the pointer stays where it clicked.
  const openMenu = useCallback((e: React.MouseEvent) => {
    const rect = e.currentTarget.getBoundingClientRect();
    setMenuAt((open) => (open ? null : { x: rect.right, y: rect.bottom + 4 }));
  }, []);

  const items: MenuItem[] = [
    {
      label: 'New session',
      icon: <SessionIcon name="laptop" />,
      onClick: () => createSession(''),
    },
    ...(folders.length > 0 ? [{ separator: true, label: '' } satisfies MenuItem] : []),
    ...folders.map((f) => ({
      label: f.name,
      icon: <SessionIcon name="folder" />,
      onClick: () => createSession(f.path),
    })),
    { separator: true, label: '' },
    {
      label: 'Choose folder…',
      icon: <SessionIcon name="folderPlus" />,
      onClick: () => void chooseFolder(),
    },
  ];

  return (
    <div className="new-session-split">
      <button
        type="button"
        className="new-session-main"
        id="newSessionBtn"
        title="New session with no folder"
        onClick={() => createSession('')}
      >
        <SessionIcon name="plus" size={15} />
        <span>New session</span>
      </button>
      <button
        type="button"
        className={`new-session-more${menuAt ? ' active' : ''}`}
        title="New session in a folder"
        aria-label="New session options"
        aria-haspopup="menu"
        aria-expanded={menuAt !== null}
        onClick={openMenu}
      >
        <SessionIcon name="chevronDown" size={14} />
      </button>
      {menuAt && (
        <ContextMenu
          items={items}
          position={menuAt}
          align="end"
          onClose={() => setMenuAt(null)}
          className="ws-context-menu--compact ws-context-menu--icons"
        />
      )}
    </div>
  );
};
