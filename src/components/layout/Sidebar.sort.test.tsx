import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useSessionStore } from '@/stores/sessionStore';
import { DEFAULT_DIRECTIONS, useSessionPaneStore } from '@/stores/sessionPaneStore';
import { useUIStore } from '@/stores/uiStore';
import { Sidebar } from './Sidebar';
import { formatSessionShortTime } from '@/utils/sessionDates';

vi.mock('@/api/cron', () => ({ fetchRecentRuns: vi.fn(() => Promise.resolve({ runs: [] })) }));

const ago = (days: number, hour = 9) => {
  const d = new Date();
  d.setDate(d.getDate() - days);
  d.setHours(hour, 30, 0, 0);
  return d.toISOString();
};

const summary = (id: string, over: Record<string, unknown> = {}) => ({
  id,
  title: id,
  date: ago(0, 1),
  segmentCount: 0,
  chatCount: 2,
  workspacePath: '',
  pinned: false,
  archived: false,
  createdAt: ago(10),
  lastMessageAt: ago(1),
  ...over,
});

function renderSidebar() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <Sidebar collapsed={false} />
    </QueryClientProvider>,
  );
}

/** The top-level rows and folders of the list, in order. */
const order = (container: HTMLElement) =>
  [...container.querySelectorAll('#sessionList > .session-item .session-item-title, #sessionList .session-folder-name, #sessionList > .session-group > .session-item .session-item-title')]
    .map((el) => el.textContent);

const sortButton = () => screen.getByRole('button', { name: /^Sort conversations/ });

beforeEach(() => {
  localStorage.clear();
  useSessionPaneStore.setState({
    sortKey: 'lastMessage', directions: { ...DEFAULT_DIRECTIONS }, groupByDate: false, pinnedFolders: [],
  });
  useUIStore.setState({ sessionGroupsCollapsed: {} });
  useSessionStore.setState({
    currentSessionId: null,
    sessions: [
      summary('beta', { lastMessageAt: ago(0), createdAt: ago(30) }),
      summary('alpha', { lastMessageAt: ago(5), createdAt: ago(1) }),
      summary('in-zeta', { workspacePath: '/p/zeta', lastMessageAt: ago(3), createdAt: ago(20) }),
    ],
  });
});

describe('Sidebar rows', () => {
  const row = (container: HTMLElement) => container.querySelector<HTMLElement>('.session-item')!;
  const time = (container: HTMLElement) => row(container).querySelector('.session-item-time')!.textContent;

  it('is one line that ends with the short date the list sorts by', () => {
    const { container } = renderSidebar();
    // beta: last message today, created 30 days ago.
    expect(row(container).querySelectorAll('.session-item-line')).toHaveLength(1);
    expect(time(container)).toBe(formatSessionShortTime(ago(0)));
    act(() => useSessionPaneStore.getState().setSortKey('created'));
    const first = row(container).querySelector('.session-item-title')!.textContent!;
    const created = useSessionStore.getState().sessions.find((s) => s.id === first)!.createdAt;
    expect(time(container)).toBe(formatSessionShortTime(created));
    act(() => useSessionPaneStore.getState().setSortKey('name'));
    expect(time(container)).toBe(formatSessionShortTime(ago(5)));
  });

  it('keeps both dates and the count in the tooltip', () => {
    const { container } = renderSidebar();
    expect(row(container).title.split('\n')).toEqual([
      expect.stringMatching(/^Last message Today /),
      expect.stringMatching(/^Created /),
      '2 messages',
    ]);
  });

  it('says so when a session has no message, and shows its Created date', () => {
    useSessionStore.setState({ sessions: [summary('quiet', { chatCount: 0, lastMessageAt: '' })] });
    const { container } = renderSidebar();
    expect(row(container).title.split('\n')[0]).toBe('No messages yet');
    expect(time(container)).toBe(formatSessionShortTime(ago(10)));
  });

  it('marks a pinned session that has rows but no chat message (the cron inbox)', () => {
    useSessionStore.setState({ sessions: [summary('inbox', { chatCount: 12, lastMessageAt: '', pinned: true })] });
    const { container } = renderSidebar();
    expect(row(container).querySelector('.session-item-pin')).not.toBeNull();
    expect(row(container).title.split('\n')).toEqual([
      'Pinned', 'No chat messages yet', expect.stringMatching(/^Created /), '12 messages',
    ]);
  });
});

describe('Sidebar sort menu', () => {
  it('shows the sort in use and changes it from the menu', () => {
    const { container } = renderSidebar();
    expect(sortButton().textContent).toBe('Last message · Newest first');
    expect(order(container)).toEqual(['beta', 'zeta', 'alpha']);

    fireEvent.click(sortButton());
    const menu = screen.getByRole('menu', { name: 'Sort conversations' });
    expect(within(menu).getByRole('menuitemradio', { name: 'Last message' })).toHaveAttribute('aria-checked', 'true');
    expect(within(menu).getByRole('menuitemcheckbox', { name: 'Group by date' })).toHaveAttribute('aria-checked', 'false');

    fireEvent.click(within(menu).getByRole('menuitemradio', { name: 'Name' }));
    expect(sortButton().textContent).toBe('Name · A to Z');
    expect(order(container)).toEqual(['alpha', 'beta', 'zeta']);
    fireEvent.click(within(menu).getByRole('menuitemradio', { name: 'Z to A' }));
    expect(order(container)).toEqual(['zeta', 'beta', 'alpha']);

    fireEvent.click(within(menu).getByRole('menuitemradio', { name: 'Created' }));
    expect(sortButton().textContent).toBe('Created · Newest first');
    expect(order(container)).toEqual(['alpha', 'zeta', 'beta']);
  });

  it('works from the keyboard and closes on Escape and on an outside click', () => {
    renderSidebar();
    fireEvent.click(sortButton());
    const menu = screen.getByRole('menu');
    expect(document.activeElement).toBe(within(menu).getByRole('menuitemradio', { name: 'Last message' }));
    fireEvent.keyDown(menu, { key: 'ArrowDown' });
    fireEvent.keyDown(menu, { key: 'Enter' });
    expect(useSessionPaneStore.getState().sortKey).toBe('created');
    fireEvent.keyDown(menu, { key: 'End' });
    fireEvent.keyDown(menu, { key: ' ' });
    expect(useSessionPaneStore.getState().groupByDate).toBe(true);
    fireEvent.keyDown(menu, { key: 'Escape' });
    expect(screen.queryByRole('menu')).toBeNull();
    expect(document.activeElement).toBe(sortButton());

    fireEvent.click(sortButton());
    expect(screen.getByRole('menu')).toBeInTheDocument();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole('menu')).toBeNull();
  });

  it('moves focus into the menu only once the menu is visible', () => {
    const calls: { el: Element; visibility: string }[] = [];
    const realFocus = HTMLElement.prototype.focus;
    const focus = vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement) {
      const menu = this.closest('[role="menu"]') as HTMLElement | null;
      calls.push({ el: this, visibility: menu?.style.visibility ?? '' });
      // A browser does not focus an element under visibility: hidden.
      if (menu?.style.visibility !== 'hidden') realFocus.call(this);
    });
    try {
      renderSidebar();
      fireEvent.click(sortButton());
      const itemCalls = calls.filter((c) => c.el.getAttribute('role')?.startsWith('menuitem'));
      expect(itemCalls.length).toBeGreaterThan(0);
      expect(itemCalls.every((c) => c.visibility !== 'hidden')).toBe(true);
      expect(document.activeElement).toBe(screen.getByRole('menuitemradio', { name: 'Last message' }));
    } finally {
      focus.mockRestore();
    }
  });

  it('closes on Escape while focus is still on the button', () => {
    renderSidebar();
    fireEvent.click(sortButton());
    expect(screen.getByRole('menu')).toBeInTheDocument();
    fireEvent.keyDown(sortButton(), { key: 'Escape' });
    expect(screen.queryByRole('menu')).toBeNull();
    expect(document.activeElement).toBe(sortButton());
  });

  it('returns focus to the sort button on Tab', () => {
    renderSidebar();
    fireEvent.click(sortButton());
    const menu = screen.getByRole('menu');
    const notPrevented = fireEvent.keyDown(menu, { key: 'Tab' });
    expect(notPrevented).toBe(false);
    expect(screen.queryByRole('menu')).toBeNull();
    expect(document.activeElement).toBe(sortButton());
  });

  it('adds date headers only with Group by date on', () => {
    const { container } = renderSidebar();
    const headers = () => [...container.querySelectorAll('.session-group-header > span:first-of-type')].map((h) => h.textContent);
    expect(headers()).toEqual([]);
    fireEvent.click(sortButton());
    fireEvent.click(screen.getByRole('menuitemcheckbox', { name: 'Group by date' }));
    expect(headers()).toEqual(['Today', 'Last week', 'Last week']);
  });
});

describe('Sidebar folder pin', () => {
  it('pins a folder from its menu: it moves to the top and shows the pin', () => {
    const { container } = renderSidebar();
    expect(order(container)).toEqual(['beta', 'zeta', 'alpha']);
    fireEvent.click(screen.getByRole('button', { name: 'Folder options' }));
    fireEvent.click(screen.getByRole('menuitem', { name: /^Pin/ }));
    expect(useSessionPaneStore.getState().pinnedFolders).toEqual(['/p/zeta']);
    expect(order(container)).toEqual(['zeta', 'beta', 'alpha']);
    expect(container.querySelector('.session-folder .session-folder-pin')).not.toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Folder options' }));
    fireEvent.click(screen.getByRole('menuitem', { name: /^Unpin/ }));
    expect(useSessionPaneStore.getState().pinnedFolders).toEqual([]);
  });
});
