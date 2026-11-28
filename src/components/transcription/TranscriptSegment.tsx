import React, { useCallback, useEffect, useRef, useState } from 'react';
import type { TranscriptSegment as TranscriptSegmentType } from '@/types/session';
import { formatSegmentTimestamp } from '@/utils/formatTimestamp';
import { SEGMENT_EDIT_EVENT } from '@/utils/uiEvents';
import { translationText, type HitRange, type SegmentHighlights } from '@/utils/transcriptSearch';

export interface TranscriptSegmentProps {
  segment: TranscriptSegmentType;
  speakerName: string;
  onTextEdit: (segmentId: string, newText: string) => void;
  onSpeakerRename: (originalKey: string, newName: string) => void;
  /** Search hits in this segment; absent when no search is active or the
   *  segment does not match. */
  highlights?: SegmentHighlights;
  /** This segment is the match the search bar has stepped to. */
  isCurrentMatch?: boolean;
}

/**
 * Map a speaker string like "Speaker 2" or "SPEAKER_01" to a CSS class
 * `speaker-1` through `speaker-6` (style.css).
 *
 * Exported so the live (interim) row in TranscriptionPanel can colour its
 * speaker rail to match the segment it will commit into.
 */
export function getSpeakerClass(speaker: string): string {
  const num = speaker.replace(/\D/g, '') || '1';
  return `speaker-${Math.min(parseInt(num, 10) || 1, 6)}`;
}

/**
 * Render segment text with a word-by-word fade-in for freshly-arrived speech.
 *
 * Live segments carry `receivedAt` (when the latest text landed) and
 * `freshIndex` (where the new tail begins). Only the tail beyond `freshIndex`
 * animates — the already-settled head renders as a plain string, so earlier
 * words never re-animate when a segment grows. Segments without `receivedAt`
 * (history, user edits) render instantly.
 */
const REVEAL_WINDOW_MS = 4000;
const WORD_STAGGER_MS = 55;
// Ceiling for the auto-grown edit textarea; beyond it the box scrolls instead
// of laying out a giant element on every keystroke (freeze guard for big blocks).
const MAX_EDIT_TEXTAREA_PX = 400;

/** Wrap each search hit (sorted, non-overlapping ranges) in a <mark>. */
function renderHits(text: string, ranges: HitRange[] | undefined): React.ReactNode {
  if (!ranges || ranges.length === 0) return text;
  const parts: React.ReactNode[] = [];
  let at = 0;
  ranges.forEach((r, i) => {
    if (r.start > at) parts.push(text.slice(at, r.start));
    parts.push(
      <mark key={i} className="transcript-hit">
        {text.slice(r.start, r.end)}
      </mark>,
    );
    at = r.end;
  });
  if (at < text.length) parts.push(text.slice(at));
  return parts;
}

function renderSegmentText(segment: TranscriptSegmentType): React.ReactNode {
  const { text, receivedAt, freshIndex } = segment;
  const animate =
    typeof receivedAt === 'number' &&
    typeof freshIndex === 'number' &&
    freshIndex < text.length &&
    Date.now() - receivedAt < REVEAL_WINDOW_MS;

  if (!animate) return text;

  const head = text.slice(0, freshIndex ?? 0);
  const words = text.slice(freshIndex ?? 0).split(' ');
  return (
    <>
      {head}
      {words.map((word, i) => (
        <span
          // receivedAt in the key makes each append batch mount fresh spans,
          // so the CSS animation replays for the new words only.
          key={`${receivedAt}-${i}`}
          className="segment-word-reveal"
          style={{ animationDelay: `${i * WORD_STAGGER_MS}ms` }}
        >
          {i < words.length - 1 ? `${word} ` : word}
        </span>
      ))}
    </>
  );
}

/**
 * Renders a single transcript segment:
 *
 *   div.transcript-segment
 *     div.segment-speaker.speaker-N[data-speaker]
 *     div.segment-text
 *
 * Speaker label is click-to-rename inline.
 * Text is click-to-edit inline.
 */
const TranscriptSegmentImpl: React.FC<TranscriptSegmentProps> = ({
  segment,
  speakerName,
  onTextEdit,
  onSpeakerRename,
  highlights,
  isCurrentMatch = false,
}) => {
  const [isEditingSpeaker, setIsEditingSpeaker] = useState(false);
  const [speakerEditValue, setSpeakerEditValue] = useState(speakerName);
  const speakerInputRef = useRef<HTMLInputElement>(null);

  const [isEditingText, setIsEditingText] = useState(false);
  const [textEditValue, setTextEditValue] = useState(segment.text);
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const handleSpeakerClick = useCallback(() => {
    setSpeakerEditValue(speakerName);
    setIsEditingSpeaker(true);
    requestAnimationFrame(() => {
      speakerInputRef.current?.focus();
      speakerInputRef.current?.select();
    });
  }, [speakerName]);

  const commitSpeakerEdit = useCallback(() => {
    const trimmed = speakerEditValue.trim();
    setIsEditingSpeaker(false);
    if (trimmed && trimmed !== speakerName) {
      onSpeakerRename(segment.speaker, trimmed);
    }
  }, [speakerEditValue, speakerName, segment.speaker, onSpeakerRename]);

  const handleSpeakerKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLInputElement>) => {
      if (e.key === 'Enter') {
        commitSpeakerEdit();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        setIsEditingSpeaker(false);
      }
    },
    [commitSpeakerEdit],
  );

  // Text editing handlers
  // Grow the edit textarea to fit ALL of its text — a fixed two-line box
  // hides most of a long utterance while editing it.
  // Grow to fit the text, but CAP the height: a very large "block" (a long
  // merged utterance) would otherwise autosize to a tens-of-thousands-of-pixel
  // element, and re-laying that out on every keystroke / re-render is a real
  // freeze risk in the WebView. Past the cap the textarea scrolls internally.
  const autosizeTextarea = useCallback(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight + 2, MAX_EDIT_TEXTAREA_PX)}px`;
  }, []);

  const handleTextClick = useCallback(() => {
    setTextEditValue(segment.text);
    setIsEditingText(true);
    requestAnimationFrame(() => {
      textareaRef.current?.focus();
      autosizeTextarea();
    });
  }, [segment.text, autosizeTextarea]);

  // Listen for the right-click menu's "Edit segment text" action so it can
  // open this segment's textarea remotely. The detail.segmentId must match
  // this segment's id; everything else is ignored.
  useEffect(() => {
    const onEditEvent = (e: Event) => {
      const detail = (e as CustomEvent<{ segmentId?: string }>).detail;
      if (detail?.segmentId === segment.id) {
        handleTextClick();
      }
    };
    window.addEventListener(SEGMENT_EDIT_EVENT, onEditEvent);
    return () => window.removeEventListener(SEGMENT_EDIT_EVENT, onEditEvent);
  }, [segment.id, handleTextClick]);

  const commitTextEdit = useCallback(() => {
    const trimmed = textEditValue.trim();
    setIsEditingText(false);
    if (trimmed && trimmed !== segment.text) {
      onTextEdit(segment.id, trimmed);
    }
  }, [textEditValue, segment.text, segment.id, onTextEdit]);

  const handleTextKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        commitTextEdit();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        setIsEditingText(false);
      }
    },
    [commitTextEdit],
  );

  return (
    <div
      className={`transcript-segment${highlights ? ' search-match' : ''}${isCurrentMatch ? ' search-current' : ''}`}
      data-segment-id={segment.id}
    >
      {segment.timestamp > 0 && (
        <span className="segment-timestamp">{formatSegmentTimestamp(segment.timestamp)}</span>
      )}
      {isEditingSpeaker ? (
        <input
          ref={speakerInputRef}
          className={`segment-speaker ${getSpeakerClass(segment.speaker)}`}
          type="text"
          value={speakerEditValue}
          onChange={(e) => setSpeakerEditValue(e.target.value)}
          onBlur={commitSpeakerEdit}
          onKeyDown={handleSpeakerKeyDown}
          aria-label={`Rename speaker ${speakerName}`}
        />
      ) : (
        <div
          className={`segment-speaker ${getSpeakerClass(segment.speaker)}`}
          data-speaker={segment.speaker}
          role="button"
          tabIndex={0}
          onClick={handleSpeakerClick}
          onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); handleSpeakerClick(); } }}
          style={{ cursor: 'pointer' }}
          title="Click to rename"
        >
          {renderHits(speakerName, highlights?.speaker)}
        </div>
      )}
      <div className="segment-body">
        {segment.overlap && (
          <span
            className="segment-overlap-badge"
            title="Overlapping turn: the speakers talked over each other here, so the first words may belong to either one"
            aria-label="Overlapping turn boundary"
          >
            ⇥
          </span>
        )}
        {isEditingText ? (
          <textarea
            ref={textareaRef}
            className="segment-text"
            value={textEditValue}
            onChange={(e) => {
              setTextEditValue(e.target.value);
              autosizeTextarea();
            }}
            onBlur={commitTextEdit}
            onKeyDown={handleTextKeyDown}
            aria-label="Edit segment text"
            style={{
              width: '100%',
              resize: 'vertical',
              maxHeight: MAX_EDIT_TEXTAREA_PX,
              overflowY: 'auto',
            }}
          />
        ) : (
          <div
            className="segment-text"
            role="button"
            tabIndex={0}
            // Double-click (not single-click) to enter edit mode so drag-to-
            // select keeps working without the segment turning into a textarea.
            // Single-click (Enter/Space on keyboard) still works for users
            // who can't double-click easily.
            onDoubleClick={handleTextClick}
            onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); handleTextClick(); } }}
            style={{ cursor: 'text' }}
            title="Double-click to edit. Right-click for more options."
          >
            {/* Hits replace the word-by-word reveal: a matching line
                shows its highlights at once. */}
            {highlights?.text.length
              ? renderHits(segment.text, highlights.text)
              : renderSegmentText(segment)}
          </div>
        )}
        <SegmentTranslation segment={segment} hits={highlights?.translation} />
      </div>
    </div>
  );
};

// Memoized: the transcript list is neither virtualized nor windowed, so during
// a live recording every incoming chunk used to re-render EVERY segment (the
// store replaces the segments array each append, and a plain FC child always
// re-renders with its parent). On a long transcript that pegged the main thread
// on every chunk — and double-clicking a large block to edit piled an
// auto-growing textarea onto each of those renders until the webview hung and
// was killed. The store returns the SAME object for unchanged segments (see
// transcriptionStore.appendSegmentText), and the panel's callbacks are stable,
// so memo skips every segment except the one that actually changed.
export const TranscriptSegment = React.memo(TranscriptSegmentImpl);

/** The translation companion line (Canary or Apple, any target): the
 *  translated text of the segment's chunks (in chunk order) plus a "Translating…" tail while any
 *  chunk's translation is still decoding. Renders nothing for segments with
 *  no translation activity, so non-translated transcripts are unchanged. */
const SegmentTranslation: React.FC<{ segment: TranscriptSegmentType; hits?: HitRange[] }> = ({
  segment,
  hits,
}) => {
  const entries = segment.translations ?? [];
  // The same string the search matched, so hit offsets line up.
  const text = translationText(segment);
  const pending = (segment.pendingTranslations?.length ?? 0) > 0;
  if (!text && !pending) return null;
  // Badge shows the translation's language (mixed targets within one segment
  // are possible after a mid-recording target switch; the first entry wins).
  const badge = (entries[0]?.target ?? 'en').toUpperCase();
  return (
    <div className="segment-translation">
      <span className="segment-translation-badge" aria-label={`${badge} translation`}>{badge}</span>
      <span className="segment-translation-text">
        {renderHits(text, hits)}
        {pending && <em className="segment-translation-pending">{text ? ' ' : ''}Translating…</em>}
      </span>
    </div>
  );
};
