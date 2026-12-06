/**
 * Where a compact_summary row goes in a chat: before the first row it does
 * not hold (a row it names as unread, or a row after the time its history
 * ended that is not an assistant row), else at the end. The same rule as the
 * server's place_compact_summary (server/infrastructure/sessions.py).
 */
import { describe, expect, it } from 'vitest';
import type { ChatMessage } from '@/types/chat';
import { compactSummaryIndex } from './compactSummaryPlace';

/** A client row time, `seconds` after 10:00:00 on 2026-12-06 (UTC). */
const at = (seconds: number) => new Date(Date.UTC(2026, 11, 6, 10, 0, seconds)).toISOString();

const row = (id: string, role: ChatMessage['role'], seconds: number): ChatMessage => ({
  id,
  role,
  content: '',
  timestamp: at(seconds),
});

// The server writes six fraction digits and an offset.
const SINCE = '2026-12-06T10:00:08.123456+00:00';

/** The row of /compact: it holds every row before its own time. */
const manual = (timestamp: string): ChatMessage => ({
  id: 'sum',
  role: 'compact_summary',
  content: 'Short.',
  timestamp,
});

/** A background summary: its own time is the time of its position, and
 *  `through` is when the history it holds ended. */
const background = (through: string, unread: string[] = []): ChatMessage => ({
  ...manual(at(40)),
  compactSummary: {
    note: '',
    messages: 2,
    before_chars: 400_000,
    after_chars: 2_000,
    background: true,
    through,
    unread,
  },
});

describe('compactSummaryIndex', () => {
  it('goes after the replies of the turn it summarizes', () => {
    const messages = [row('u1', 'user', 0), row('card', 'assistant', 9), row('a1', 'assistant', 10)];
    expect(compactSummaryIndex(messages, manual(SINCE))).toBe(3);
    expect(compactSummaryIndex(messages, background(SINCE))).toBe(3);
  });

  it('goes before the first later row that is not a reply', () => {
    const messages = [
      row('u1', 'user', 0),
      row('a1', 'assistant', 10),
      row('report', 'agent_report', 11),
      row('u2', 'user', 12),
    ];
    expect(compactSummaryIndex(messages, manual(SINCE))).toBe(2);
    // The row was stored 40 s in: its own time does not decide.
    expect(compactSummaryIndex(messages, background(SINCE))).toBe(2);
  });

  it('keeps rows from before its time above it', () => {
    const messages = [row('u1', 'user', 0), row('cron', 'cron_event', 5), row('a1', 'assistant', 10)];
    expect(compactSummaryIndex(messages, background(SINCE))).toBe(3);
  });

  it('goes before a row the turn did not read, however old the row is', () => {
    const messages = [
      row('u1', 'user', 0),
      row('seen', 'session_message', 3),
      row('late', 'session_message', 5),
      row('a1', 'assistant', 10),
    ];
    expect(compactSummaryIndex(messages, background(SINCE, ['late']))).toBe(2);
  });

  it('reads a time with no zone as UTC', () => {
    const messages = [row('u1', 'user', 0), row('u2', 'user', 9)];
    expect(compactSummaryIndex(messages, manual('2026-12-06T10:00:08.123456'))).toBe(1);
  });

  it('goes to the end when its time cannot be read', () => {
    const messages = [row('u1', 'user', 0), row('u2', 'user', 12)];
    expect(compactSummaryIndex(messages, manual('not a time'))).toBe(2);
  });
});
