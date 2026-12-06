/**
 * Where a compact_summary row goes in a chat: before the first row after its
 * time that is not an assistant row, else at the end. The same rule as the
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

describe('compactSummaryIndex', () => {
  it('goes after the replies of the turn it summarizes', () => {
    const messages = [row('u1', 'user', 0), row('card', 'assistant', 9), row('a1', 'assistant', 10)];
    expect(compactSummaryIndex(messages, SINCE)).toBe(3);
  });

  it('goes before the first later row that is not a reply', () => {
    const messages = [
      row('u1', 'user', 0),
      row('a1', 'assistant', 10),
      row('report', 'agent_report', 11),
      row('u2', 'user', 12),
    ];
    expect(compactSummaryIndex(messages, SINCE)).toBe(2);
  });

  it('keeps rows from before its time above it', () => {
    const messages = [row('u1', 'user', 0), row('cron', 'cron_event', 5), row('a1', 'assistant', 10)];
    expect(compactSummaryIndex(messages, SINCE)).toBe(3);
  });

  it('reads a time with no zone as UTC', () => {
    const messages = [row('u1', 'user', 0), row('u2', 'user', 9)];
    expect(compactSummaryIndex(messages, '2026-12-06T10:00:08.123456')).toBe(1);
  });

  it('goes to the end when its time cannot be read', () => {
    const messages = [row('u1', 'user', 0), row('u2', 'user', 12)];
    expect(compactSummaryIndex(messages, 'not a time')).toBe(2);
  });
});
