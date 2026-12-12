/**
 * The date windows of the session pane and the folders it offers. How the
 * pane orders and groups its list is in sessionSort.ts.
 *
 * A session belongs to one folder, the one it was started in (its
 * workspacePath; "" for no folder).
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

/** A group header of the pane: Pinned, a date window, or Archived. */
export type SessionGroup = SessionBucket | 'Pinned' | 'Archived';

/** The date windows, newest first. */
export const DATE_BUCKETS: SessionBucket[] = ['Today', 'Yesterday', 'Last week', 'Last month', 'Older'];

export interface GroupableSession {
  id: string;
  date: string;
  workspacePath: string;
  folderMissing?: boolean;
  pinned: boolean;
  archived: boolean;
}

export function folderName(path: string): string {
  const trimmed = path.replace(/\/+$/, '');
  return trimmed.split('/').pop() || trimmed || path;
}

const time = (s: { date: string }) => {
  const t = new Date(s.date).getTime();
  return isNaN(t) ? 0 : t;
};

/** The folders the pane can offer (New session, Move to): every folder that
 *  has a session, is not hidden and is on disk, the most recently edited
 *  first. */
export function knownFolders(
  sessions: GroupableSession[],
  hidden: ReadonlySet<string>,
): { path: string; name: string }[] {
  const newest = new Map<string, number>();
  const missing = new Set<string>();
  for (const s of sessions) {
    if (!s.workspacePath || hidden.has(s.workspacePath)) continue;
    newest.set(s.workspacePath, Math.max(newest.get(s.workspacePath) ?? 0, time(s)));
    if (s.folderMissing) missing.add(s.workspacePath);
  }
  return [...newest.entries()]
    .filter(([path]) => !missing.has(path))
    .sort((a, b) => b[1] - a[1])
    .map(([path]) => ({ path, name: folderName(path) }));
}
