import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  SORT_KEYS,
  useSessionPaneStore,
  type SessionSortKey,
  type SortDirection,
} from '@/stores/sessionPaneStore';
import { SessionIcon } from './SessionIcon';

export const SORT_KEY_LABELS: Record<SessionSortKey, string> = {
  lastMessage: 'Last message',
  created: 'Created',
  name: 'Name',
};

/** The words of a direction for ``key``: dates go by age, Name by letter. */
export function directionLabel(key: SessionSortKey, direction: SortDirection): string {
  if (key === 'name') return direction === 'asc' ? 'A to Z' : 'Z to A';
  return direction === 'desc' ? 'Newest first' : 'Oldest first';
}

/** The order of the two directions in the menu: the default one first. */
const directionsFor = (key: SessionSortKey): SortDirection[] => (key === 'name' ? ['asc', 'desc'] : ['desc', 'asc']);

type Item =
  | { kind: 'key'; key: SessionSortKey }
  | { kind: 'direction'; direction: SortDirection }
  | { kind: 'group' };

/**
 * The sort button next to the "Conversations" heading. It shows the sort in
 * use ("Last message · Newest first") and opens a menu: Sort by, Order, and
 * the Group by date switch. The menu stays open while the user changes it;
 * an outside click, Escape or Tab closes it (Escape and Tab return focus to
 * the button).
 */
export const SessionSortMenu: React.FC = () => {
  const sortKey = useSessionPaneStore((s) => s.sortKey);
  const directions = useSessionPaneStore((s) => s.directions);
  const groupByDate = useSessionPaneStore((s) => s.groupByDate);
  const setSortKey = useSessionPaneStore((s) => s.setSortKey);
  const setDirection = useSessionPaneStore((s) => s.setDirection);
  const setGroupByDate = useSessionPaneStore((s) => s.setGroupByDate);
  const direction = directions[sortKey];
  const [open, setOpen] = useState(false);
  const [pos, setPos] = useState<{ x: number; y: number } | null>(null);
  const [active, setActive] = useState(0);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const itemRefs = useRef<(HTMLDivElement | null)[]>([]);

  const items: Item[] = [
    ...SORT_KEYS.map((key): Item => ({ kind: 'key', key })),
    ...directionsFor(sortKey).map((d): Item => ({ kind: 'direction', direction: d })),
    { kind: 'group' },
  ];
  const summary = `${SORT_KEY_LABELS[sortKey]} · ${directionLabel(sortKey, direction)}`;

  const close = useCallback((refocus: boolean) => {
    setOpen(false);
    if (refocus) buttonRef.current?.focus();
  }, []);

  const toggle = () => {
    if (open) {
      close(false);
      return;
    }
    setActive(SORT_KEYS.indexOf(sortKey));
    setPos(null);
    setOpen(true);
  };

  // Place the menu under the button, its right edge on the button's, and
  // keep it on screen.
  useLayoutEffect(() => {
    if (!open) return;
    const button = buttonRef.current?.getBoundingClientRect();
    if (!button) return;
    const width = menuRef.current?.offsetWidth ?? 0;
    const x = Math.max(4, Math.min(button.right - width, window.innerWidth - width - 4));
    setPos({ x, y: button.bottom + 4 });
  }, [open]);

  // Focus the active item only once the menu is placed: a browser does not
  // focus an element while it is still hidden (visibility: hidden).
  useEffect(() => {
    if (open && pos) itemRefs.current[active]?.focus();
  }, [open, active, pos]);

  // An outside click closes the menu; a click on the button toggles it.
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (menuRef.current?.contains(target) || buttonRef.current?.contains(target)) return;
      close(false);
    };
    document.addEventListener('mousedown', onDown);
    return () => document.removeEventListener('mousedown', onDown);
  }, [open, close]);

  const choose = (item: Item) => {
    if (item.kind === 'key') setSortKey(item.key);
    else if (item.kind === 'direction') setDirection(sortKey, item.direction);
    else setGroupByDate(!groupByDate);
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    const last = items.length - 1;
    const move = (to: number) => {
      e.preventDefault();
      setActive(to);
    };
    switch (e.key) {
      case 'ArrowDown': move(active >= last ? 0 : active + 1); break;
      case 'ArrowUp': move(active <= 0 ? last : active - 1); break;
      case 'Home': move(0); break;
      case 'End': move(last); break;
      case 'Enter':
      case ' ':
        e.preventDefault();
        choose(items[active]);
        break;
      case 'Escape':
        e.preventDefault();
        e.stopPropagation();
        close(true);
        break;
      case 'Tab':
        // Back to the sort button, so focus stays near the heading and does
        // not jump from the end of the document (the menu is portaled there).
        e.preventDefault();
        close(true);
        break;
    }
  };

  // Escape on the button (focus not yet in the menu) also closes it.
  const onButtonKeyDown = (e: React.KeyboardEvent) => {
    if (open && e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      close(true);
    }
  };

  const renderItem = (item: Item, index: number) => {
    const checked =
      item.kind === 'key' ? item.key === sortKey
        : item.kind === 'direction' ? item.direction === direction
          : groupByDate;
    const label =
      item.kind === 'key' ? SORT_KEY_LABELS[item.key]
        : item.kind === 'direction' ? directionLabel(sortKey, item.direction)
          : 'Group by date';
    return (
      <div
        key={item.kind === 'key' ? item.key : item.kind === 'direction' ? item.direction : 'group'}
        ref={(el) => { itemRefs.current[index] = el; }}
        role={item.kind === 'group' ? 'menuitemcheckbox' : 'menuitemradio'}
        aria-checked={checked}
        tabIndex={-1}
        className={`ws-ctx-item session-sort-item${index === active ? ' ws-ctx-active' : ''}${checked ? ' checked' : ''}`}
        onClick={() => {
          setActive(index);
          choose(item);
        }}
        onMouseEnter={() => setActive(index)}
      >
        <span className="session-sort-check" aria-hidden="true">
          {checked && <SessionIcon name="check" size={13} />}
        </span>
        <span className="ws-ctx-label">{label}</span>
      </div>
    );
  };

  const keyCount = SORT_KEYS.length;
  return (
    <>
      <button
        ref={buttonRef}
        type="button"
        className={`session-sort-btn${open ? ' active' : ''}`}
        title={`Sort: ${summary}${groupByDate ? ', grouped by date' : ''}`}
        aria-label={`Sort conversations: ${summary}${groupByDate ? ', grouped by date' : ''}`}
        aria-haspopup="menu"
        aria-expanded={open}
        onClick={toggle}
        onKeyDown={onButtonKeyDown}
      >
        <SessionIcon name="arrowsSort" size={13} />
        <span className="session-sort-summary">{summary}</span>
      </button>
      {open && createPortal(
        <div
          ref={menuRef}
          className="ws-context-menu ws-context-menu--compact session-sort-menu"
          role="menu"
          aria-label="Sort conversations"
          style={{ position: 'fixed', top: pos?.y ?? 0, left: pos?.x ?? 0, visibility: pos ? 'visible' : 'hidden' }}
          onKeyDown={onKeyDown}
        >
          <div role="group" aria-labelledby="session-sort-by">
            <div id="session-sort-by" className="session-sort-heading" role="presentation">Sort by</div>
            {items.slice(0, keyCount).map((item, i) => renderItem(item, i))}
          </div>
          <div role="group" aria-labelledby="session-sort-order">
            <div id="session-sort-order" className="session-sort-heading" role="presentation">Order</div>
            {items.slice(keyCount, keyCount + 2).map((item, i) => renderItem(item, keyCount + i))}
          </div>
          <div className="ws-ctx-separator" role="separator" />
          {renderItem(items[keyCount + 2], keyCount + 2)}
        </div>,
        document.body,
      )}
    </>
  );
};
