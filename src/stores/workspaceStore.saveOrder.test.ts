import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// Overlapping saves of one file. The disk must end with the last text the
// user saved, and a late answer of an older save must never mark the tab
// clean: a clean tab closes without asking, and the user's text is lost.
const { dialogConfirmMock } = vi.hoisted(() => ({ dialogConfirmMock: vi.fn() }));
vi.mock('./uiStore', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./uiStore')>()),
  dialogConfirm: dialogConfirmMock,
}));

import { useUIStore } from './uiStore';
import { useWorkspaceStore } from './workspaceStore';

const ROOT = '/projects/alpha';
const PATH = 'notes/todo.md';

/**
 * A server for /api/workspace/write. A request reaches the server when the
 * client sends it; `deliver(i)` then writes its text to disk and answers it.
 */
function fakeServer() {
  const disk = { text: 'on disk' };
  const requests: Array<{ content: string; root: string; answer: () => void }> = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
    const body = JSON.parse(String(init?.body)) as { content: string; root: string };
    return new Promise<Response>((resolve) => {
      requests.push({
        ...body,
        answer: () => {
          disk.text = body.content;
          resolve(new Response(JSON.stringify({ written: true }), { status: 200 }));
        },
      });
    });
  });
  const flush = async () => {
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  };
  return {
    disk,
    sent: () => requests.map((r) => r.content),
    deliver: async (i: number) => {
      requests[i].answer();
      await flush();
    },
  };
}

const tab = () => useWorkspaceStore.getState().editorTabs.find((t) => t.path === PATH);

/** Close asks before it drops unsaved text: count the prompts. */
async function closeAsks(): Promise<boolean> {
  dialogConfirmMock.mockReset();
  dialogConfirmMock.mockResolvedValue(null); // the user keeps the tab
  await useWorkspaceStore.getState().confirmCloseTab(PATH);
  return dialogConfirmMock.mock.calls.length === 1;
}

beforeEach(() => {
  dialogConfirmMock.mockReset();
  useUIStore.getState().setWsConnected(true, ROOT);
  useWorkspaceStore.setState({ fileTree: [], editorTabs: [], activeTabPath: null });
  useWorkspaceStore.getState().openTab(PATH, 'on disk', 'markdown');
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('overlapping saves of one tab', () => {
  it('save A, save B, edit back to A, late answer of A: the tab stays dirty and disk ends at B', async () => {
    const server = fakeServer();
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'A');
    const saveA = ws.saveTab(PATH);
    ws.markDirty(PATH, 'B');
    const saveB = ws.saveTab(PATH);
    ws.markDirty(PATH, 'A');

    await server.deliver(0);

    // B is still to be written: text A is not what the disk will hold.
    expect(tab()).toMatchObject({ content: 'A', isDirty: true });
    expect(await closeAsks()).toBe(true);

    await server.deliver(1);
    await Promise.all([saveA, saveB]);

    expect(server.disk.text).toBe('B');
    expect(tab()).toMatchObject({ content: 'A', originalContent: 'B', isDirty: true });
    expect(await closeAsks()).toBe(true);
  });

  it('never lets an older write reach the disk after a newer one', async () => {
    const server = fakeServer();
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'A');
    const saveA = ws.saveTab(PATH);
    ws.markDirty(PATH, 'B');
    const saveB = ws.saveTab(PATH);

    // B is sent only once A is answered, so it cannot overtake A.
    expect(server.sent()).toEqual(['A']);
    await server.deliver(0);
    expect(server.sent()).toEqual(['A', 'B']);
    await server.deliver(1);
    await Promise.all([saveA, saveB]);

    expect(server.disk.text).toBe('B');
    expect(tab()).toMatchObject({ content: 'B', originalContent: 'B', isDirty: false });
  });

  it('orders tree and search saves as writes to one file, even across a reopen', async () => {
    const server = fakeServer();
    const ws = useWorkspaceStore.getState();
    ws.openTab('./notes.txt', 'on disk', 'plaintext');
    ws.markDirty('./notes.txt', 'tree edit');
    const treeSave = ws.saveTab('./notes.txt');
    ws.closeTab('./notes.txt');
    ws.openTab('notes.txt', 'on disk', 'plaintext');
    ws.markDirty('notes.txt', 'search edit');
    const searchSave = ws.saveTab('notes.txt');

    // Let the search write land first if the client sent both. The slow
    // tree write would then replace a file the reopened tab says is clean.
    if (server.sent().length === 2) {
      await server.deliver(1);
      await server.deliver(0);
    } else {
      await server.deliver(0);
      await server.deliver(1);
    }
    await Promise.all([treeSave, searchSave]);
    expect(server.disk.text).toBe('search edit');
    expect(useWorkspaceStore.getState().editorTabs.find((t) => t.path === 'notes.txt')).toMatchObject({
      path: 'notes.txt', content: 'search edit', originalContent: server.disk.text, isDirty: false,
    });
  });

  it('does not merge paths with meaningful POSIX differences', () => {
    const ws = useWorkspaceStore.getState();
    const distinct = ['a/b', 'a\\b', 'a/B', 'a/link/../b', '/a/b'];
    distinct.forEach((path) => ws.openTab(path, path, 'plaintext'));
    ws.openTab('./a//./b', 'same file', 'plaintext');
    expect(useWorkspaceStore.getState().editorTabs.map((t) => t.path)).toEqual([PATH, ...distinct]);
    expect(useWorkspaceStore.getState().activeTabPath).toBe('a/b');
  });

  it('a save answered after its tab closed never acknowledges the tab opened again', async () => {
    const server = fakeServer();
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'A');
    const saveA = ws.saveTab(PATH);

    ws.closeTab(PATH);
    ws.openTab(PATH, 'on disk', 'markdown');
    ws.markDirty(PATH, 'A');
    await server.deliver(0);
    await saveA;

    // The new opening did not save anything: it is not marked clean.
    expect(tab()).toMatchObject({ content: 'A', originalContent: 'on disk', isDirty: true });
    expect(await closeAsks()).toBe(true);
  });

  it('a save of the reopened tab waits for the write of the closed one', async () => {
    const server = fakeServer();
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'old opening');
    const first = ws.saveTab(PATH);
    ws.closeTab(PATH);
    ws.openTab(PATH, 'on disk', 'markdown');
    ws.markDirty(PATH, 'new opening');
    const second = ws.saveTab(PATH);

    expect(server.sent()).toEqual(['old opening']);
    await server.deliver(0);
    await server.deliver(1);
    await Promise.all([first, second]);

    expect(server.disk.text).toBe('new opening');
    expect(tab()).toMatchObject({ content: 'new opening', originalContent: 'new opening', isDirty: false });
  });

  it('every save names the root of its tab', async () => {
    const server = fakeServer();
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'A');
    const saving = ws.saveTab(PATH);
    await server.deliver(0);
    await saving;
    expect((globalThis.fetch as unknown as { mock: { calls: [string, RequestInit][] } }).mock.calls[0][1].body)
      .toContain(`"root":"${ROOT}"`);
  });
});
