/**
 * A turn export lists the question cards the turn asked: the userQuestions
 * list the stream writes, and the singular userQuestion of older rows.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/utils/downloadFile', () => ({ downloadFile: vi.fn() }));

import { exportTurn } from './messageActions';
import { questionsOf } from '@/utils/questionsOf';
import { downloadFile } from '@/utils/downloadFile';
import type { ChatMessage } from '@/types/chat';

afterEach(() => vi.clearAllMocks());

const row = (extra: Partial<ChatMessage>): ChatMessage => ({
  role: 'assistant',
  content: 'Picking a store.',
  timestamp: '2026-11-02T08:00:00Z',
  ...extra,
});

describe('question cards in exports', () => {
  it('exports every question of a userQuestions row', () => {
    exportTurn([row({
      userQuestions: [
        { question: 'Which DB?', options: ['A', 'B'], toolUseId: 'tu_1' },
        { question: 'Which region?', options: ['us-east-1'], toolUseId: 'tu_2' },
      ],
    })]);
    const md = vi.mocked(downloadFile).mock.calls[0][0] as string;
    expect(md).toContain('## User Questions');
    expect(md).toContain('**Q:** Which DB?\n**Options:** A, B');
    expect(md).toContain('**Q:** Which region?\n**Options:** us-east-1');
  });

  it('reads the singular field of an older row', () => {
    const q = { question: 'Which DB?', options: ['A'], toolUseId: 'tu_1' };
    expect(questionsOf(row({ userQuestion: q }))).toEqual([q]);
    expect(questionsOf(row({}))).toEqual([]);
  });
});

describe('the token line of a turn export', () => {
  const exported = () => vi.mocked(downloadFile).mock.calls[0][0] as string;

  it('writes new input, cached input and output apart', () => {
    exportTurn([
      row({ _usage: { input_tokens: 1000, output_tokens: 10, cache_read_tokens: 600, cache_write_tokens: 0 } }),
      row({ _usage: { input_tokens: 3000, output_tokens: 30, cache_read_tokens: 2900, cache_write_tokens: 0 } }),
    ]);
    expect(exported()).toContain('*Tokens: 500 new in / 3,500 cached in / 40 out*');
  });

  it('writes the whole prompt as one number for rows saved without the cached part', () => {
    exportTurn([row({ _usage: { input_tokens: 4000, output_tokens: 40 } })]);
    expect(exported()).toContain('*Tokens: 4,000 in / 40 out*');
  });
});
