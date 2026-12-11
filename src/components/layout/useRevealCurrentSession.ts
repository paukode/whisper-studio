import { useEffect } from 'react';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { bucketForSession } from './sessionGroups';

/**
 * Keep the session in view visible in the sessions pane. When another session
 * comes into view (a new session, one opened from a folder's menu or the
 * command palette), its folder and its date group open if they were
 * collapsed, and the list scrolls to its row.
 */
export function useRevealCurrentSession(list: React.RefObject<HTMLElement | null>): void {
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  useEffect(() => {
    if (!currentSessionId) return;
    const row = useSessionStore.getState().sessions.find((s) => s.id === currentSessionId);
    if (!row) return;
    const ui = useUIStore.getState();
    if (row.workspacePath) {
      const folderKey = `folder:${row.workspacePath}`;
      const bucket = bucketForSession(row);
      const bucketKey = `${row.workspacePath}\u0000${bucket}`;
      if (ui.sessionGroupsCollapsed[folderKey]) ui.setSessionGroupCollapsed(folderKey, false);
      if (ui.sessionGroupsCollapsed[bucketKey] ?? bucket === 'Archived') {
        ui.setSessionGroupCollapsed(bucketKey, false);
      }
    }
    // Wait one frame so an opened group renders its rows first. A row that is
    // already in full view stays where it is (a click never moves the list);
    // otherwise it comes to the middle, with its folder above it in view.
    const frame = requestAnimationFrame(() => {
      const pane = list.current;
      const active = pane?.querySelector('.session-item.active');
      if (!pane || !active) return;
      const box = pane.getBoundingClientRect();
      const at = active.getBoundingClientRect();
      if (at.top < box.top || at.bottom > box.bottom) active.scrollIntoView({ block: 'center' });
    });
    return () => cancelAnimationFrame(frame);
  }, [currentSessionId, list]);
}
