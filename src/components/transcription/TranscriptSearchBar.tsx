import React from 'react';
import type { TranscriptSearch } from '@/hooks/useTranscriptSearch';

const SEARCH_HELP =
  'Search the transcript text, translations and speaker names. ' +
  'Keywords match word starts and small typos, and a line matches any keyword. ' +
  'Put words in "quotes" to match an exact phrase. ' +
  'Enter or Down goes to the next line, Shift+Enter or Up to the previous one, Esc clears.';

/** The counter beside the search field: empty with no query. */
export function searchCountLabel(query: string, matchCount: number, currentIndex: number): string {
  if (!query.trim()) return '';
  if (matchCount === 0) return 'No matches';
  if (currentIndex < 0) return `${matchCount} ${matchCount === 1 ? 'match' : 'matches'}`;
  return `${currentIndex + 1} of ${matchCount}`;
}

/** Search row pinned under the transcript header. */
export const TranscriptSearchBar: React.FC<{ search: TranscriptSearch }> = ({ search }) => {
  const { query, setQuery, matchCount, currentIndex, next, prev } = search;
  const count = searchCountLabel(query, matchCount, currentIndex);

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' || e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      if (e.key === 'ArrowUp' || (e.key === 'Enter' && e.shiftKey)) prev();
      else next();
    } else if (e.key === 'Escape' && query) {
      e.preventDefault();
      setQuery('');
    }
  };

  return (
    <div className="transcript-search" title={SEARCH_HELP}>
      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <circle cx="11" cy="11" r="7" /><line x1="21" y1="21" x2="16.5" y2="16.5" />
      </svg>
      <input
        type="text"
        className="transcript-search-input"
        placeholder="Search transcript…"
        aria-label="Search transcript"
        spellCheck={false}
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onKeyDown={onKeyDown}
      />
      {count && (
        <span className="transcript-search-count" role="status" aria-live="polite">
          {count}
        </span>
      )}
      {query && (
        <>
          <button
            type="button"
            className="transcript-search-nav"
            onClick={prev}
            disabled={matchCount === 0}
            aria-label="Previous match"
            title="Previous match (Shift+Enter)"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M6 15l6-6 6 6" />
            </svg>
          </button>
          <button
            type="button"
            className="transcript-search-nav"
            onClick={next}
            disabled={matchCount === 0}
            aria-label="Next match"
            title="Next match (Enter)"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M6 9l6 6 6-6" />
            </svg>
          </button>
          <button
            type="button"
            className="transcript-search-clear"
            onClick={() => setQuery('')}
            aria-label="Clear search"
          >
            ×
          </button>
        </>
      )}
    </div>
  );
};
