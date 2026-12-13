/**
 * The two dates of a session row: Created (the session's createdAt) and Last
 * message (the newest user or assistant message). Only a message moves Last
 * message: a rename, a pin, a model change or opening the session does not.
 */

/** The timestamp of the newest user or assistant message ('' for none), as
 *  the message stores it. The server computes the same value for the list
 *  (server/infrastructure/sessions.py last_message_at). */
export function newestMessageAt(messages: readonly { role: string; timestamp?: string }[]): string {
  let newest = '';
  let newestTime = -Infinity;
  for (const m of messages) {
    if (m.role !== 'user' && m.role !== 'assistant') continue;
    const at = m.timestamp ?? '';
    const t = new Date(at).getTime();
    if (!at || isNaN(t)) continue;
    if (t > newestTime) {
      newest = at;
      newestTime = t;
    }
  }
  return newest;
}

/** A row date: "Today 4:43 PM", "Yesterday 9:00 AM", "Dec 9, 9:00 AM" in
 *  this year, "Dec 9, 2024" before it. '' for no date. ``now`` is
 *  injectable for tests. */
export function formatSessionTime(dateStr: string | undefined, now: Date = new Date()): string {
  if (!dateStr) return '';
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return '';
  const sameDay = (a: Date, b: Date) =>
    a.getDate() === b.getDate() && a.getMonth() === b.getMonth() && a.getFullYear() === b.getFullYear();
  const timeStr = d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  if (sameDay(d, now)) return `Today ${timeStr}`;
  const yesterday = new Date(now);
  yesterday.setDate(yesterday.getDate() - 1);
  if (sameDay(d, yesterday)) return `Yesterday ${timeStr}`;
  if (d.getFullYear() === now.getFullYear()) {
    return `${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}, ${timeStr}`;
  }
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

/** The short date at the end of a session row: the time for today,
 *  "Yesterday", "Dec 9" in this year, "Dec 9, 2024" before it. '' for no
 *  date. The full date is in the row's tooltip (formatSessionTime). */
export function formatSessionShortTime(dateStr: string | undefined, now: Date = new Date()): string {
  if (!dateStr) return '';
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return '';
  const sameDay = (a: Date, b: Date) =>
    a.getDate() === b.getDate() && a.getMonth() === b.getMonth() && a.getFullYear() === b.getFullYear();
  if (sameDay(d, now)) return d.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' });
  const yesterday = new Date(now);
  yesterday.setDate(yesterday.getDate() - 1);
  if (sameDay(d, yesterday)) return 'Yesterday';
  if (d.getFullYear() === now.getFullYear()) {
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  }
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}
