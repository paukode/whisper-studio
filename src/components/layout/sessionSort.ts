/**
 * How the session pane orders and groups its list (the sort menu next to
 * the "Conversations" heading).
 *
 * The top level is one list: sessions with no folder and folders, mixed and
 * sorted by the chosen key. A folder's key is its name for Name; for a date
 * key it is the newest (Newest first) or the oldest (Oldest first) value of
 * that date among its sessions. Inside a folder the sessions follow the same
 * sort. Pinned sessions and pinned folders come first; a pinned session in a
 * folder comes first in that folder. Archived sessions come last.
 *
 * Group by date off: no date headers. On: date headers by the chosen date
 * (Last message for the Name sort), at the top level (a folder sits in the
 * group of its own key date) and inside each folder.
 */
import { stripMarkdownTitle } from '@/utils/stripMarkdownTitle';
import type { SessionSortKey, SortDirection } from '@/stores/sessionPaneStore';
import {
  DATE_BUCKETS,
  bucketFor,
  folderName,
  type GroupableSession,
  type SessionBucket,
  type SessionGroup,
} from './sessionGroups';

export interface SortableSession extends GroupableSession {
  title: string;
  createdAt?: string;
  lastMessageAt?: string;
}

export interface SortPrefs {
  key: SessionSortKey;
  direction: SortDirection;
  groupByDate: boolean;
}

/** A run of rows, with a header when ``label`` is set. */
export interface RowGroup<T> {
  label: SessionGroup | null;
  rows: T[];
}

export interface PaneFolder<T> {
  path: string;
  name: string;
  /** The folder is no longer on disk. */
  missing: boolean;
  pinned: boolean;
  /** Sessions that are not archived. */
  count: number;
  groups: RowGroup<T>[];
}

export type PaneEntry<T> =
  | { kind: 'session'; session: T }
  | { kind: 'folder'; folder: PaneFolder<T> };

/** A part of the top level, with a header when ``label`` is set. */
export interface PaneSection<T> {
  label: SessionGroup | null;
  entries: PaneEntry<T>[];
}

export interface ArrangeOptions {
  /** Folders removed from the list: they and their sessions are left out. */
  hidden: ReadonlySet<string>;
  pinnedFolders: ReadonlySet<string>;
  prefs: SortPrefs;
  now?: Date;
}

/** The date a sort or a group uses: Name groups by Last message. */
type DateKey = 'lastMessage' | 'created';
const dateKeyOf = (key: SessionSortKey): DateKey => (key === 'created' ? 'created' : 'lastMessage');

const ms = (value: string | undefined): number | null => {
  if (!value) return null;
  const t = new Date(value).getTime();
  return isNaN(t) ? null : t;
};

/** A session's time for ``key``. A session with no message sorts by when it
 *  was made for Last message. */
export function sessionTime(s: SortableSession, key: DateKey): number {
  const created = ms(s.createdAt) ?? ms(s.date) ?? 0;
  return key === 'created' ? created : ms(s.lastMessageAt) ?? created;
}

const collator = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });

/** What an entry sorts on. */
interface Keyed {
  name: string;
  time: number;
  id: string;
}

function compare(a: Keyed, b: Keyed, prefs: SortPrefs): number {
  const sign = prefs.direction === 'asc' ? 1 : -1;
  if (prefs.key === 'name') {
    return sign * collator.compare(a.name, b.name) || b.time - a.time || a.id.localeCompare(b.id);
  }
  return sign * (a.time - b.time) || collator.compare(a.name, b.name) || a.id.localeCompare(b.id);
}

const keyedSession = (s: SortableSession, prefs: SortPrefs): Keyed => ({
  name: stripMarkdownTitle(s.title),
  time: sessionTime(s, dateKeyOf(prefs.key)),
  id: s.id,
});

function sortRows<T extends SortableSession>(rows: T[], prefs: SortPrefs): T[] {
  return rows
    .map((row) => ({ row, keyed: keyedSession(row, prefs) }))
    .sort((a, b) => compare(a.keyed, b.keyed, prefs))
    .map(({ row }) => row);
}

/** The date windows in the order of the sort: oldest first for a date
 *  sorted Oldest first, else newest first. */
function bucketOrder(prefs: SortPrefs): SessionBucket[] {
  return prefs.key !== 'name' && prefs.direction === 'asc' ? [...DATE_BUCKETS].reverse() : DATE_BUCKETS;
}

const bucketOfTime = (time: number, now?: Date): SessionBucket =>
  bucketFor(new Date(time).toISOString(), now);

/** Split sorted items into the date windows, in the order of the sort. */
function byBucket<I>(items: I[], timeOf: (item: I) => number, prefs: SortPrefs, now?: Date) {
  return bucketOrder(prefs)
    .map((bucket) => ({ bucket, items: items.filter((i) => bucketOfTime(timeOf(i), now) === bucket) }))
    .filter((g) => g.items.length > 0);
}

function folderGroups<T extends SortableSession>(rows: T[], prefs: SortPrefs, now?: Date): RowGroup<T>[] {
  const pinned = sortRows(rows.filter((r) => r.pinned && !r.archived), prefs);
  const rest = sortRows(rows.filter((r) => !r.pinned && !r.archived), prefs);
  const archived = sortRows(rows.filter((r) => r.archived), prefs);
  const groups: RowGroup<T>[] = [];
  if (prefs.groupByDate) {
    if (pinned.length) groups.push({ label: 'Pinned', rows: pinned });
    const dateKey = dateKeyOf(prefs.key);
    for (const g of byBucket(rest, (r) => sessionTime(r, dateKey), prefs, now)) {
      groups.push({ label: g.bucket, rows: g.items });
    }
  } else if (pinned.length || rest.length) {
    groups.push({ label: null, rows: [...pinned, ...rest] });
  }
  if (archived.length) groups.push({ label: 'Archived', rows: archived });
  return groups;
}

/** A folder's time for ``prefs``: the newest value of the date among all
 *  its sessions (archived ones too), or the oldest for a date sorted Oldest
 *  first. */
function folderTime(rows: SortableSession[], prefs: SortPrefs): number {
  const times = rows.map((r) => sessionTime(r, dateKeyOf(prefs.key)));
  return prefs.key !== 'name' && prefs.direction === 'asc' ? Math.min(...times) : Math.max(...times);
}

/** Arrange ``sessions`` for the pane: the top level as sections, each entry a
 *  session with no folder or a folder with its own groups. */
export function arrangeSessions<T extends SortableSession>(
  sessions: T[],
  { hidden, pinnedFolders, prefs, now }: ArrangeOptions,
): PaneSection<T>[] {
  type Item = { entry: PaneEntry<T>; keyed: Keyed; pinned: boolean };
  const byFolder = new Map<string, T[]>();
  const items: Item[] = [];
  const archivedLoose: T[] = [];
  for (const s of sessions) {
    if (!s.workspacePath) {
      if (s.archived) archivedLoose.push(s);
      else items.push({ entry: { kind: 'session', session: s }, keyed: keyedSession(s, prefs), pinned: s.pinned });
      continue;
    }
    if (hidden.has(s.workspacePath)) continue;
    const rows = byFolder.get(s.workspacePath);
    if (rows) rows.push(s);
    else byFolder.set(s.workspacePath, [s]);
  }
  for (const [path, rows] of byFolder) {
    const name = folderName(path);
    const pinned = pinnedFolders.has(path);
    const folder: PaneFolder<T> = {
      path,
      name,
      missing: rows.some((r) => r.folderMissing),
      pinned,
      count: rows.filter((r) => !r.archived).length,
      groups: folderGroups(rows, prefs, now),
    };
    items.push({ entry: { kind: 'folder', folder }, keyed: { name, time: folderTime(rows, prefs), id: path }, pinned });
  }
  items.sort((a, b) => compare(a.keyed, b.keyed, prefs));
  const pinned = items.filter((i) => i.pinned).map((i) => i.entry);
  const rest = items.filter((i) => !i.pinned);
  const archived = sortRows(archivedLoose, prefs).map((session): PaneEntry<T> => ({ kind: 'session', session }));

  const sections: PaneSection<T>[] = [];
  if (prefs.groupByDate) {
    if (pinned.length) sections.push({ label: 'Pinned', entries: pinned });
    for (const g of byBucket(rest, (i) => i.keyed.time, prefs, now)) {
      sections.push({ label: g.bucket, entries: g.items.map((i) => i.entry) });
    }
    if (archived.length) sections.push({ label: 'Archived', entries: archived });
  } else {
    for (const entries of [pinned, rest.map((i) => i.entry), archived]) {
      if (entries.length) sections.push({ label: null, entries });
    }
  }
  return sections;
}

/** The collapse key of a top-level section, of a folder, and of a group in
 *  a folder (uiStore.sessionGroupsCollapsed). */
export const sectionKey = (label: SessionGroup) => `top\u0000${label}`;
export const folderKey = (path: string) => `folder:${path}`;
export const folderGroupKey = (path: string, label: SessionGroup) => `${path}\u0000${label}`;

/** Whether a header is collapsed: as the user left it, else only Archived. */
export function isCollapsed(state: Record<string, boolean>, key: string, label: SessionGroup): boolean {
  return state[key] ?? label === 'Archived';
}

/** The collapse keys that can hide session ``id`` (its top-level section,
 *  its folder, its group in the folder), each with its default state. */
export function keysAbove<T extends SortableSession>(
  sections: PaneSection<T>[],
  id: string,
): { key: string; collapsedByDefault: boolean }[] {
  const header = (key: string, label: SessionGroup) => ({ key, collapsedByDefault: label === 'Archived' });
  for (const section of sections) {
    const top = section.label ? [header(sectionKey(section.label), section.label)] : [];
    for (const entry of section.entries) {
      if (entry.kind === 'session') {
        if (entry.session.id === id) return top;
        continue;
      }
      const { folder } = entry;
      const group = folder.groups.find((g) => g.rows.some((r) => r.id === id));
      if (!group) continue;
      const keys = [...top, { key: folderKey(folder.path), collapsedByDefault: false }];
      if (group.label) keys.push(header(folderGroupKey(folder.path, group.label), group.label));
      return keys;
    }
  }
  return [];
}
