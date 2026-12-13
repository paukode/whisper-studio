import { STORAGE_KEYS } from '@/utils/storageKeys';

/**
 * How the edge of the session pane follows a drag. The edge stops at
 * SIDEBAR_MIN_WIDTH. Dragged on past SIDEBAR_COLLAPSE_AT, the pane closes,
 * as Cmd+B does; dragged back out in the same gesture, it opens again. The
 * width the user chose is kept across restarts.
 */
export const SIDEBAR_MIN_WIDTH = 200;
export const SIDEBAR_MAX_WIDTH = 480;
export const SIDEBAR_COLLAPSE_AT = 100;

export type DragOutcome = { collapsed: true } | { collapsed: false; width: number };

/** What a drag to ``x`` px from the pane's left side does. */
export function dragOutcome(x: number): DragOutcome {
  if (x < SIDEBAR_COLLAPSE_AT) return { collapsed: true };
  return { collapsed: false, width: Math.round(Math.max(SIDEBAR_MIN_WIDTH, Math.min(SIDEBAR_MAX_WIDTH, x))) };
}

/** The saved width, or null for none (the CSS default applies). A value
 *  outside the drag limits is not used. */
export function loadSidebarWidth(): number | null {
  try {
    const n = Number(localStorage.getItem(STORAGE_KEYS.SIDEBAR_WIDTH));
    return Number.isFinite(n) && n >= SIDEBAR_MIN_WIDTH && n <= SIDEBAR_MAX_WIDTH ? n : null;
  } catch {
    return null;
  }
}

export function saveSidebarWidth(width: number | null): void {
  try {
    if (width === null) localStorage.removeItem(STORAGE_KEYS.SIDEBAR_WIDTH);
    else localStorage.setItem(STORAGE_KEYS.SIDEBAR_WIDTH, String(width));
  } catch {
    // localStorage may be unavailable
  }
}
