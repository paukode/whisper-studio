/**
 * File > Import Sessions, Export Session and Rename Session in the Mac app's
 * menu bar act on the session in view through the session pane's own
 * controls (macapp/shell/AppMenu.swift, useAppMenu.ts).
 */
import { act, render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const downloadUrl = vi.hoisted(() => vi.fn());
vi.mock('@/api/cron', () => ({ fetchRecentRuns: vi.fn(() => Promise.resolve({ runs: [] })) }));
vi.mock('@/utils/downloadFile', () => ({ downloadUrl, downloadFile: vi.fn() }));

import { Sidebar } from './Sidebar';
import { APP_MENU_EVENT } from '@/services/appMenuBridge';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';

const fire = (action: string, arg = '') =>
  act(() => {
    window.dispatchEvent(new CustomEvent(APP_MENU_EVENT, { detail: { action, arg } }));
  });

function renderSidebar() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <Sidebar collapsed={false} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  downloadUrl.mockClear();
  localStorage.clear();
  useUIStore.setState({ sidebarCollapsed: false, sessionGroupsCollapsed: {} });
  useSessionStore.setState({
    currentSessionId: 'a',
    sessions: [
      {
        id: 'a', title: 'Weekly Sync', date: new Date().toISOString(), segmentCount: 0, chatCount: 1,
        workspacePath: '', pinned: false, archived: false,
      },
    ] as never,
  });
});
afterEach(() => vi.restoreAllMocks());

describe('Sidebar and the menu bar', () => {
  it('Export Session > Portable Backup downloads the session in view', () => {
    renderSidebar();
    fire('export-session', 'portable');
    expect(downloadUrl).toHaveBeenCalledWith('/api/sessions/a/export', 'session-export-weekly-sync.jsonl');
  });

  it('Rename Session opens the pane and the rename field of the session in view', () => {
    useUIStore.setState({ sidebarCollapsed: true });
    const view = renderSidebar();
    fire('rename-session');
    expect(useUIStore.getState().sidebarCollapsed).toBe(false);
    const input = view.container.querySelector<HTMLInputElement>('.session-rename-input');
    expect(input?.value).toBe('Weekly Sync');
  });

  it('Import Sessions opens the file picker', () => {
    const click = vi.spyOn(HTMLInputElement.prototype, 'click').mockImplementation(() => {});
    renderSidebar();
    fire('import-sessions');
    expect(click).toHaveBeenCalledTimes(1);
  });

  it('does nothing for a session action with no session in view', () => {
    useSessionStore.setState({ currentSessionId: null });
    const view = renderSidebar();
    fire('export-session', 'portable');
    fire('rename-session');
    expect(downloadUrl).not.toHaveBeenCalled();
    expect(view.container.querySelector('.session-rename-input')).toBeNull();
  });
});
