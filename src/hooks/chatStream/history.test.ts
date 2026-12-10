import { describe, expect, it } from 'vitest';
import { buildHistoryPayload } from './history';
import { compactSummaryIndex } from '@/utils/compactSummaryPlace';
import type { AgentReportPayload, ChatMessage } from '@/types/chat';

const msg = (over: Partial<ChatMessage>): ChatMessage => ({
  role: 'user',
  content: 'hello',
  timestamp: '2026-01-01T00:00:00Z',
  ...over,
});

describe('buildHistoryPayload', () => {
  it('carries per-message attachment ids and names so the backend can re-inject files', () => {
    const rows = buildHistoryPayload(
      [
        msg({ content: 'read this', attachmentIds: ['a1'], attachmentNames: ['spec.md'] }),
        msg({ role: 'assistant', content: 'done' }),
        msg({ content: 'follow-up (just sent, excluded)' }),
      ],
      false,
    );
    expect(rows).toEqual([
      { role: 'user', content: 'read this', attachmentIds: ['a1'], attachmentNames: ['spec.md'] },
      { role: 'assistant', content: 'done' },
    ]);
  });

  it('omits attachment keys for messages without them', () => {
    const rows = buildHistoryPayload([msg({}), msg({ role: 'assistant', content: 'r' }), msg({})], false);
    expect(rows[0]).toEqual({ role: 'user', content: 'hello' });
    expect('attachmentIds' in rows[0]).toBe(false);
  });

  it('filters UI-only roles and keeps the full list on continuations', () => {
    const rows = buildHistoryPayload(
      [
        msg({}),
        { role: 'cron_event', content: 'fired', timestamp: 't' } as unknown as ChatMessage,
        msg({ role: 'assistant', content: 'r' }),
      ],
      true,
    );
    expect(rows).toHaveLength(2);
    expect(rows.some(r => r.role === 'cron_event')).toBe(false);
  });

  it('ships agent reports, wake answers and session messages for the server to relabel', () => {
    const report: AgentReportPayload = {
      team_id: 't1',
      team_name: 'research',
      agents: [{ name: 'a', agent_type: 'general', task: 'look', result: 'FINDINGS', status: 'completed' }],
    };
    const answer = { text: 'The reports say it is a payments firm.' };
    const note = { from_session_id: 's2', from_title: 'Other', content: 'hi', timestamp: 't' };
    const rows = buildHistoryPayload(
      [
        msg({}),
        msg({ role: 'assistant', content: 'researching' }),
        msg({ role: 'agent_report', content: '', agentReport: report }),
        msg({ role: 'agent_answer', content: '', agentAnswer: answer }),
        msg({ role: 'session_message', content: '', sessionMessage: note }),
        msg({ content: 'any news? (just sent, excluded)' }),
      ],
      false,
    );
    expect(rows.map(r => r.role)).toEqual([
      'user',
      'assistant',
      'agent_report',
      'agent_answer',
      'session_message',
    ]);
    expect(rows[2].agentReport).toEqual(report);
    expect(rows[3].agentAnswer).toEqual(answer);
    expect(rows[4].sessionMessage).toEqual(note);
  });

  it('never lets backend rows push the conversation out of the window', () => {
    const conversation = Array.from({ length: 40 }, (_, i) =>
      msg({ role: i % 2 ? 'assistant' : 'user', content: `m${i}` }),
    );
    const reports = Array.from({ length: 10 }, () =>
      msg({ role: 'agent_report', content: '', agentReport: { team_id: 't', team_name: 'x', agents: [] } }),
    );
    const rows = buildHistoryPayload([...conversation.slice(0, 20), ...reports, ...conversation.slice(20)], true);
    expect(rows.filter(r => r.role === 'user' || r.role === 'assistant')).toHaveLength(40);
    expect(rows.filter(r => r.role === 'agent_report')).toHaveLength(10);
    expect(rows[0].content).toBe('m0');
  });

  it('ships question cards with what was asked and the answer, so the model does not ask again', () => {
    const rows = buildHistoryPayload(
      [
        msg({ content: 'ask me' }),
        msg({
          role: 'assistant',
          content: '',
          userQuestions: [
            { question: 'Which color?', options: ['Blue', 'Green'], toolUseId: 't1', answered: true, answer: 'Green' },
            { question: 'Which size?', options: [], toolUseId: 't2' },
          ],
        }),
        msg({ role: 'assistant', content: 'one card', userQuestion: { question: 'Why?', options: ['A'], toolUseId: 't3' } }),
        msg({ content: 'just sent' }),
      ],
      false,
    );
    expect(rows[1]).toEqual({
      role: 'assistant',
      content: '',
      userQuestions: [
        { question: 'Which color?', options: ['Blue', 'Green'], answered: true, answer: 'Green' },
        { question: 'Which size?', options: [], answered: false },
      ],
    });
    expect(rows[2]).toMatchObject({ userQuestions: [{ question: 'Why?', options: ['A'], answered: false }] });
    expect('toolUseId' in (rows[1].userQuestions as Array<Record<string, unknown>>)[0]).toBe(false);
  });

  it('ships no message for an assistant row that has no text and no question card', () => {
    const rows = buildHistoryPayload(
      [
        msg({ content: 'fix the build' }),
        msg({ role: 'assistant', content: '' }),
        msg({ role: 'assistant', content: '  \n' }),
        msg({ role: 'assistant', content: 'Fixed.' }),
        msg({ content: 'just sent' }),
      ],
      false,
    );
    expect(rows).toEqual([
      { role: 'user', content: 'fix the build' },
      { role: 'assistant', content: 'Fixed.' },
    ]);
  });

  it('does not count empty assistant rows in the 40 rows that travel', () => {
    const turn = (i: number): ChatMessage[] => [
      msg({ content: `q${i}` }),
      msg({ role: 'assistant', content: '' }),
      msg({ role: 'assistant', content: `a${i}` }),
    ];
    const all = [...Array.from({ length: 30 }, (_, i) => turn(i)).flat(), msg({ content: 'just sent' })];
    const rows = buildHistoryPayload(all, false);
    expect(rows).toHaveLength(40);
    expect(rows.every((r) => String(r.content).trim() !== '')).toBe(true);
    expect(rows[0].content).toBe('q10');
  });

  it('caps to the last 40 rows', () => {
    const many = Array.from({ length: 50 }, (_, i) => msg({ content: `m${i}` }));
    const rows = buildHistoryPayload(many, true);
    expect(rows).toHaveLength(40);
    expect(rows[0].content).toBe('m10');
  });

  it('ships a finished background command as a model row', () => {
    const report = { task_id: 't1', command: 'make', status: 'completed' };
    const rows = buildHistoryPayload(
      [
        msg({}),
        msg({ role: 'assistant', content: 'running' }),
        msg({ role: 'task_report', content: '', taskReport: report }),
        msg({ content: 'just sent' }),
      ],
      false,
    );
    expect(rows[rows.length - 1]).toEqual({ role: 'task_report', content: '', taskReport: report });
  });

  it('starts at the last /compact summary and always keeps it inside the window', () => {
    const turns = (n: number, tag: string) => Array.from({ length: n }, (_, i) =>
      msg({ role: i % 2 ? 'assistant' : 'user', content: `${tag} ${i}` }));
    const summary = msg({ role: 'compact_summary', content: 'summary' });
    const all = [...turns(6, 'old'), summary, ...turns(50, 'new'), msg({ content: 'just sent' })];

    const rows = buildHistoryPayload(all, false);
    expect(rows[0]).toEqual({ role: 'compact_summary', content: 'summary' });
    expect(rows.some((r) => String(r.content).startsWith('old'))).toBe(false);
    expect(rows.filter((r) => r.role === 'user' || r.role === 'assistant')).toHaveLength(40);

    const everything = buildHistoryPayload(all, false, true);
    expect(everything).toHaveLength(51); // the summary and every row after it
  });

  it('ships a message the summarized turn did not read one time, after the summary', () => {
    const at = (seconds: number) => new Date(Date.UTC(2026, 11, 6, 10, 0, seconds)).toISOString();
    const late = msg({
      id: 'late',
      role: 'session_message',
      content: 'the port is 8123',
      timestamp: at(5),
      sessionMessage: { from_session_id: 'sess-other', from_title: 'Other chat', content: 'the port is 8123', timestamp: at(5) },
    });
    const chat = [
      msg({ id: 'u1', content: 'build it', timestamp: at(0) }),
      late,
      msg({ id: 'a1', role: 'assistant', content: 'built', timestamp: at(10) }),
    ];
    // The summary of that turn: the turn's last call started at 8 s, and the
    // turn did not get the message from its inbox.
    const summary = msg({
      id: 'sum',
      role: 'compact_summary',
      content: 'Short.',
      timestamp: at(40),
      compactSummary: {
        note: '', messages: 2, before_chars: 400_000, after_chars: 2_000, background: true,
        through: at(8), unread: ['late'],
      },
    });
    const index = compactSummaryIndex(chat, summary);
    const placed = [...chat.slice(0, index), summary, ...chat.slice(index)];
    const rows = buildHistoryPayload([...placed, msg({ id: 'u2', content: 'next', timestamp: at(50) })], false);
    expect(rows.map((r) => r.role)).toEqual(['compact_summary', 'session_message', 'assistant']);
    expect(rows.filter((r) => r.content === 'the port is 8123')).toHaveLength(1);
  });

  it('ships an unread message one time and not a result the turn read after it', () => {
    const at = (seconds: number) => new Date(Date.UTC(2026, 11, 6, 10, 0, seconds)).toISOString();
    const late = msg({
      id: 'late',
      role: 'session_message',
      content: 'the port is 8123',
      timestamp: at(4),
      sessionMessage: { from_session_id: 'sess-other', from_title: 'Other chat', content: 'the port is 8123', timestamp: at(4) },
    });
    // A result the turn took from its inbox, after the message it did not read.
    const taken = msg({
      id: 'taken',
      role: 'task_report',
      content: '',
      timestamp: at(5),
      taskReport: { task_id: 'task-taken', command: 'make all', status: 'completed', exit_code: 0, output_tail: 'output of task-taken', timestamp: at(5) },
    });
    const chat = [
      msg({ id: 'u1', content: 'build it', timestamp: at(0) }),
      late,
      taken,
      msg({ id: 'a1', role: 'assistant', content: 'built', timestamp: at(10) }),
    ];
    // The stored row as the server makes it (sessions.py _held_rows): it goes
    // before the unread message and names the rows below it that it holds.
    const summary = msg({
      id: 'sum',
      role: 'compact_summary',
      content: 'Short.',
      timestamp: at(40),
      compactSummary: {
        note: '', messages: 2, before_chars: 400_000, after_chars: 2_000, background: true,
        through: at(8), unread: ['late'], held: ['taken', 'a1'],
      },
    });
    const index = compactSummaryIndex(chat, summary);
    const placed = [...chat.slice(0, index), summary, ...chat.slice(index)];
    expect(placed.map((m) => m.id)).toEqual(['u1', 'sum', 'late', 'taken', 'a1']);

    const next = msg({ id: 'u2', content: 'next', timestamp: at(50) });
    const rows = buildHistoryPayload([...placed, next], false);
    expect(rows.map((r) => r.id)).toEqual(['sum', 'late']);
    expect(rows.filter((r) => r.id === 'late')).toHaveLength(1);
    expect(rows.some((r) => r.id === 'taken')).toBe(false);

    // Newer rows after the summarized turn travel as usual.
    const later = [msg({ id: 'u2', content: 'next', timestamp: at(50) }), msg({ id: 'a2', role: 'assistant', content: 'ok', timestamp: at(55) })];
    const after = buildHistoryPayload([...placed, ...later, msg({ content: 'just sent', timestamp: at(60) })], false);
    expect(after.map((r) => r.id)).toEqual(['sum', 'late', 'u2', 'a2']);
  });

  it('keeps a row the summary names as unread when more than 40 newer rows follow', () => {
    const unreadRow = msg({
      id: 'late',
      role: 'session_message',
      content: 'the port is 8123',
      sessionMessage: { from_session_id: 'sess-other', from_title: 'Other chat', content: 'the port is 8123', timestamp: 't' },
    });
    // A message the summarized turn read (it is not in `unread`): the cap
    // drops it like every other old row.
    const readRow = msg({
      id: 'read',
      role: 'session_message',
      content: 'use tabs',
      sessionMessage: { from_session_id: 'sess-other', from_title: 'Other chat', content: 'use tabs', timestamp: 't' },
    });
    const summary = msg({
      id: 'sum',
      role: 'compact_summary',
      content: 'Short.',
      compactSummary: { note: '', messages: 2, before_chars: 9, after_chars: 1, background: true, unread: ['late'] },
    });
    const newer = Array.from({ length: 44 }, (_, i) =>
      msg({ id: `n${i}`, role: i % 2 ? 'assistant' : 'user', content: `new ${i}` }));
    const all = [summary, unreadRow, readRow, ...newer, msg({ id: 'now', content: 'just sent' })];

    const rows = buildHistoryPayload(all, false);
    expect(rows.slice(0, 2).map((r) => r.id)).toEqual(['sum', 'late']);
    expect(rows.filter((r) => r.id === 'late')).toHaveLength(1);
    expect(rows.some((r) => r.id === 'read')).toBe(false);
    expect(rows.filter((r) => r.role === 'user' || r.role === 'assistant')).toHaveLength(40);

    // Inside the window it travels at its own place, one time.
    const short = buildHistoryPayload([summary, unreadRow, ...newer.slice(0, 4), msg({ content: 'just sent' })], false);
    expect(short.map((r) => r.id)).toEqual(['sum', 'late', 'n0', 'n1', 'n2', 'n3']);
  });

  it('ships the id of each row, so the server knows which rows the model got', () => {
    const rows = buildHistoryPayload(
      [msg({ id: 'u1' }), msg({ id: 'a1', role: 'assistant', content: 'r' }), msg({ id: 'u2' })],
      false,
    );
    expect(rows.map((r) => r.id)).toEqual(['u1', 'a1']);
  });
});
