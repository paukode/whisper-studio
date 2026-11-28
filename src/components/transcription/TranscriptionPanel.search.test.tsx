/**
 * Transcript search bar: highlights every matching line and steps through
 * them one line at a time, in transcript order.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import { TranscriptionPanel } from './TranscriptionPanel';
import { getActiveTranscriptionStore } from '@/stores/sessionRuntimes';
import { useTranscriptSearchStore } from '@/stores/transcriptSearchStore';
import type { TranscriptSegment } from '@/types/session';

const seg = (id: string, text: string): TranscriptSegment => ({
  id,
  speaker: 'Speaker 1',
  text,
  timestamp: 0,
  edited: false,
});

const input = () => screen.getByLabelText('Search transcript') as HTMLInputElement;
const count = () => screen.queryByRole('status')?.textContent ?? '';
const currentRowId = () =>
  document.querySelector('.transcript-segment.search-current')?.getAttribute('data-segment-id');

beforeEach(() => {
  getActiveTranscriptionStore()
    .getState()
    .loadSegments(
      [
        seg('s1', 'Let us review the budget first.'),
        seg('s2', 'The launch moves to May.'),
        seg('s3', 'Budget and launch are both on track.'),
      ],
      {},
    );
});

afterEach(() => {
  getActiveTranscriptionStore().getState().loadSegments([], {});
  useTranscriptSearchStore.setState({ query: '', currentId: null });
});

describe('transcript search', () => {
  it('highlights hits and jumps to the first matching line', () => {
    render(<TranscriptionPanel />);
    fireEvent.change(input(), { target: { value: 'budget' } });
    expect(count()).toBe('1 of 2');
    expect(currentRowId()).toBe('s1');
    const marks = [...document.querySelectorAll('mark.transcript-hit')].map((m) => m.textContent);
    expect(marks).toEqual(['budget', 'Budget']);
  });

  it('steps line by line in transcript order and wraps around', () => {
    render(<TranscriptionPanel />);
    fireEvent.change(input(), { target: { value: 'budget launch' } });
    expect(count()).toBe('1 of 3');
    fireEvent.keyDown(input(), { key: 'Enter' });
    expect(currentRowId()).toBe('s2');
    fireEvent.keyDown(input(), { key: 'ArrowDown' });
    expect(currentRowId()).toBe('s3');
    fireEvent.keyDown(input(), { key: 'Enter' });
    expect(currentRowId()).toBe('s1');
    fireEvent.keyDown(input(), { key: 'Enter', shiftKey: true });
    expect(currentRowId()).toBe('s3');
    expect(count()).toBe('3 of 3');
  });

  it('says so when nothing matches, and Esc clears the search', () => {
    render(<TranscriptionPanel />);
    fireEvent.change(input(), { target: { value: 'zebra' } });
    expect(count()).toBe('No matches');
    fireEvent.keyDown(input(), { key: 'Escape' });
    expect(input().value).toBe('');
    expect(document.querySelector('mark.transcript-hit')).toBeNull();
  });

  it('keeps the search and the current line when the panel is hidden and shown', () => {
    const first = render(<TranscriptionPanel />);
    fireEvent.change(input(), { target: { value: 'launch' } });
    fireEvent.keyDown(input(), { key: 'Enter' });
    expect(currentRowId()).toBe('s3');
    first.unmount();
    render(<TranscriptionPanel />);
    expect(input().value).toBe('launch');
    expect(currentRowId()).toBe('s3');
    expect(count()).toBe('2 of 2');
  });
});
