/**
 * Keyword search for the transcript panel's search bar.
 *
 * Matching rules (the search bar's tooltip states the same rules):
 *  - Case and accent insensitive: "cafe" finds "Café".
 *  - A keyword matches the START of a word: "budg" finds "budget".
 *  - Typos: a keyword of 4 to 7 letters can differ from a whole word by 1
 *    edit, a keyword of 8 or more letters by 2 edits. An edit is one letter
 *    changed, added or removed, or two neighbour letters swapped. Keywords of
 *    1 to 3 letters never match with a typo.
 *  - "Quoted words" match as one exact phrase: the same whole words, in order.
 *  - A segment matches when ANY keyword or phrase matches its text, its
 *    translation line, or its speaker name.
 *
 * Results are cached per segment object. The transcript store keeps the same
 * object for a segment that did not change, so during a live recording only
 * the new or changed segments are searched again, and the memoized rows of
 * the others keep the same props.
 */
import type { TranscriptSegment } from '@/types/session';

export interface SearchTerm {
  /** Folded words: one for a keyword, one or more for a quoted phrase. */
  words: string[];
  phrase: boolean;
}

/** A highlighted span, as offsets into the ORIGINAL (not folded) string. */
export interface HitRange {
  start: number;
  end: number;
}

export interface SegmentHighlights {
  text: HitRange[];
  translation: HitRange[];
  speaker: HitRange[];
}

export interface TranscriptMatches {
  /** Matching segment ids, in transcript order. */
  ids: string[];
  highlights: Map<string, SegmentHighlights>;
}

const WORD_RE = /[\p{L}\p{N}]+(?:'[\p{L}\p{N}]+)*/gu;
const MARK_RE = /\p{M}/gu;
const CURLY_APOSTROPHE_RE = /[‘’]/g;
const CURLY_QUOTE_RE = /[“”„]/g;
const ASCII_RE = /^[\x00-\x7f]*$/;

/** Typo budget for a keyword of `length` folded letters. */
export function maxTypos(length: number): number {
  if (length >= 8) return 2;
  if (length >= 4) return 1;
  return 0;
}

/**
 * Optimal string alignment distance (Levenshtein plus swapped neighbours),
 * bounded: any result above `max` is returned as `max + 1`, and the loop
 * stops as soon as no alignment can stay within `max`.
 */
export function osaDistance(a: string, b: string, max: number): number {
  const la = a.length;
  const lb = b.length;
  if (Math.abs(la - lb) > max) return max + 1;
  let before = new Array<number>(lb + 1).fill(0);
  let prev = Array.from({ length: lb + 1 }, (_, j) => j);
  let cur = new Array<number>(lb + 1).fill(0);
  for (let i = 1; i <= la; i++) {
    cur[0] = i;
    let rowMin = i;
    for (let j = 1; j <= lb; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      let v = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
      if (i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        v = Math.min(v, before[j - 2] + 1);
      }
      cur[j] = v;
      if (v < rowMin) rowMin = v;
    }
    if (rowMin > max) return max + 1;
    [before, prev, cur] = [prev, cur, before];
  }
  return Math.min(prev[lb], max + 1);
}

interface Token {
  word: string;
  /** Offsets into the folded string. */
  start: number;
  end: number;
}

interface IndexedText {
  tokens: Token[];
  /** Folded offset to original offset (length = folded length + 1), or null
   *  when folding kept every offset (plain ASCII). */
  map: number[] | null;
}

function foldChar(ch: string): string {
  return ch.normalize('NFD').replace(MARK_RE, '').toLowerCase().replace(CURLY_APOSTROPHE_RE, "'");
}

const INDEX_CACHE_LIMIT = 20000;
const indexCache = new Map<string, IndexedText>();

/** Fold a string (lower case, no accents) and split it into words, keeping a
 *  map back to the original offsets for highlighting. */
function indexText(text: string): IndexedText {
  const cached = indexCache.get(text);
  if (cached) return cached;
  let folded: string;
  let map: number[] | null = null;
  if (ASCII_RE.test(text)) {
    folded = text.toLowerCase();
  } else {
    folded = '';
    map = [];
    let offset = 0;
    for (const ch of text) {
      const f = foldChar(ch);
      for (let k = 0; k < f.length; k++) map.push(offset);
      folded += f;
      offset += ch.length;
    }
    map.push(offset);
  }
  const tokens: Token[] = [];
  for (const m of folded.matchAll(WORD_RE)) {
    tokens.push({ word: m[0], start: m.index, end: m.index + m[0].length });
  }
  const indexed = { tokens, map };
  if (indexCache.size >= INDEX_CACHE_LIMIT) indexCache.clear();
  indexCache.set(text, indexed);
  return indexed;
}

const foldedWords = (text: string): string[] => indexText(text).tokens.map((t) => t.word);

/**
 * Split a query into terms: each "quoted part" is one phrase (an unclosed
 * quote runs to the end), every other word is one keyword. Punctuation only
 * separates words.
 */
export function parseQuery(query: string): SearchTerm[] {
  const q = query.replace(CURLY_QUOTE_RE, '"');
  const terms: SearchTerm[] = [];
  let loose = '';
  let last = 0;
  for (const m of q.matchAll(/"([^"]*)(?:"|$)/g)) {
    loose += ` ${q.slice(last, m.index)}`;
    const words = foldedWords(m[1]);
    if (words.length > 0) terms.push({ words, phrase: true });
    last = m.index + m[0].length;
  }
  loose += ` ${q.slice(last)}`;
  for (const word of foldedWords(loose)) terms.push({ words: [word], phrase: false });
  return terms;
}

/** Length of the folded hit a keyword makes in a word (0 = no hit): the
 *  keyword itself for a word start, the whole word for a typo match. */
function keywordHit(keyword: string, word: string): number {
  if (word.startsWith(keyword)) return keyword.length;
  const budget = maxTypos(keyword.length);
  if (budget > 0 && osaDistance(keyword, word, budget) <= budget) return word.length;
  return 0;
}

function toOriginal(start: number, end: number, map: number[] | null, text: string): HitRange {
  if (!map) return { start, end };
  const s = map[start];
  let e = map[end];
  // A hit that ends inside one character's folded expansion still covers
  // that whole character.
  if (e <= s) e = s + ((text.codePointAt(s) ?? 0) > 0xffff ? 2 : 1);
  return { start: s, end: e };
}

function mergeRanges(ranges: HitRange[]): HitRange[] {
  if (ranges.length < 2) return ranges;
  const sorted = [...ranges].sort((a, b) => a.start - b.start || a.end - b.end);
  const out: HitRange[] = [{ ...sorted[0] }];
  for (const r of sorted.slice(1)) {
    const top = out[out.length - 1];
    if (r.start <= top.end) top.end = Math.max(top.end, r.end);
    else out.push({ ...r });
  }
  return out;
}

/** Every hit of any term in `text`, sorted and merged. */
export function findRanges(text: string, terms: SearchTerm[]): HitRange[] {
  if (!text || terms.length === 0) return [];
  const { tokens, map } = indexText(text);
  const hits: HitRange[] = [];
  for (const term of terms) {
    if (term.phrase) {
      const n = term.words.length;
      for (let i = 0; i + n <= tokens.length; i++) {
        let same = true;
        for (let k = 0; k < n && same; k++) same = tokens[i + k].word === term.words[k];
        if (same) hits.push(toOriginal(tokens[i].start, tokens[i + n - 1].end, map, text));
      }
    } else {
      const keyword = term.words[0];
      for (const t of tokens) {
        const len = keywordHit(keyword, t.word);
        if (len > 0) hits.push(toOriginal(t.start, t.start + len, map, text));
      }
    }
  }
  return mergeRanges(hits);
}

/** The translation line exactly as the transcript renders it. */
export function translationText(segment: TranscriptSegment): string {
  return (segment.translations ?? []).map((t) => t.text).join(' ');
}

const segmentCache = new WeakMap<TranscriptSegment, { key: string; value: SegmentHighlights | null }>();

function segmentHighlights(
  segment: TranscriptSegment,
  speakerName: string,
  terms: SearchTerm[],
  termsKey: string,
): SegmentHighlights | null {
  const key = `${termsKey}\u0000${speakerName}`;
  const cached = segmentCache.get(segment);
  if (cached && cached.key === key) return cached.value;
  const text = findRanges(segment.text, terms);
  const translation = findRanges(translationText(segment), terms);
  const speaker = findRanges(speakerName, terms);
  const value =
    text.length > 0 || translation.length > 0 || speaker.length > 0
      ? { text, translation, speaker }
      : null;
  segmentCache.set(segment, { key, value });
  return value;
}

const NO_MATCHES: TranscriptMatches = { ids: [], highlights: new Map() };

/** The segments any term matches, in transcript order, with their hits. */
export function findSegmentMatches(
  segments: TranscriptSegment[],
  terms: SearchTerm[],
  speakerNames: Record<string, string>,
): TranscriptMatches {
  if (terms.length === 0) return NO_MATCHES;
  const termsKey = JSON.stringify(terms);
  const ids: string[] = [];
  const highlights = new Map<string, SegmentHighlights>();
  for (const segment of segments) {
    const name = speakerNames[segment.speaker] ?? segment.speaker;
    const h = segmentHighlights(segment, name, terms, termsKey);
    if (h) {
      ids.push(segment.id);
      highlights.set(segment.id, h);
    }
  }
  return { ids, highlights };
}
