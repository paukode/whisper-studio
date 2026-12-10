import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { EditorTabs } from './EditorTabs';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import type { EditorTab } from '@/types/workspace';

const TAB_W = 100;
const BAR_W = 250;

let opened = 0;
const tab = (path: string): EditorTab => ({
  path,
  instanceId: ++opened,
  language: 'python',
  content: '',
  originalContent: '',
  isDirty: false,
});

const TABS = ['a.py', 'b.py', 'c.py', 'd.py', 'e.py'].map(tab);

/** jsdom has no layout: every tab is TAB_W wide, side by side, in a strip
 *  that shows BAR_W of them. */
function stubLayout() {
  const indexOf = (el: HTMLElement) => TABS.findIndex((t) => t.path === el.dataset.path);
  const spies = [
    vi.spyOn(HTMLElement.prototype, 'offsetLeft', 'get').mockImplementation(function (this: HTMLElement) {
      return Math.max(0, indexOf(this)) * TAB_W;
    }),
    vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return indexOf(this) >= 0 ? TAB_W : BAR_W;
    }),
    vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(() => BAR_W),
  ];
  return () => spies.forEach((s) => s.mockRestore());
}

describe('EditorTabs: the open tab stays in view', () => {
  let restore: () => void;
  const open = (path: string) => act(() => useWorkspaceStore.setState({ activeTabPath: path }));
  const bar = () => screen.getByRole('tablist');
  /** The part of the strip on screen. */
  const view = () => [bar().scrollLeft, bar().scrollLeft + BAR_W];
  const boxOf = (path: string) => {
    const i = TABS.findIndex((t) => t.path === path);
    return [i * TAB_W, (i + 1) * TAB_W];
  };
  const inView = (path: string) => {
    const [from, to] = view();
    const [left, right] = boxOf(path);
    return left >= from && right <= to;
  };

  beforeEach(() => {
    restore = stubLayout();
    useWorkspaceStore.setState({ editorTabs: TABS, activeTabPath: 'a.py' });
  });
  afterEach(() => {
    restore();
    useWorkspaceStore.setState({ editorTabs: [], activeTabPath: null });
  });

  it('scrolls the strip to a tab that opens past its right end', () => {
    render(<EditorTabs />);
    expect(inView('e.py')).toBe(false);
    open('e.py');
    expect(inView('e.py')).toBe(true);
  });

  it('scrolls back to a tab that opens before its left end', () => {
    render(<EditorTabs />);
    open('e.py');
    expect(inView('a.py')).toBe(false);
    open('a.py');
    expect(inView('a.py')).toBe(true);
    expect(bar().scrollLeft).toBe(0);
  });

  it('leaves the strip alone when the tab is already in view', () => {
    render(<EditorTabs />);
    open('e.py');
    const before = bar().scrollLeft;
    open('d.py');
    expect(bar().scrollLeft).toBe(before);
  });
});
