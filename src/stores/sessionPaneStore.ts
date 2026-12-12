import { create } from 'zustand';
import { createJSONStorage, persist } from 'zustand/middleware';

/**
 * How the session pane orders its list, and the folders the user pinned.
 * Kept in localStorage like the folders removed from the list
 * (hiddenFoldersStore), so the choices hold across restarts.
 */

/** Last message: the newest user or assistant message. Created: when the
 *  session was made. Name: the title, or the folder's name. */
export type SessionSortKey = 'lastMessage' | 'created' | 'name';
/** desc: Newest first for a date, Z to A for Name. asc: Oldest first, A to Z. */
export type SortDirection = 'asc' | 'desc';

export const SORT_KEYS: readonly SessionSortKey[] = ['lastMessage', 'created', 'name'];

export const DEFAULT_DIRECTIONS: Readonly<Record<SessionSortKey, SortDirection>> = {
  lastMessage: 'desc',
  created: 'desc',
  name: 'asc',
};

interface SessionPaneState {
  sortKey: SessionSortKey;
  /** Each sort key remembers its own direction. */
  directions: Record<SessionSortKey, SortDirection>;
  /** Date group headers (Today, Yesterday, ...). Off: no date groups. */
  groupByDate: boolean;
  /** Pinned folders, by path. */
  pinnedFolders: string[];
  setSortKey: (key: SessionSortKey) => void;
  setDirection: (key: SessionSortKey, direction: SortDirection) => void;
  setGroupByDate: (on: boolean) => void;
  setFolderPinned: (path: string, pinned: boolean) => void;
}

const isKey = (v: unknown): v is SessionSortKey => SORT_KEYS.includes(v as SessionSortKey);
const isDirection = (v: unknown): v is SortDirection => v === 'asc' || v === 'desc';

/** Only well-formed stored values replace the defaults: a stale or edited
 *  entry never breaks the pane. */
function storedState(stored: unknown): Partial<SessionPaneState> {
  if (!stored || typeof stored !== 'object') return {};
  const s = stored as Record<string, unknown>;
  const out: Partial<SessionPaneState> = {};
  if (isKey(s.sortKey)) out.sortKey = s.sortKey;
  if (s.directions && typeof s.directions === 'object') {
    const d = s.directions as Record<string, unknown>;
    out.directions = { ...DEFAULT_DIRECTIONS };
    for (const key of SORT_KEYS) if (isDirection(d[key])) out.directions[key] = d[key];
  }
  if (typeof s.groupByDate === 'boolean') out.groupByDate = s.groupByDate;
  if (Array.isArray(s.pinnedFolders)) {
    out.pinnedFolders = s.pinnedFolders.filter((p): p is string => typeof p === 'string' && p !== '');
  }
  return out;
}

/** The sort the pane applies (components/layout/sessionSort SortPrefs). */
export function sortPrefsOf(s: Pick<SessionPaneState, 'sortKey' | 'directions' | 'groupByDate'>) {
  return { key: s.sortKey, direction: s.directions[s.sortKey], groupByDate: s.groupByDate };
}

export const useSessionPaneStore = create<SessionPaneState>()(persist((set) => ({
  sortKey: 'lastMessage',
  directions: { ...DEFAULT_DIRECTIONS },
  groupByDate: false,
  pinnedFolders: [],
  setSortKey: (sortKey) => set({ sortKey }),
  setDirection: (key, direction) => set((s) => ({ directions: { ...s.directions, [key]: direction } })),
  setGroupByDate: (groupByDate) => set({ groupByDate }),
  setFolderPinned: (path, pinned) => set((s) => {
    const has = s.pinnedFolders.includes(path);
    if (pinned === has) return s;
    return { pinnedFolders: pinned ? [...s.pinnedFolders, path] : s.pinnedFolders.filter((p) => p !== path) };
  }),
}), {
  name: 'whisper-session-pane',
  storage: createJSONStorage(() => localStorage),
  partialize: (s) => ({
    sortKey: s.sortKey,
    directions: s.directions,
    groupByDate: s.groupByDate,
    pinnedFolders: s.pinnedFolders,
  }),
  merge: (stored, current) => ({ ...current, ...storedState(stored) }),
}));
