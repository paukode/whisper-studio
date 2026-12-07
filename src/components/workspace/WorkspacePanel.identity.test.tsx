import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

// Which folder supplied the bytes. A read, a re-read and a file search name a
// path relative to a root; the server answers for the folder connected when
// the request reaches it. These tests hold requests in flight while the tab
// closes, opens again, or another folder connects, and check that no answer
// lands in a tab or a cache entry it was not made for.
const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock('@/api/client', () => ({ get: getMock, post: vi.fn().mockResolvedValue({}), put: vi.fn() }));
vi.mock('@/api/workspace', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/workspace')>()),
  indexStatus: vi.fn(async () => ({ indexed: false, building: false })),
  openInDefaultApp: vi.fn(),
}));
vi.mock('./FileTree', () => ({
  FileTree: ({ onFileSelect }: { onFileSelect: (path: string) => void }) => (
    <button type="button" onClick={() => onFileSelect('docs/plan.txt')}>
      open plan
    </button>
  ),
}));
vi.mock('@/components/git/GitChangesPanel', () => ({ GitChangesPanel: () => null }));
vi.mock('./MonacoEditor', () => ({
  MonacoEditor: ({ content, filePath, onContentChange, onSave }: import('./MonacoEditor').MonacoEditorProps) => (
    <>
      <textarea aria-label="editor" value={content} onChange={(e) => onContentChange?.(e.target.value)} />
      <button type="button" onClick={() => onSave?.(filePath, content)}>Save editor</button>
    </>
  ),
}));

import { openFileTab } from '@/stores/workspaceTabReads';
import { useUIStore } from '@/stores/uiStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { WorkspacePanel } from './WorkspacePanel';

const ALPHA = '/projects/alpha';
const BETA = '/projects/beta';
const PATH = 'docs/plan.txt';

/**
 * The server: which folder is connected on its side, and what each folder
 * holds. `answerAt` says when a request is read: on 'arrival' (when it is
 * sent; its answer is then delayed in transit) or on 'release' (it reaches
 * the server only when the test releases it). A request that names a root
 * other than the connected folder gets 409 and no data, as the real server
 * does (server/workspace/routes/expected_root.py).
 */
function fakeServer(answerAt: 'arrival' | 'release') {
  const server = {
    connected: ALPHA,
    files: {
      [ALPHA]: { [PATH]: 'alpha text' } as Record<string, string>,
      [BETA]: { [PATH]: 'beta text' } as Record<string, string>,
    } as Record<string, Record<string, string>>,
    held: [] as Array<() => void>,
    reads: 0,
  };
  const serve = (url: string): unknown => {
    const q = new URL(url, 'http://x').searchParams;
    const root = q.get('root');
    if (root !== null && root !== server.connected) throw new Error('409 not the connected workspace');
    const folder = server.files[server.connected];
    if (url.startsWith('/api/workspace/search-files')) {
      const name = server.connected.split('/').pop();
      return { results: [{ path: `${name}-only/${q.get('q')}.txt` }] };
    }
    const path = (q.get('path') ?? '').replace(/^\.\//, ''); // same file on disk
    return { path, content: folder[path], size: folder[path].length };
  };
  getMock.mockImplementation((url: string) => {
    if (url.startsWith('/api/workspace/file')) server.reads += 1;
    return new Promise((resolve, reject) => {
      const run = () => {
        try {
          return { ok: true as const, value: serve(url) };
        } catch (err) {
          return { ok: false as const, err };
        }
      };
      const early = answerAt === 'arrival' ? run() : null;
      server.held.push(() => {
        const out = early ?? run();
        if (out.ok) resolve(out.value);
        else reject(out.err);
      });
    });
  });
  return server;
}

const flush = async () => {
  for (let i = 0; i < 6; i += 1) await Promise.resolve();
};

async function release(server: { held: Array<() => void> }, index: number) {
  await act(async () => {
    server.held[index]();
    await flush();
  });
}

function renderPanel(client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <QueryClientProvider client={client}>
      <WorkspacePanel />
    </QueryClientProvider>,
  );
}

const tabs = () => useWorkspaceStore.getState().editorTabs;

function refreshNotice(root: string, files: string[]) {
  act(() => {
    window.dispatchEvent(new CustomEvent('whisper-workspace-refresh', { detail: { root, dirs: [], files } }));
  });
}

beforeEach(() => {
  getMock.mockReset();
  useWorkspaceStore.setState({ fileTree: [], editorTabs: [], activeTabPath: null });
  act(() => useUIStore.getState().setWsConnected(true, ALPHA));
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('opens', () => {
  it('tree and search select one opening and keep its unsaved edits', async () => {
    const server = fakeServer('arrival');
    const tree = openFileTab(`./${PATH}`);
    await release(server, 0);
    await tree;
    const id = tabs()[0].instanceId;
    useWorkspaceStore.getState().markDirty(`./${PATH}`, 'still editing');
    const search = openFileTab(PATH);
    expect(server.reads).toBe(1);
    await search;

    expect(tabs()).toHaveLength(1);
    expect(tabs()[0]).toMatchObject({ path: PATH, instanceId: id, content: 'still editing', isDirty: true });
    expect(useWorkspaceStore.getState().activeTabPath).toBe(PATH);
  });

  it('only the later of two pending alias opens may supply content', async () => {
    const server = fakeServer('arrival');
    const tree = openFileTab(`./${PATH}`);
    server.files[ALPHA][PATH] = 'new on disk';
    const search = openFileTab(PATH);
    await release(server, 0);
    await tree;
    expect(tabs()).toEqual([]);
    await release(server, 1);
    await search;
    expect(tabs()).toHaveLength(1);
    expect(tabs()[0]).toMatchObject({ path: PATH, content: 'new on disk' });
  });

  it('keeps a dirty tree tab when search selects the same path in another workspace', async () => {
    const server = fakeServer('arrival');
    const ws = useWorkspaceStore.getState();
    ws.openTab(`./${PATH}`, 'original', 'plaintext');
    ws.markDirty(`./${PATH}`, 'alpha edit');
    useUIStore.getState().setWsConnected(true, BETA);
    server.connected = BETA;
    const search = openFileTab(PATH);
    expect(server.reads).toBe(0);
    await search;
    expect(tabs()).toHaveLength(1);
    expect(tabs()[0]).toMatchObject({ path: PATH, root: ALPHA, content: 'alpha edit', isDirty: true });
    await expect(ws.saveTab(PATH)).rejects.toThrow('not the connected workspace');
  });

  it('a close by the other spelling cancels a pending open before the tab exists', async () => {
    const server = fakeServer('arrival');
    const opening = openFileTab(PATH);
    useWorkspaceStore.getState().closeTab(`./${PATH}`);
    await release(server, 0);
    await opening;
    expect(tabs()).toEqual([]);
  });

  it('a stale open cannot reopen a closed tab', async () => {
    const server = fakeServer('arrival');
    renderPanel();
    fireEvent.click(screen.getByText('open plan'));
    fireEvent.click(screen.getByText('open plan'));
    await release(server, 1);
    expect(tabs()).toHaveLength(1);

    act(() => useWorkspaceStore.getState().closeTab(PATH));
    await release(server, 0);

    expect(tabs()).toEqual([]);
  });
});

describe('re-reads', () => {
  it.each(['edited', 'unchanged'] as const)(
    'a watcher snapshot from before a save cannot replace the %s text on the next save', async (mode) => {
      const server = fakeServer('arrival');
      const write = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
        expect(url).toBe('/api/workspace/write');
        expect(init?.method).toBe('POST');
        const body = JSON.parse(String(init?.body));
        expect(body).toMatchObject({ root: ALPHA, path: PATH });
        server.files[body.root][body.path] = body.content;
        return new Response('{}');
      });
      const ws = useWorkspaceStore.getState();
      ws.openTab(PATH, server.files[ALPHA][PATH], 'plaintext');
      renderPanel();
      server.files[ALPHA][PATH] = 'old watcher snapshot';
      refreshNotice(ALPHA, [PATH]);

      const saved = mode === 'edited' ? 'my saved work' : 'alpha text';
      if (mode === 'edited') act(() => ws.markDirty(PATH, saved));
      await act(() => ws.saveTab(PATH));
      expect(server.files[ALPHA][PATH]).toBe(saved);
      await release(server, 0);
      const afterRead = tabs()[0];
      await act(() => ws.saveTab(PATH));
      expect(write).toHaveBeenCalledTimes(2);
      expect(server.files[ALPHA][PATH]).toBe(saved);
      expect(afterRead).toMatchObject({ content: saved, originalContent: saved, isDirty: false });

      server.files[ALPHA][PATH] = 'later external edit';
      refreshNotice(ALPHA, [PATH]);
      await release(server, 1);
      expect(tabs()[0].content).toBe('later external edit');
    },
  );

  it.each(['external edit', 'dirty buffer'] as const)(
    'a notice during an unacknowledged write preserves the %s', async (mode) => {
      const server = fakeServer('arrival');
      let acknowledge!: () => void;
      const ack = new Promise<void>((resolve) => { acknowledge = resolve; });
      const write = vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
        expect(url).toBe('/api/workspace/write');
        const body = JSON.parse(String(init?.body));
        expect(body).toMatchObject({ root: ALPHA, path: PATH });
        server.files[body.root][body.path] = body.content;
        await ack;
        return new Response('{}');
      });
      useWorkspaceStore.getState().openTab(`./${PATH}`, server.files[ALPHA][PATH], 'plaintext');
      renderPanel();
      const editor = screen.getByLabelText('editor');
      const save = screen.getByText('Save editor');
      fireEvent.change(editor, { target: { value: 'submitted' } });
      fireEvent.click(save);
      expect(server.files[ALPHA][PATH]).toBe('submitted');

      server.files[ALPHA][PATH] = 'external work';
      refreshNotice(ALPHA, [PATH]);
      refreshNotice(ALPHA, [`./${PATH}`]);
      if (mode === 'dirty buffer') fireEvent.change(editor, { target: { value: 'still typing' } });
      expect(server.reads).toBe(0);
      await act(async () => acknowledge());

      if (mode === 'dirty buffer') {
        expect(server.reads).toBe(0);
        expect(tabs()[0]).toMatchObject({ content: 'still typing', originalContent: 'submitted', isDirty: true });
      } else {
        expect(server.reads).toBe(1);
        await release(server, 0);
        expect(editor).toHaveValue('external work');
        expect(tabs()[0]).toMatchObject({ originalContent: 'external work', isDirty: false });
        await act(async () => fireEvent.click(save));
      }
      expect(write).toHaveBeenCalledTimes(1);
      expect(server.files[ALPHA][PATH]).toBe('external work');
    },
  );

  it.each(['succeeds', 'fails'] as const)(
    'a pending first refresh cannot steal the third refresh after the second %s', async (outcome) => {
      const server = fakeServer('arrival');
      useWorkspaceStore.getState().openTab(PATH, 'initial', 'plaintext');
      renderPanel();
      server.files[ALPHA][PATH] = 'first';
      refreshNotice(ALPHA, [PATH]);
      server.files[ALPHA][PATH] = 'second';
      if (outcome === 'fails') server.connected = BETA; // the server refuses the expected root
      refreshNotice(ALPHA, [PATH]);
      await release(server, 1);
      const beforeThird = outcome === 'fails' ? 'initial' : 'second';
      expect(tabs()[0].content).toBe(beforeThird);

      server.connected = ALPHA;
      server.files[ALPHA][PATH] = 'third';
      refreshNotice(ALPHA, [PATH]);
      await release(server, 0);
      expect(tabs()[0].content).toBe(beforeThird);
      await release(server, 2);
      expect(tabs()[0]).toMatchObject({ content: 'third', originalContent: 'third', isDirty: false });
    },
  );

  it('a stale re-read cannot overwrite the tab opened again at the same path', async () => {
    const server = fakeServer('arrival');
    server.files[ALPHA][PATH] = 'v1';
    renderPanel();
    fireEvent.click(screen.getByText('open plan'));
    await release(server, 0);
    expect(tabs()[0].content).toBe('v1');

    // The file changes; its re-read is read now and answered late.
    server.files[ALPHA][PATH] = 'v2';
    refreshNotice(ALPHA, [PATH]);
    act(() => useWorkspaceStore.getState().closeTab(PATH));
    server.files[ALPHA][PATH] = 'v3';
    fireEvent.click(screen.getByText('open plan'));
    await release(server, 2);
    expect(tabs()[0].content).toBe('v3');

    await release(server, 1);

    expect(tabs()).toHaveLength(1);
    expect(tabs()[0]).toMatchObject({ content: 'v3', originalContent: 'v3', isDirty: false });
  });

  it('a change notice for folder A read after B connected never puts B bytes in A tab', async () => {
    const server = fakeServer('arrival');
    renderPanel();
    fireEvent.click(screen.getByText('open plan'));
    await release(server, 0);
    expect(tabs()[0]).toMatchObject({ root: ALPHA, content: 'alpha text' });

    // The connect of B has landed on the server; the client has not heard yet.
    server.connected = BETA;
    refreshNotice(ALPHA, [PATH]);
    await release(server, 1);

    expect(tabs()[0]).toMatchObject({ root: ALPHA, content: 'alpha text', originalContent: 'alpha text' });
  });

  it('a change notice for a folder that is no longer connected re-reads nothing', async () => {
    const server = fakeServer('arrival');
    renderPanel();
    act(() => useUIStore.getState().setWsConnected(true, BETA));
    server.connected = BETA;
    fireEvent.click(screen.getByText('open plan'));
    await release(server, 0);
    expect(tabs()[0]).toMatchObject({ root: BETA, content: 'beta text' });
    const readsBefore = server.reads;

    refreshNotice(ALPHA, [PATH]);
    await act(flush);

    expect(server.reads).toBe(readsBefore);
  });
});

describe('file search', () => {
  it('a search for A answered after B connected never fills the cache entry of A', async () => {
    const server = fakeServer('release');
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000 } } });
    renderPanel(client);

    fireEvent.change(screen.getByPlaceholderText('Search files...'), { target: { value: 'budget' } });
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350)); // the panel's debounce
    });
    expect(server.held).toHaveLength(1);

    // B connects before A's search reaches the server.
    server.connected = BETA;
    act(() => useUIStore.getState().setWsConnected(true, BETA));
    await act(flush);
    await release(server, 1);
    expect(await screen.findByText('beta-only/budget.txt')).toBeTruthy();
    await release(server, 0);

    // Back to A while its entry would still be fresh.
    server.connected = ALPHA;
    act(() => useUIStore.getState().setWsConnected(true, ALPHA));
    await act(flush);
    expect(screen.queryByText('beta-only/budget.txt')).toBeNull();
    await release(server, server.held.length - 1);
    expect(await screen.findByText('alpha-only/budget.txt')).toBeTruthy();
    expect(screen.queryByText('beta-only/budget.txt')).toBeNull();
  });
});
