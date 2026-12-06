/**
 * Where a compact_summary row goes in a chat. Its timestamp is when the
 * history it summarizes ended (for a background summary: the start of the
 * turn's last model call, server/chat/turn_end_compaction.py). It goes
 * before the first row after that time that is not an assistant row (the
 * summarized turn's reply is an assistant row, written when its stream
 * ended), else at the end. A message or a report that came after the
 * summarized history stays after the summary: the summary stands in for
 * every row above it (chatStream/history.ts), so a row above it that it
 * does not hold would be lost to the model. Same rule as the server's
 * place_compact_summary (server/infrastructure/sessions.py).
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

/** The index at which a compact_summary row with `timestamp` goes. */
export function compactSummaryIndex(messages: ChatMessage[], timestamp: string): number {
  const at = timeOf(timestamp);
  if (Number.isNaN(at)) return messages.length;
  const i = messages.findIndex((m) => m.role !== 'assistant' && timeOf(m.timestamp) > at);
  return i < 0 ? messages.length : i;
}
