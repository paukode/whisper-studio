import { describe, expect, it } from 'vitest';
import type { TranscriptSegment } from '@/types/session';
import {
  findRanges,
  findSegmentMatches,
  maxTypos,
  osaDistance,
  parseQuery,
} from './transcriptSearch';

/** The highlighted substrings of `text` for `query`. */
const hits = (text: string, query: string): string[] =>
  findRanges(text, parseQuery(query)).map((r) => text.slice(r.start, r.end));

const seg = (id: string, text: string, extra: Partial<TranscriptSegment> = {}): TranscriptSegment => ({
  id,
  speaker: 'Speaker 1',
  text,
  timestamp: 0,
  edited: false,
  ...extra,
});

describe('parseQuery', () => {
  it('splits keywords and keeps quoted words together as one phrase', () => {
    expect(parseQuery('Budget "launch date" Q3')).toEqual([
      { words: ['launch', 'date'], phrase: true },
      { words: ['budget'], phrase: false },
      { words: ['q3'], phrase: false },
    ]);
  });

  it('runs an unclosed quote to the end and accepts curly quotes', () => {
    expect(parseQuery('"next step')).toEqual([{ words: ['next', 'step'], phrase: true }]);
    expect(parseQuery('“next step”')).toEqual([{ words: ['next', 'step'], phrase: true }]);
  });

  it('gives no terms for a query of only punctuation', () => {
    expect(parseQuery(' ?! "" ')).toEqual([]);
  });
});

describe('typo budget', () => {
  it('allows no typo below 4 letters, 1 for 4 to 7, 2 from 8', () => {
    expect([1, 3, 4, 7, 8, 12].map(maxTypos)).toEqual([0, 0, 1, 1, 2, 2]);
  });

  it('counts a swap of two neighbour letters as one edit', () => {
    expect(osaDistance('budgte', 'budget', 2)).toBe(1);
    expect(osaDistance('kitten', 'sitting', 5)).toBe(3);
    expect(osaDistance('abc', 'abcdef', 1)).toBe(2);
  });
});

describe('findRanges', () => {
  it('matches word starts, case and accent insensitive', () => {
    expect(hits('The Budget review', 'budg')).toEqual(['Budg']);
    expect(hits('Meet at the Café Zoë', 'cafe zoe')).toEqual(['Café', 'Zoë']);
  });

  it('does not match inside a word', () => {
    expect(hits('rebudget', 'budget')).toEqual([]);
  });

  it('tolerates one typo in a 4 to 7 letter keyword', () => {
    expect(hits('the budget is final', 'budgte')).toEqual(['budget']);
    expect(hits('the budget is final', 'bvdgxt')).toEqual([]);
  });

  it('tolerates two typos from 8 letters', () => {
    expect(hits('our kubernetes cluster', 'kubrnetis')).toEqual(['kubernetes']);
  });

  it('never matches a keyword under 4 letters with a typo', () => {
    expect(hits('the cat sat', 'cot')).toEqual([]);
    expect(hits('the cat sat', 'ca')).toEqual(['ca']);
  });

  it('matches a quoted phrase as whole words in order, across punctuation', () => {
    expect(hits('Set the launch, date soon', '"launch date"')).toEqual(['launch, date']);
    expect(hits('date of launch', '"launch date"')).toEqual([]);
    expect(hits('launching date', '"launch date"')).toEqual([]);
  });

  it('highlights every keyword hit and merges overlaps', () => {
    expect(hits('plan the plant', 'plan plant')).toEqual(['plan', 'plant']);
  });

  it('maps hits back to the original text when folding changes offsets', () => {
    // NFD input: "e" plus a combining accent folds to one letter.
    const text = 'Résumé ready';
    expect(hits(text, 'ready')).toEqual(['ready']);
    expect(hits(text, 'resume')).toEqual(['Résumé']);
  });
});

describe('findSegmentMatches', () => {
  const segments = [
    seg('a', 'We agreed on the budget.'),
    seg('b', 'Nothing to see here.'),
    seg('c', 'Bonjour', { translations: [{ chunkId: 1, text: 'Hello budget team' }] }),
    seg('d', 'Thanks', { speaker: 'Speaker 2' }),
  ];
  const names = { 'Speaker 2': 'Dana Budgetti' };

  it('matches any keyword in text, translation or speaker name, in transcript order', () => {
    const m = findSegmentMatches(segments, parseQuery('budget'), names);
    expect(m.ids).toEqual(['a', 'c', 'd']);
    expect(m.highlights.get('c')?.translation).toHaveLength(1);
    expect(m.highlights.get('d')?.speaker).toHaveLength(1);
  });

  it('matches a line with only one of several keywords', () => {
    expect(findSegmentMatches(segments, parseQuery('nothing agreed'), {}).ids).toEqual(['a', 'b']);
  });

  it('returns the same highlight object for an unchanged segment', () => {
    const terms = parseQuery('budget');
    const first = findSegmentMatches(segments, terms, names).highlights.get('a');
    const again = findSegmentMatches([...segments], parseQuery('budget'), names).highlights.get('a');
    expect(again).toBe(first);
  });
});
