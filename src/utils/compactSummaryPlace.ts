/**
 * Where a compact_summary row goes in a chat: before the first row it does
 * not hold. The summary stands in for every row above it
 * (chatStream/history.ts), so a row above it that it does not hold would be
 * lost to the model.
 *
 * A background summary (server/chat/turn_end_compaction.py) says what it
 * holds in its compactSummary: `through` is the start of the turn's last
 * model call, and `unread` names the earlier rows the turn did not read (a
 * message or a report that came while it ran). The row of /compact holds
 * every row before its own timestamp.
 *
 * The row goes before the first row that it names as unread, or that came
 * after that time and is not an assistant row (the summarized turn's reply
 * is an assistant row, written when its stream ended). Else it goes at the
 * end. Same rule as the server's place_compact_summary
 * (server/infrastructure/sessions.py).
 */
import type { ChatMessage } from '@/types/chat';

/** Milliseconds since the epoch, or NaN. A Python timestamp can carry six
 *  fraction digits and no zone (UTC is meant); both are made plain here. */
function timeOf(value: string | undefined): number {
  if (!value) return Number.NaN;
  let text = value.replace(/(\.\d{3})\d+/, '$1');
  if (!/(Z|[+-]\d{2}:?\d{2})$/.test(text)) text += 'Z';
  return Date.parse(text);
}

/** The index at which the compact_summary row `row` goes. */
export function compactSummaryIndex(messages: ChatMessage[], row: ChatMessage): number {
  const through = timeOf(row.compactSummary?.through ?? row.timestamp);
  const unread = new Set(row.compactSummary?.unread ?? []);
  const i = messages.findIndex(
    (m) =>
      (m.id !== undefined && unread.has(m.id)) ||
      (m.role !== 'assistant' && timeOf(m.timestamp) > through),
  );
  return i < 0 ? messages.length : i;
}
