/**
 * How the session pane groups sessions: by folder first, by date inside.
 *
 * A session belongs to one folder, the one it was started in (its
 * workspacePath; "" for no folder). Sessions with no folder sit at the top,
 * with no header: pinned first, then newest first, archived last. Each folder
 * is a group, the folder with the newest session first. Inside a folder the
 * sessions are grouped as Pinned, the date windows, then Archived.
 */

export type SessionBucket = 'Today' | 'Yesterday' | 'Last week' | 'Last month' | 'Older';

/** Date bucket for grouping the session list. Rolling windows measured in
 *  local calendar days (not raw milliseconds) so a session from six days
 *  ago stays in "Last week" for the whole day, regardless of time of day.
 *  ``now`` is injectable for tests. */
export function bucketFor(dateStr: string, now: Date = new Date()): SessionBucket {
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return 'Older';
  const sameDay = (a: Date, b: Date) =>
    a.getDate() === b.getDate() && a.getMonth() === b.getMonth() && a.getFullYear() === b.getFullYear();
  if (sameDay(d, now)) return 'Today';
  const yesterday = new Date(now);
  yesterday.setDate(yesterday.getDate() - 1);
  if (sameDay(d, yesterday)) return 'Yesterday';
  const startOfDay = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate());
  const days = Math.floor(
    (startOfDay(now).getTime() - startOfDay(d).getTime()) / 86400000,
  );
  if (days <= 7) return 'Last week';
  if (days <= 30) return 'Last month';
  return 'Older';
}

export type SessionGroup = SessionBucket | 'Pinned' | 'Archived';

/** Flags outrank dates: archived sessions live in their own trailing
 *  group regardless of age, pinned ones float above everything. */
export function bucketForSession(
  s: { date: string; pinned?: boolean; archived?: boolean },
  now?: Date,
): SessionGroup {
  if (s.archived) return 'Archived';
  if (s.pinned) return 'Pinned';
  return bucketFor(s.date, now);
}

export const BUCKET_ORDER: SessionGroup[] = [
  'Pinned', 'Today', 'Yesterday', 'Last week', 'Last month', 'Older', 'Archived',
];

export interface GroupableSession {
  id: string;
  date: string;
  workspacePath: string;
  folderMissing?: boolean;
  pinned: boolean;
  archived: boolean;
}

export interface FolderGroup<T extends GroupableSession> {
  /** The folder's full path. */
  path: string;
  /** The last part of the path, as the pane shows it. */
  name: string;
  /** The folder is no longer on disk. */
  missing: boolean;
  /** Sessions that are not archived. */
  count: number;
  /** The folder's sessions by group, in BUCKET_ORDER, empty groups left out. */
  buckets: { bucket: SessionGroup; rows: T[] }[];
}

export interface PaneGroups<T extends GroupableSession> {
  /** Sessions with no folder: pinned, then the rest newest first, then archived. */
  loose: T[];
  folders: FolderGroup<T>[];
}

export function folderName(path: string): string {
  const trimmed = path.replace(/\/+$/, '');
  return trimmed.split('/').pop() || trimmed || path;
}

const time = (s: { date: string }) => {
  const t = new Date(s.date).getTime();
  return isNaN(t) ? 0 : t;
};

/** Group ``sessions`` for the pane. ``hidden`` holds the folders the user
 *  removed from the list: they and their sessions are left out. The input
 *  order is kept inside each group (the store keeps it newest first). */
export function groupSessions<T extends GroupableSession>(
  sessions: T[],
  hidden: ReadonlySet<string>,
  now?: Date,
): PaneGroups<T> {
  const loose = sessions.filter((s) => !s.workspacePath);
  const byFolder = new Map<string, T[]>();
  for (const s of sessions) {
    if (!s.workspacePath || hidden.has(s.workspacePath)) continue;
    const rows = byFolder.get(s.workspacePath);
    if (rows) rows.push(s);
    else byFolder.set(s.workspacePath, [s]);
  }
  const folders = [...byFolder.entries()].map(([path, rows]) => ({
    path,
    name: folderName(path),
    missing: rows.some((r) => r.folderMissing),
    count: rows.filter((r) => !r.archived).length,
    newest: Math.max(...rows.map(time)),
    buckets: BUCKET_ORDER.map((bucket) => ({
      bucket,
      rows: rows.filter((r) => bucketForSession(r, now) === bucket),
    })).filter((g) => g.rows.length > 0),
  }));
  folders.sort((a, b) => b.newest - a.newest);
  return {
    loose: [
      ...loose.filter((s) => s.pinned && !s.archived),
      ...loose.filter((s) => !s.pinned && !s.archived),
      ...loose.filter((s) => s.archived),
    ],
    folders: folders.map(({ newest: _newest, ...f }) => f),
  };
}

/** The folders the pane can offer (New session, Move to): every folder that
 *  has a session and is not hidden, the newest first. */
export function knownFolders(
  sessions: GroupableSession[],
  hidden: ReadonlySet<string>,
): { path: string; name: string }[] {
  return groupSessions(sessions, hidden).folders
    .filter((f) => !f.missing)
    .map(({ path, name }) => ({ path, name }));
}
