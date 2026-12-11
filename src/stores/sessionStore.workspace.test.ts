/**
 * A session belongs to one folder: the one it was started in. A turn never
 * changes a row's folder (the server keeps the session in its home); only a
 * move does. Connecting a folder from the composer takes the session in view
 * along while it holds nothing yet, and otherwise starts a new session there.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Session } from '@/types/session';

vi.mock('@/api/sessions', () => ({
  getSessions: vi.fn(),
  getSession: vi.fn(),
  createSession: vi.fn(),
  updateSession: vi.fn(),
  deleteSession: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  setSessionFlags: vi.fn(),
  branchSession: vi.fn(),
  moveSession: vi.fn(),
}));

vi.mock('@/services/workspaceConnection', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/services/workspaceConnection')>()),
  showSessionFolder: vi.fn(async () => {}),
  followSessionFolder: vi.fn(async () => {}),
}));

import * as sessionsApi from '@/api/sessions';
import { followSessionFolder, showSessionFolder } from '@/services/workspaceConnection';
import { dropRuntime, getChatStore, useRuntimeIndex } from './sessionRuntimes';
import { adoptConnectedFolder, openFolder, useSessionStore } from './sessionStore';
import { useUIStore } from './uiStore';

function live(id: string): Session {
  return {
    id,
    title: `Session ${id}`,
    customTitle: false,
    generatedTitle: false,
    createdAt: '2026-09-11T19:40:00.000Z',
    updatedAt: '2026-09-11T19:40:00.000Z',
    segments: [],
    chatHistory: [],
    speakerNames: {},
  };
}

function row(id: string, workspacePath: string, chatCount = 0) {
  return {
    id,
    title: `Session ${id}`,
    date: '2026-09-11T19:40:00.000Z',
    segmentCount: 0,
    chatCount,
    workspacePath,
    pinned: false,
    archived: false,
  };
}

function workspaceOf(id: string): string | undefined {
  return useSessionStore.getState().sessions.find((s) => s.id === id)?.workspacePath;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.mocked(sessionsApi.updateSession).mockResolvedValue({ ok: true });
  vi.mocked(sessionsApi.createSession).mockResolvedValue({ ok: true });
  useSessionStore.setState({
    currentSessionId: 's1',
    liveSessions: { s1: live('s1'), s2: live('s2') },
    sessions: [row('s1', ''), row('s2', '/Users/me/code/other', 4)],
  });
});

afterEach(() => {
  for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
  useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
  useUIStore.getState().setWsConnected(false);
  vi.clearAllMocks();
  vi.useRealTimers();
});

describe("a session's folder", () => {
  it('does not follow the folder the UI connects during a turn', async () => {
    useUIStore.getState().setWsConnected(true, '/Users/me/code/parser');
    const chat = getChatStore('s1').getState();
    chat.addMessage({ role: 'user', content: 'split the parser', timestamp: 't1' });
    chat.startTurn('streaming');
    useUIStore.getState().setWsConnected(true, '/Users/me/code/lexer');
    chat.finishStream({ role: 'assistant', content: 'Done.', timestamp: 't2' });
    await vi.advanceTimersByTimeAsync(300);

    expect(workspaceOf('s1')).toBe('');
    expect(workspaceOf('s2')).toBe('/Users/me/code/other');
  });

  it('is the chosen folder for a new session, or none', () => {
    const inFolder = useSessionStore.getState().createSession('/Users/me/code/quiz');
    const loose = useSessionStore.getState().createSession('');
    expect(workspaceOf(inFolder)).toBe('/Users/me/code/quiz');
    expect(workspaceOf(loose)).toBe('');
    // Starting a session never opens the workspace panel: an open panel
    // follows it, a closed one stays closed.
    expect(followSessionFolder).toHaveBeenLastCalledWith('');
    expect(showSessionFolder).not.toHaveBeenCalled();
  });

  it('is the shown folder for a session started with no choice', () => {
    useUIStore.getState().setWsConnected(true, '/Users/me/code/parser');
    const id = useSessionStore.getState().createSession();
    expect(workspaceOf(id)).toBe('/Users/me/code/parser');
  });

  it('changes when the session moves', async () => {
    vi.mocked(sessionsApi.moveSession).mockResolvedValue({ ok: true, workspacePath: '/Users/me/code/quiz' });
    await useSessionStore.getState().moveSession('s2', '/Users/me/code/quiz');
    expect(sessionsApi.moveSession).toHaveBeenCalledWith('s2', '/Users/me/code/quiz');
    expect(workspaceOf('s2')).toBe('/Users/me/code/quiz');
  });

  it('keeps its folder when the server refuses the move', async () => {
    vi.mocked(sessionsApi.moveSession).mockRejectedValue(new Error('the session is running'));
    await useSessionStore.getState().moveSession('s2', '/Users/me/code/quiz');
    expect(workspaceOf('s2')).toBe('/Users/me/code/other');
    expect(useUIStore.getState().toasts.slice(-1)[0]?.message).toMatch(/running/);
  });
});

describe('connecting a folder from the composer', () => {
  it('takes an empty session along', async () => {
    vi.mocked(sessionsApi.moveSession).mockResolvedValue({ ok: true, workspacePath: '/Users/me/code/quiz' });
    await adoptConnectedFolder('/Users/me/code/quiz');
    expect(sessionsApi.moveSession).toHaveBeenCalledWith('s1', '/Users/me/code/quiz');
    expect(useSessionStore.getState().currentSessionId).toBe('s1');
  });

  it('starts a new session there when the one in view has messages', async () => {
    useSessionStore.setState({ currentSessionId: 's2' });
    await adoptConnectedFolder('/Users/me/code/quiz');
    expect(sessionsApi.moveSession).not.toHaveBeenCalled();
    const current = useSessionStore.getState().currentSessionId!;
    expect(current).not.toBe('s2');
    expect(workspaceOf(current)).toBe('/Users/me/code/quiz');
    expect(workspaceOf('s2')).toBe('/Users/me/code/other');
  });
});

describe('Open workspace on a folder', () => {
  it('shows the folder and opens the panel when the session in view is already there', () => {
    useSessionStore.setState({ currentSessionId: 's2' });
    useUIStore.getState().collapseWorkspacePanel();
    openFolder('/Users/me/code/other');
    expect(useSessionStore.getState().currentSessionId).toBe('s2');
    expect(showSessionFolder).toHaveBeenLastCalledWith('/Users/me/code/other');
    expect(useUIStore.getState().workspacePanelCollapsed).toBe(false);
  });

  it("brings the folder's session into view from another folder", async () => {
    openFolder('/Users/me/code/other');
    await vi.advanceTimersByTimeAsync(0);
    expect(useSessionStore.getState().currentSessionId).toBe('s2');
    expect(showSessionFolder).toHaveBeenLastCalledWith('/Users/me/code/other');
  });

  it('starts a session in a folder that has none open', () => {
    openFolder('/Users/me/code/quiz');
    const current = useSessionStore.getState().currentSessionId!;
    expect(current).not.toBe('s1');
    expect(workspaceOf(current)).toBe('/Users/me/code/quiz');
  });
});
