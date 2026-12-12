import React, { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';

interface HelpTipProps {
  /** Tooltip body shown on hover/focus, exposed as the button's description. */
  text: string;
  /** data-testid of the description, for tests that read the text. */
  testId?: string;
}

/** Room the bubble keeps from the window edges and from the "?". */
const GAP = 8;
const WIDTH = 320;
/** Time to move the pointer from the "?" onto the bubble. */
const HIDE_DELAY_MS = 120;

interface Place {
  left: number;
  top: number;
  width: number;
}

/**
 * Small "?" button with a hover/focus tooltip. The app puts explanations
 * behind this button instead of in the rows, so a row shows only its label.
 * A real button so keyboards and touch can reach it (tap focuses, showing the
 * bubble); clicks are swallowed so a tip inside a selectable row never
 * triggers the row. Escape dismisses just the tip (preventDefault so the
 * global ESC stack does not also fire).
 *
 * The bubble is drawn on document.body at a fixed place next to the "?" and
 * kept inside the window: inside a scrolling panel it would add scroll bars
 * while hidden and be cut off at the panel's edge when shown. It opens below
 * the "?", or above it when there is no room below. The pointer can move onto
 * it (WCAG 1.4.13 hoverable). The text is also in the button, hidden, as its
 * description for screen readers.
 */
export const HelpTip: React.FC<HelpTipProps> = ({ text, testId }) => {
  const id = useId();
  const buttonRef = useRef<HTMLButtonElement>(null);
  const bubbleRef = useRef<HTMLSpanElement>(null);
  const hideTimer = useRef<number | undefined>(undefined);
  const [place, setPlace] = useState<Place | null>(null);

  const show = useCallback(() => {
    window.clearTimeout(hideTimer.current);
    const button = buttonRef.current;
    if (!button) return;
    const r = button.getBoundingClientRect();
    const width = Math.min(WIDTH, window.innerWidth - 2 * GAP);
    const left = Math.max(GAP, Math.min(r.left - GAP, window.innerWidth - width - GAP));
    setPlace({ left, top: r.bottom + GAP, width });
  }, []);

  const hideNow = useCallback(() => {
    window.clearTimeout(hideTimer.current);
    setPlace(null);
  }, []);

  const hideSoon = useCallback(() => {
    window.clearTimeout(hideTimer.current);
    hideTimer.current = window.setTimeout(() => setPlace(null), HIDE_DELAY_MS);
  }, []);

  // No room below: open above the "?".
  useLayoutEffect(() => {
    const bubble = bubbleRef.current;
    const button = buttonRef.current;
    if (!place || !bubble || !button) return;
    const height = bubble.getBoundingClientRect().height;
    if (place.top + height <= window.innerHeight - GAP) return;
    const above = button.getBoundingClientRect().top - GAP - height;
    bubble.style.top = `${Math.max(GAP, above)}px`;
  }, [place]);

  // The bubble stays where it opened: a scroll or a resize closes it.
  useEffect(() => {
    if (!place) return;
    window.addEventListener('scroll', hideNow, true);
    window.addEventListener('resize', hideNow);
    return () => {
      window.removeEventListener('scroll', hideNow, true);
      window.removeEventListener('resize', hideNow);
    };
  }, [place, hideNow]);

  useEffect(() => () => window.clearTimeout(hideTimer.current), []);

  return (
    <button
      ref={buttonRef}
      type="button"
      className="help-tip"
      aria-label="Help"
      aria-describedby={id}
      onClick={(e) => e.stopPropagation()}
      onMouseEnter={show}
      onMouseLeave={hideSoon}
      onFocus={show}
      onBlur={hideNow}
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          hideNow();
          e.currentTarget.blur();
        }
      }}
    >
      ?
      <span className="sr-only" role="tooltip" id={id} data-testid={testId}>{text}</span>
      {place && createPortal(
        <span
          ref={bubbleRef}
          className="help-tip-bubble"
          aria-hidden="true"
          style={{ left: place.left, top: place.top, width: place.width }}
          onMouseEnter={show}
          onMouseLeave={hideSoon}
        >
          {text}
        </span>,
        document.body,
      )}
    </button>
  );
};
