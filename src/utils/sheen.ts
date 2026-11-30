import type { MouseEvent } from 'react';

/**
 * Points the glass highlight of the hovered item at the pointer. Put it on
 * the list as `onMouseMove`; the stylesheet reads `--mx` (px from the item's
 * left edge) in the item's hover background.
 */
export function trackSheen(e: MouseEvent<HTMLElement>, itemSelector: string): void {
  const item = (e.target as HTMLElement).closest<HTMLElement>(itemSelector);
  if (!item) return;
  item.style.setProperty('--mx', `${Math.round(e.clientX - item.getBoundingClientRect().left)}px`);
}
