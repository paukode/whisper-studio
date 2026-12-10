import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

// A save acknowledges the text it sent, on the tab that sent it. What the
// user types while the request is in flight is not on disk: it stays dirty,
// and closing the tab still asks.
const { dialogConfirmMock } = vi.hoisted(() => ({ dialogConfirmMock: vi.fn() }));
vi.mock('./uiStore', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./uiStore')>()),
  dialogConfirm: dialogConfirmMock,
}));

import { useUIStore } from './uiStore';
import { useWorkspaceStore } from './workspaceStore';

const ROOT = '/projects/alpha';
const PATH = 'notes/todo.md';

/** A /api/workspace/write whose answer the test releases. */
function heldWrite() {
  let release!: (res: Response) => void;
  const sent: string[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
    sent.push(JSON.parse(String(init?.body)).content);
    return new Promise<Response>((resolve) => {
      release = resolve;
    });
  });
  return {
    sent,
    answer: (ok = true) =>
      release(
        new Response(JSON.stringify(ok ? { ok: true } : { error: 'disk full' }), {
          status: ok ? 200 : 500,
        }),
      ),
  };
}

const tab = () => useWorkspaceStore.getState().editorTabs.find((t) => t.path === PATH);

beforeEach(() => {
  dialogConfirmMock.mockReset();
  useUIStore.getState().setWsConnected(true, ROOT);
  useWorkspaceStore.setState({ fileTree: [], editorTabs: [], activeTabPath: null });
  useWorkspaceStore.getState().openTab(PATH, 'on disk', 'markdown');
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('workspaceStore.saveTab', () => {
  it('keeps text typed after the submit dirty, and closing still asks', async () => {
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'first edit');
    const write = heldWrite();

    const saving = ws.saveTab(PATH);
    ws.markDirty(PATH, 'first edit, then more');
    write.answer();
    await saving;

    expect(write.sent).toEqual(['first edit']);
    expect(tab()).toMatchObject({
      content: 'first edit, then more',
      originalContent: 'first edit',
      isDirty: true,
    });

    dialogConfirmMock.mockResolvedValue(null);
    await useWorkspaceStore.getState().confirmCloseTab(PATH);
    expect(dialogConfirmMock).toHaveBeenCalledTimes(1);
    expect(tab()?.content).toBe('first edit, then more');
  });

  it('marks the tab clean when nothing was typed during the save', async () => {
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'only edit');
    const write = heldWrite();

    const saving = ws.saveTab(PATH);
    write.answer();
    await saving;

    expect(tab()).toMatchObject({
      content: 'only edit',
      originalContent: 'only edit',
      isDirty: false,
    });
  });

  it('leaves a tab of the same path opened in another root alone', async () => {
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'alpha edit');
    const write = heldWrite();

    const saving = ws.saveTab(PATH);
    // The folder changes while the save is in flight, and the other folder's
    // file of the same relative path takes the tab's place.
    ws.closeTab(PATH);
    useUIStore.getState().setWsConnected(true, '/projects/beta');
    ws.openTab(PATH, 'beta on disk', 'markdown');
    ws.markDirty(PATH, 'beta edit');
    write.answer();
    await saving;

    expect(tab()).toMatchObject({
      root: '/projects/beta',
      content: 'beta edit',
      originalContent: 'beta on disk',
      isDirty: true,
    });
  });

  it('keeps the tab dirty when the save fails', async () => {
    const ws = useWorkspaceStore.getState();
    ws.markDirty(PATH, 'unsaved');
    const write = heldWrite();

    const saving = ws.saveTab(PATH);
    write.answer(false);

    await expect(saving).rejects.toThrow('disk full');
    expect(tab()).toMatchObject({ content: 'unsaved', originalContent: 'on disk', isDirty: true });
  });
});
