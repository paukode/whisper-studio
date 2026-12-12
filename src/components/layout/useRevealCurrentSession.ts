import { useEffect } from 'react';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { useHiddenFoldersStore } from '@/stores/hiddenFoldersStore';
import { sortPrefsOf, useSessionPaneStore } from '@/stores/sessionPaneStore';
import { arrangeSessions, keysAbove } from './sessionSort';

/**
 * Keep the session in view visible in the sessions pane. When another session
 * comes into view (a new session, one opened from a folder's menu or the
 * command palette), its top-level group, its folder and its group in the
 * folder open if they were collapsed, and the list scrolls to its row.
 */
export function useRevealCurrentSession(list: React.RefObject<HTMLElement | null>): void {
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  useEffect(() => {
    if (!currentSessionId) return;
    const { sessions } = useSessionStore.getState();
    if (!sessions.some((s) => s.id === currentSessionId)) return;
    const pane = useSessionPaneStore.getState();
    const sections = arrangeSessions(sessions, {
      hidden: new Set(useHiddenFoldersStore.getState().hidden),
      pinnedFolders: new Set(pane.pinnedFolders),
      prefs: sortPrefsOf(pane),
    });
    const ui = useUIStore.getState();
    for (const { key, collapsedByDefault } of keysAbove(sections, currentSessionId)) {
      if (ui.sessionGroupsCollapsed[key] ?? collapsedByDefault) ui.setSessionGroupCollapsed(key, false);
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
