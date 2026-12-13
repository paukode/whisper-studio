import { beforeEach, describe, expect, it } from 'vitest';
import { act, fireEvent, render } from '@testing-library/react';
import { useUIStore } from '@/stores/uiStore';
import { STORAGE_KEYS } from '@/utils/storageKeys';
import { SidebarResizeHandle } from './SidebarResizeHandle';
import {
  SIDEBAR_COLLAPSE_AT, SIDEBAR_MAX_WIDTH, SIDEBAR_MIN_WIDTH, dragOutcome, loadSidebarWidth,
} from './sidebarDrag';

describe('dragOutcome', () => {
  it('stops the edge at the limits, and closes the pane past the collapse point', () => {
    expect(SIDEBAR_COLLAPSE_AT).toBeLessThan(SIDEBAR_MIN_WIDTH);
    expect(dragOutcome(300)).toEqual({ collapsed: false, width: 300 });
    expect(dragOutcome(SIDEBAR_MIN_WIDTH - 1)).toEqual({ collapsed: false, width: SIDEBAR_MIN_WIDTH });
    expect(dragOutcome(SIDEBAR_COLLAPSE_AT)).toEqual({ collapsed: false, width: SIDEBAR_MIN_WIDTH });
    expect(dragOutcome(SIDEBAR_COLLAPSE_AT - 1)).toEqual({ collapsed: true });
    expect(dragOutcome(SIDEBAR_MAX_WIDTH + 50)).toEqual({ collapsed: false, width: SIDEBAR_MAX_WIDTH });
  });
});

describe('loadSidebarWidth', () => {
  beforeEach(() => localStorage.clear());

  it('uses a saved width only inside the drag limits', () => {
    expect(loadSidebarWidth()).toBeNull();
    localStorage.setItem(STORAGE_KEYS.SIDEBAR_WIDTH, '320');
    expect(loadSidebarWidth()).toBe(320);
    localStorage.setItem(STORAGE_KEYS.SIDEBAR_WIDTH, String(SIDEBAR_MAX_WIDTH + 1));
    expect(loadSidebarWidth()).toBeNull();
    localStorage.setItem(STORAGE_KEYS.SIDEBAR_WIDTH, 'wide');
    expect(loadSidebarWidth()).toBeNull();
  });
});

describe('SidebarResizeHandle', () => {
  beforeEach(() => {
    localStorage.clear();
    useUIStore.setState({ sidebarCollapsed: false });
  });

  /** The pane and its edge, as AppShell renders them. */
  function renderPane() {
    const Shell = () => {
      const collapsed = useUIStore((s) => s.sidebarCollapsed);
      return (
        <>
          <aside id="sidebar" className={collapsed ? 'sidebar collapsed' : 'sidebar'} />
          <SidebarResizeHandle collapsed={collapsed} />
        </>
      );
    };
    const view = render(<Shell />);
    return {
      pane: view.container.querySelector<HTMLElement>('#sidebar')!,
      handle: view.container.querySelector<HTMLElement>('#sidebarResizeHandle')!,
    };
  }
  const move = (x: number) => act(() => { fireEvent.mouseMove(document, { clientX: x }); });

  it('follows the drag, saves the width, and restores it after Cmd+B', () => {
    const { pane, handle } = renderPane();
    fireEvent.mouseDown(handle);
    expect(document.body.classList.contains('sidebar-resizing')).toBe(true);
    move(340);
    expect(pane.style.width).toBe('340px');
    fireEvent.mouseUp(document);
    expect(document.body.classList.contains('sidebar-resizing')).toBe(false);
    expect(localStorage.getItem(STORAGE_KEYS.SIDEBAR_WIDTH)).toBe('340');
    act(() => useUIStore.getState().toggleSidebar());
    expect(pane.style.width).toBe('');
    act(() => useUIStore.getState().toggleSidebar());
    expect(pane.style.width).toBe('340px');
  });

  it('stops at the minimum, closes past the collapse point, and opens again in the same drag', () => {
    localStorage.setItem(STORAGE_KEYS.SIDEBAR_WIDTH, '300');
    const { pane, handle } = renderPane();
    expect(pane.style.width).toBe('300px');
    fireEvent.mouseDown(handle);
    move(SIDEBAR_MIN_WIDTH - 40);
    expect(pane.style.width).toBe(`${SIDEBAR_MIN_WIDTH}px`);
    expect(useUIStore.getState().sidebarCollapsed).toBe(false);
    move(SIDEBAR_COLLAPSE_AT - 10);
    expect(useUIStore.getState().sidebarCollapsed).toBe(true);
    move(SIDEBAR_COLLAPSE_AT + 10);
    expect(useUIStore.getState().sidebarCollapsed).toBe(false);
    expect(pane.style.width).toBe(`${SIDEBAR_MIN_WIDTH}px`);
    fireEvent.mouseUp(document);
  });

  it('reopens a pane closed by a drag at the width the drag started from', () => {
    localStorage.setItem(STORAGE_KEYS.SIDEBAR_WIDTH, '300');
    const { pane, handle } = renderPane();
    fireEvent.mouseDown(handle);
    move(SIDEBAR_MIN_WIDTH);
    move(10);
    fireEvent.mouseUp(document);
    expect(useUIStore.getState().sidebarCollapsed).toBe(true);
    expect(localStorage.getItem(STORAGE_KEYS.SIDEBAR_WIDTH)).toBe('300');
    act(() => useUIStore.getState().toggleSidebar());
    expect(pane.style.width).toBe('300px');
  });

  it('opens a closed pane when its edge is dragged out from the window edge', () => {
    useUIStore.setState({ sidebarCollapsed: true });
    const { pane, handle } = renderPane();
    fireEvent.mouseDown(handle);
    move(260);
    fireEvent.mouseUp(document);
    expect(useUIStore.getState().sidebarCollapsed).toBe(false);
    expect(pane.style.width).toBe('260px');
  });
});
