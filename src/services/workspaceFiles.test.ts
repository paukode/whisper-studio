import { beforeEach, describe, expect, it, vi } from 'vitest';

// A file read names only a workspace-relative path, so its answer belongs to
// the folder that was connected when it started. An answer that comes back
// after the workspace changed is dropped: it never opens a tab under the new
// root and never replaces the text of the new root's file of the same name.
const { queryFileMock } = vi.hoisted(() => ({ queryFileMock: vi.fn() }));
vi.mock('@/api/workspace', () => ({ queryFile: queryFileMock }));

import { useUIStore } from '@/stores/uiStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { disconnectWorkspace } from './workspaceConnection';
import { openWorkspaceFile, refreshOpenTabs } from './workspaceFiles';

vi.mock('@/api/client', () => ({ post: vi.fn(async () => ({ disconnected: true })) }));

const ALPHA = '/projects/alpha';
const BETA = '/projects/beta';
const PATH = 'docs/plan.txt';

/** A queryFile whose answers the test releases, oldest first. */
function heldReads() {
  const pending: Array<(content: string) => void> = [];
  queryFileMock.mockImplementation(
    () =>
      new Promise((resolve) => {
        pending.push((content) => resolve({ path: PATH, content, size: content.length }));
      }),
  );
  return {
    count: () => pending.length,
    answer: async (content: string) => {
      pending.shift()!(content);
      await Promise.resolve();
      await Promise.resolve();
    },
  };
}

const tabs = () => useWorkspaceStore.getState().editorTabs;

beforeEach(() => {
  queryFileMock.mockReset();
  useWorkspaceStore.setState({ fileTree: [], editorTabs: [], activeTabPath: null });
  useUIStore.getState().setWsConnected(true, ALPHA);
});

describe('openWorkspaceFile', () => {
  it('opens the file in the folder the read started in', async () => {
    const reads = heldReads();
    const opening = openWorkspaceFile(PATH);
    await reads.answer('alpha text');
    await opening;

    expect(tabs()).toHaveLength(1);
    expect(tabs()[0]).toMatchObject({ path: PATH, content: 'alpha text', root: ALPHA });
  });

  it('drops a read that returns after the workspace changed', async () => {
    const reads = heldReads();
    const opening = openWorkspaceFile(PATH);
    useUIStore.getState().setWsConnected(true, BETA);
    await reads.answer('alpha text');
    await opening;

    // No tab says that alpha's text is beta's file.
    expect(tabs()).toEqual([]);
  });

  it('drops a read that started before a switch away and back', async () => {
    const reads = heldReads();
    const opening = openWorkspaceFile(PATH);
    useUIStore.getState().setWsConnected(true, BETA);
    useUIStore.getState().setWsConnected(true, ALPHA);
    // The server can serve a held request while either folder is connected.
    await reads.answer('text of one of the two folders');
    await opening;

    expect(tabs()).toEqual([]);
  });
});

describe('refreshOpenTabs', () => {
  it('takes the new text of a clean tab in the same workspace', async () => {
    useWorkspaceStore.getState().openTab(PATH, 'alpha text', 'plaintext');
    const reads = heldReads();
    refreshOpenTabs(null);
    await reads.answer('alpha text, changed on disk');

    expect(tabs()[0]).toMatchObject({
      content: 'alpha text, changed on disk',
      originalContent: 'alpha text, changed on disk',
      isDirty: false,
      root: ALPHA,
    });
  });

  it('re-reads only the files that the event names', () => {
    useWorkspaceStore.getState().openTab(PATH, 'alpha text', 'plaintext');
    useWorkspaceStore.getState().openTab('src/main.py', 'print(1)', 'python');
    const reads = heldReads();
    refreshOpenTabs(['src/main.py']);

    expect(reads.count()).toBe(1);
    expect(queryFileMock).toHaveBeenCalledWith('src/main.py');
  });

  it('drops a refresh that returns after the workspace changed', async () => {
    useWorkspaceStore.getState().openTab(PATH, 'alpha text', 'plaintext');
    const reads = heldReads();
    refreshOpenTabs(null);

    // The user moves to beta and opens its file of the same relative path.
    void disconnectWorkspace();
    useUIStore.getState().setWsConnected(true, BETA);
    useWorkspaceStore.getState().openTab(PATH, 'beta text', 'plaintext');
    await reads.answer('alpha text, changed on disk');

    expect(tabs()).toHaveLength(1);
    expect(tabs()[0]).toMatchObject({
      content: 'beta text',
      originalContent: 'beta text',
      root: BETA,
    });
  });
});
