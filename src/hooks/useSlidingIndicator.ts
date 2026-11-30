import { useLayoutEffect, useRef, type DependencyList, type RefObject } from 'react';

/** The box of the active child, in the container's own coordinates. */
interface Box {
  x: number;
  y: number;
  w: number;
  h: number;
}

interface Options {
  /** Cover the old and the new item first, then settle on the new one, so
   *  the indicator reads as one shape that flows between them. */
  stretch?: boolean;
}

/** How long the indicator holds the stretched shape before it settles. */
const STRETCH_MS = 170;

function boxOf(container: HTMLElement, el: HTMLElement): Box {
  let x = 0;
  let y = 0;
  let node: HTMLElement | null = el;
  while (node && node !== container) {
    x += node.offsetLeft;
    y += node.offsetTop;
    node = node.offsetParent as HTMLElement | null;
  }
  return { x, y, w: el.offsetWidth, h: el.offsetHeight };
}

function write(container: HTMLElement, b: Box): void {
  const s = container.style;
  s.setProperty('--ind-x', `${b.x}px`);
  s.setProperty('--ind-y', `${b.y}px`);
  s.setProperty('--ind-w', `${b.w}px`);
  s.setProperty('--ind-h', `${b.h}px`);
}

function reducedMotion(): boolean {
  return typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/**
 * Keeps `--ind-x`, `--ind-y`, `--ind-w` and `--ind-h` on a container equal to
 * the box of its active child, so one CSS-drawn indicator can slide between
 * items. The container must be positioned. It gets `data-ind="on"` after the
 * first placement, which is the hook the stylesheet uses to turn transitions
 * on (the first placement itself must not animate in from the corner).
 *
 * The box is measured again when `deps` change and when the container or the
 * active child changes size.
 */
export function useSlidingIndicator(
  containerRef: RefObject<HTMLElement | null>,
  activeSelector: string,
  deps: DependencyList,
  { stretch = false }: Options = {},
): void {
  const last = useRef<Box | null>(null);
  const timer = useRef<number | undefined>(undefined);

  useLayoutEffect(() => {
    const container = containerRef.current;
    if (!container) {
      last.current = null;
      return;
    }
    const active = container.querySelector<HTMLElement>(activeSelector);
    if (!active) {
      container.removeAttribute('data-ind');
      last.current = null;
      return;
    }

    const settle = () => {
      const el = container.querySelector<HTMLElement>(activeSelector);
      if (!el) return;
      const b = boxOf(container, el);
      write(container, b);
      last.current = b;
    };

    window.clearTimeout(timer.current);
    timer.current = undefined;
    const from = last.current;
    const to = boxOf(container, active);
    const moved = from !== null && (from.x !== to.x || from.y !== to.y);
    if (stretch && moved && from && !reducedMotion()) {
      const x = Math.min(from.x, to.x);
      const y = Math.min(from.y, to.y);
      write(container, {
        x,
        y,
        w: Math.max(from.x + from.w, to.x + to.w) - x,
        h: Math.max(from.y + from.h, to.y + to.h) - y,
      });
      last.current = to;
      timer.current = window.setTimeout(() => {
        timer.current = undefined;
        settle();
      }, STRETCH_MS);
    } else {
      settle();
    }

    let frame = 0;
    if (container.getAttribute('data-ind') !== 'on') {
      // One frame later, so the first placement paints without a transition.
      frame = requestAnimationFrame(() => container.setAttribute('data-ind', 'on'));
    }

    let observer: ResizeObserver | undefined;
    if (typeof ResizeObserver !== 'undefined') {
      observer = new ResizeObserver(() => {
        // A stretch in flight settles on its own; do not cut it short.
        if (timer.current === undefined) settle();
      });
      observer.observe(container);
      observer.observe(active);
    }
    return () => {
      cancelAnimationFrame(frame);
      observer?.disconnect();
    };
    // The caller lists what moves the active item.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps);

  useLayoutEffect(() => () => window.clearTimeout(timer.current), []);
}
