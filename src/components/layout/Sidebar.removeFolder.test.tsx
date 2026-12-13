/**
 * Remove from list in a folder row's menu asks first. The dialog says that
 * nothing is deleted; Cancel keeps the folder in the pane, Remove hides it
 * (the sessions stay in the store and on disk).
 */
import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/api/cron', () => ({ fetchRecentRuns: vi.fn(() => Promise.resolve({ runs: [] })) }));

import { Sidebar } from './Sidebar';
import { DialogHost } from '@/components/common/Dialog';
import { useHiddenFoldersStore } from '@/stores/hiddenFoldersStore';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';

const FOLDER = '/Users/me/lemonade-stand';

function renderSidebar() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <Sidebar collapsed={false} />
      <DialogHost />
    </QueryClientProvider>,
  );
}

async function openRemoveDialog() {
  renderSidebar();
  fireEvent.click(screen.getByRole('button', { name: 'Folder options' }));
  fireEvent.click(screen.getByText('Remove from list'));
  return screen.findByRole('dialog', { name: 'Remove lemonade-stand from the list?' });
}

beforeEach(() => {
  localStorage.clear();
  useHiddenFoldersStore.setState({ hidden: [] });
  useUIStore.setState({ sidebarCollapsed: false, sessionGroupsCollapsed: {}, dialogStack: [] });
  useSessionStore.setState({
    currentSessionId: null,
    sessions: [
      {
        id: 'a', title: 'Price list', date: new Date().toISOString(), segmentCount: 0, chatCount: 1,
        workspacePath: FOLDER, pinned: false, archived: false,
      },
    ] as never,
  });
});
afterEach(() => vi.restoreAllMocks());

describe('Remove from list', () => {
  it('asks first and says that nothing is deleted', async () => {
    const dialog = await openRemoveDialog();
    expect(within(dialog).getByText(/Nothing is deleted/)).toBeInTheDocument();
    expect(within(dialog).getByText(/Choose folder…, and select lemonade-stand/)).toBeInTheDocument();
    expect(useHiddenFoldersStore.getState().hidden).toEqual([]);
  });

  it('Cancel keeps the folder in the pane', async () => {
    const dialog = await openRemoveDialog();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(useHiddenFoldersStore.getState().hidden).toEqual([]);
    expect(screen.getByText('lemonade-stand')).toBeInTheDocument();
  });

  it('Remove hides the folder and keeps its sessions', async () => {
    const dialog = await openRemoveDialog();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await vi.waitFor(() => expect(useHiddenFoldersStore.getState().hidden).toEqual([FOLDER]));
    await vi.waitFor(() => expect(screen.queryByText('lemonade-stand')).toBeNull());
    expect(useSessionStore.getState().sessions.map((s) => s.id)).toEqual(['a']);
  });
});
