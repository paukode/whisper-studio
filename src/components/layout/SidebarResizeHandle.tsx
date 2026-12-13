import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useUIStore } from '@/stores/uiStore';
import { dragOutcome, loadSidebarWidth, saveSidebarWidth } from './sidebarDrag';

/** The session pane's element (Sidebar's aside). */
const pane = () => document.getElementById('sidebar');

/**
 * The drag edge of the session pane. It is a sibling of the pane, so it
 * stays on the window's left edge when the pane is closed, and dragging it
 * from there opens the pane again. The edge stops at the minimum width;
 * dragged on past the collapse point, the pane closes as Cmd+B does, and
 * dragged back out in the same gesture it opens again (sidebarDrag.ts).
 */
export const SidebarResizeHandle: React.FC<{ collapsed: boolean }> = ({ collapsed }) => {
  const [dragging, setDragging] = useState(false);
  // The user's chosen width, kept across collapse and expand and across
  // restarts. null: never dragged, the CSS default (272px) applies.
  const widthRef = useRef<number | null>(loadSidebarWidth());

  useEffect(() => {
    if (!dragging) return;
    const left = pane()?.getBoundingClientRect().left ?? 0;
    // A drag that closes the pane reopens it at the width it started from.
    const startWidth = widthRef.current;
    const handleMouseMove = (e: MouseEvent) => {
      const next = dragOutcome(e.clientX - left);
      const ui = useUIStore.getState();
      if (next.collapsed) {
        if (!ui.sidebarCollapsed) {
          widthRef.current = startWidth;
          ui.setSidebarCollapsed(true);
        }
        return;
      }
      widthRef.current = next.width;
      if (ui.sidebarCollapsed) ui.setSidebarCollapsed(false);
      else pane()?.style.setProperty('width', `${next.width}px`);
    };
    const handleMouseUp = () => {
      setDragging(false);
      saveSidebarWidth(widthRef.current);
    };
    document.body.classList.add('sidebar-resizing');
    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    return () => {
      document.body.classList.remove('sidebar-resizing');
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [dragging]);

  // An inline width beats ``.sidebar.collapsed { width: 0 }``, so it is
  // dropped on collapse and put back on expand. A layout effect runs before
  // the browser paints, so the CSS transition animates in one step.
  useLayoutEffect(() => {
    const el = pane();
    if (!el) return;
    if (collapsed) el.style.width = '';
    else if (widthRef.current !== null) el.style.width = `${widthRef.current}px`;
  }, [collapsed]);

  return (
    <div
      className={`sidebar-resize-handle${dragging ? ' dragging' : ''}`}
      id="sidebarResizeHandle"
      aria-hidden="true"
      onMouseDown={(e) => { e.preventDefault(); setDragging(true); }}
    />
  );
};
