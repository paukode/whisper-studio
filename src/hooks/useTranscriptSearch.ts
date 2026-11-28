import { useCallback, useDeferredValue, useEffect, useMemo, useRef } from 'react';
import type { TranscriptSegment } from '@/types/session';
import { useTranscriptSearchStore } from '@/stores/transcriptSearchStore';
import { findSegmentMatches, parseQuery, type SegmentHighlights } from '@/utils/transcriptSearch';

export interface TranscriptSearch {
  query: string;
  setQuery: (query: string) => void;
  /** Hits per matching segment id; a segment that does not match is absent. */
  highlights: Map<string, SegmentHighlights>;
  matchCount: number;
  currentId: string | null;
  /** Position of currentId among the matches, -1 when none is selected. */
  currentIndex: number;
  next: () => void;
  prev: () => void;
}

/**
 * Search state for the transcript panel: highlight every matching line and
 * step through them one line at a time, in transcript order.
 *
 * Typing jumps to the first match. New live segments join the matches
 * without moving the current one. `scrollToSegment` brings a stepped-to
 * line into view.
 */
export function useTranscriptSearch(
  segments: TranscriptSegment[],
  speakerNames: Record<string, string>,
  scrollToSegment: (id: string) => void,
): TranscriptSearch {
  const query = useTranscriptSearchStore((s) => s.query);
  const setQuery = useTranscriptSearchStore((s) => s.setQuery);
  const currentId = useTranscriptSearchStore((s) => s.currentId);
  const setCurrentId = useTranscriptSearchStore((s) => s.setCurrentId);

  // Matching runs on a deferred copy, so typing stays responsive on a long
  // transcript.
  const deferredQuery = useDeferredValue(query);
  const terms = useMemo(() => parseQuery(deferredQuery), [deferredQuery]);
  const { ids, highlights } = useMemo(
    () => findSegmentMatches(segments, terms, speakerNames),
    [segments, terms, speakerNames],
  );
  const currentIndex = currentId ? ids.indexOf(currentId) : -1;

  const goTo = useCallback(
    (id: string) => {
      setCurrentId(id);
      scrollToSegment(id);
    },
    [setCurrentId, scrollToSegment],
  );

  // A new query (not a grown transcript, and not a remount) jumps to its
  // first match.
  const lastQuery = useRef(deferredQuery);
  useEffect(() => {
    if (lastQuery.current === deferredQuery) return;
    lastQuery.current = deferredQuery;
    if (ids.length > 0) goTo(ids[0]);
    else setCurrentId(null);
  }, [deferredQuery, ids, goTo, setCurrentId]);

  const next = useCallback(() => {
    if (ids.length === 0) return;
    goTo(ids[currentIndex < 0 ? 0 : (currentIndex + 1) % ids.length]);
  }, [ids, currentIndex, goTo]);

  const prev = useCallback(() => {
    if (ids.length === 0) return;
    goTo(ids[currentIndex < 0 ? ids.length - 1 : (currentIndex - 1 + ids.length) % ids.length]);
  }, [ids, currentIndex, goTo]);

  return {
    query,
    setQuery,
    highlights,
    matchCount: ids.length,
    currentId: currentIndex < 0 ? null : currentId,
    currentIndex,
    next,
    prev,
  };
}
