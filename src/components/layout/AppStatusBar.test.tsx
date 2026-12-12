/**
 * AppStatusBar renders the glanceable workspace state from existing stores.
 * git status and its SSE are mocked; the stores are driven directly.
 */
import { render } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';

const h = vi.hoisted(() => ({
  git: null as null | {
    branch: string;
    clean: boolean;
    changed: number;
    untracked: number;
    ahead: number;
    behind: number;
  },
  gitError: null as null | string,
}));

vi.mock('@/hooks/useGitStatusBar', () => ({
  useGitStatusBar: () => ({ status: h.git, error: h.gitError }),
}));

import { AppStatusBar } from './AppStatusBar';
import { useSettingsStore } from '@/stores/settingsStore';
import { useBackgroundTaskStore } from '@/stores/backgroundTaskStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';

function wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

const SID = 'asb-test-session';

function primeActiveSession() {
  // getChatStore lazily creates the runtime; setting currentSessionId makes
  // useActiveChatStore bind to it.
  const store = getChatStore(SID);
  useSessionStore.setState({ currentSessionId: SID });
  return store;
}

describe('AppStatusBar', () => {
  beforeEach(() => {
    h.git = null;
    h.gitError = null;
    useSettingsStore.setState({
      selectedModel: 'opus4.8',
      models: [{ key: 'opus4.8', name: 'Claude Opus 4.8' }],
      effortLevel: 'high',
      ultracode: false,
    });
    useBackgroundTaskStore.setState({ tasks: {}, runningCount: 0, panelOpen: false });
  });

  it('shows the model label and effort', () => {
    primeActiveSession();
    const { getByText } = render(<AppStatusBar />, { wrapper });
    expect(getByText('Claude Opus 4.8')).toBeTruthy();
    expect(getByText('high')).toBeTruthy();
  });

  it('shows an Ultracode segment only while it is active for the selected model', () => {
    // One stored choice (on), three models: the segment follows what a turn
    // on the selected model would send, never the stored switch alone.
    useSettingsStore.setState({
      models: [
        { key: 'opus4.8', name: 'Claude Opus 4.8', effort_levels: ['high'], supports_ultracode: true },
        { key: 'haiku', name: 'Haiku', supports_ultracode: false },
        { key: 'gemma', name: 'Gemma 4', is_local: true, effort_levels: ['none', 'max'] },
      ],
    });
    primeActiveSession();
    const segment = (selectedModel: string, ultracode: boolean) => {
      useSettingsStore.setState({ selectedModel, ultracode });
      const { container, unmount } = render(<AppStatusBar />, { wrapper });
      const el = container.querySelector('.asb-ultracode');
      const text = el?.textContent ?? null;
      unmount();
      return text;
    };
    expect(segment('opus4.8', false)).toBeNull();
    expect(segment('opus4.8', true)).toBe('Ultracode');
    expect(segment('haiku', true)).toBeNull();
    expect(segment('gemma', true)).toBeNull();
  });

  it('keeps the level segment a thinking level while Ultracode is on', () => {
    useSettingsStore.setState({
      models: [{ key: 'opus4.8', name: 'Claude Opus 4.8', effort_levels: ['high'], supports_ultracode: true }],
      ultracode: true,
    });
    primeActiveSession();
    const { container } = render(<AppStatusBar />, { wrapper });
    expect(container.querySelector('.asb-effort')?.textContent).toBe(useSettingsStore.getState().effortLevel);
  });

  it('renders git branch with dirty count and ahead/behind', () => {
    h.git = { branch: 'feature/x', clean: false, changed: 2, untracked: 1, ahead: 3, behind: 1 };
    primeActiveSession();
    const { getByText, container } = render(<AppStatusBar />, { wrapper });
    expect(getByText('feature/x')).toBeTruthy();
    expect(getByText('±3')).toBeTruthy(); // 2 changed + 1 untracked
    expect(getByText('↑3')).toBeTruthy();
    expect(getByText('↓1')).toBeTruthy();
    expect(container.querySelector('.asb-git.dirty')).toBeTruthy();
  });

  it('leaves tokens, cost and the context meter to the composer readout', () => {
    // These lived here AND in TokenCounter, off the same store fields. The
    // strip must stay free of them so the app has one such readout.
    const store = primeActiveSession();
    store.getState().setUsage(1000, 200, 0.05, 100_000, 200_000);
    const { container } = render(<AppStatusBar />, { wrapper });
    expect(container.querySelector('.asb-ctx-fill')).toBeNull();
    expect(container.querySelector('.asb-tokens')).toBeNull();
    expect(container.textContent).not.toContain('50%');
    expect(container.textContent).not.toContain('$');
  });

  it('shows a background-task pill that opens the panel', () => {
    primeActiveSession();
    useBackgroundTaskStore.setState({ runningCount: 2 });
    const setPanelOpen = vi.fn();
    useBackgroundTaskStore.setState({ setPanelOpen });
    const { getByText } = render(<AppStatusBar />, { wrapper });
    const pill = getByText('2 tasks');
    expect(pill).toBeTruthy();
    pill.click();
    expect(setPanelOpen).toHaveBeenCalledWith(true);
  });

  it('hides the git segment when no workspace / not a repo', () => {
    h.git = null;
    primeActiveSession();
    const { container } = render(<AppStatusBar />, { wrapper });
    expect(container.querySelector('.asb-git')).toBeNull();
  });

  it('shows a failed git status with git\'s message, not a hidden segment', () => {
    h.gitError = 'git status failed: fatal: index file corrupt';
    primeActiveSession();
    const { container, getByText } = render(<AppStatusBar />, { wrapper });
    expect(getByText('git status failed')).toBeTruthy();
    const seg = container.querySelector('.asb-git-error');
    expect(seg?.getAttribute('title')).toBe('git status failed: fatal: index file corrupt');
  });

  it('shows the model settings of the session in view, each session its own', () => {
    useSettingsStore.setState({
      models: [
        { key: 'opus4.8', name: 'Claude Opus 4.8', effort_levels: ['low', 'high', 'max'], supports_ultracode: true },
        { key: 'sonnet', name: 'Claude Sonnet', effort_levels: ['low', 'high'] },
      ],
    });
    const live = (id: string, modelSettings: object) => ({
      id, title: id, customTitle: false, generatedTitle: false, createdAt: '', updatedAt: '',
      segments: [], chatHistory: [], speakerNames: {}, modelSettings,
    });
    useSessionStore.setState({
      currentSessionId: 'A',
      liveSessions: {
        A: live('A', { model: 'opus4.8', effortLevel: 'max', ultracode: true }),
        B: live('B', { model: 'sonnet', effortLevel: 'low', ultracode: false }),
      },
    });
    const { container, rerender } = render(<AppStatusBar />, { wrapper });
    const seg = (cls: string) => container.querySelector(cls)?.textContent ?? null;
    expect([seg('.asb-model'), seg('.asb-effort'), seg('.asb-ultracode')]).toEqual(['Claude Opus 4.8', 'max', 'Ultracode']);
    useSessionStore.setState({ currentSessionId: 'B' });
    rerender(<AppStatusBar />);
    expect([seg('.asb-model'), seg('.asb-effort'), seg('.asb-ultracode')]).toEqual(['Claude Sonnet', 'low', null]);
    useSessionStore.setState({ currentSessionId: null, liveSessions: {} });
  });
});
