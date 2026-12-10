import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

// The panel with its heavy children replaced: the tree, the git panel and the
// two Monaco hosts. The stand-ins show what they were given.
const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock('@/api/client', () => ({ get: getMock, post: vi.fn(), put: vi.fn() }));
vi.mock('@/api/workspace', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/workspace')>()),
  indexStatus: vi.fn(async () => ({ indexed: false, building: false })),
  openInDefaultApp: vi.fn(),
}));
vi.mock('./FileTree', () => ({ FileTree: () => <div data-testid="file-tree" /> }));
vi.mock('@/components/git/GitChangesPanel', () => ({ GitChangesPanel: () => null }));
vi.mock('./MonacoEditor', () => ({
  MonacoEditor: ({ content, onContentChange }: { content: string; onContentChange: (c: string) => void }) => (
    <textarea aria-label="editor" value={content} onChange={(e) => onContentChange(e.target.value)} />
  ),
}));
vi.mock('./DiffViewer', () => ({
  DiffViewer: ({ original, modified }: { original: string; modified: string }) => (
    <div data-testid="diff">
      <pre data-testid="diff-saved">{original}</pre>
      <pre data-testid="diff-edited">{modified}</pre>
    </div>
  ),
}));

import { useUIStore } from '@/stores/uiStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { WorkspacePanel } from './WorkspacePanel';

const ALPHA = '/projects/alpha';
const BETA = '/projects/beta';

function renderPanel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <WorkspacePanel />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  getMock.mockReset();
  useWorkspaceStore.setState({ fileTree: [], editorTabs: [], activeTabPath: null });
  act(() => useUIStore.getState().setWsConnected(true, ALPHA));
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('WorkspacePanel file search', () => {
  it('searches again in the folder connected now, with the same query', async () => {
    // The server searches the folder that is connected when the request lands.
    getMock.mockImplementation(async () => {
      const folder = useUIStore.getState().wsPath.split('/').pop();
      return { results: [{ path: `${folder}-only/budget.txt` }] };
    });
    renderPanel();

    fireEvent.change(screen.getByPlaceholderText('Search files...'), { target: { value: 'budget' } });
    expect(await screen.findByText('alpha-only/budget.txt')).toBeTruthy();

    act(() => useUIStore.getState().setWsConnected(true, BETA));

    expect(await screen.findByText('beta-only/budget.txt')).toBeTruthy();
    expect(screen.queryByText('alpha-only/budget.txt')).toBeNull();
  });
});

describe('WorkspacePanel dirty-tab diff control', () => {
  const PATH = 'src/app.py';

  function openEdited() {
    const ws = useWorkspaceStore.getState();
    ws.openTab(PATH, 'saved line\n', 'python');
    ws.markDirty(PATH, 'edited line\n');
  }

  it('shows the saved text against the edited text, then the editor with the edits kept', () => {
    openEdited();
    renderPanel();
    expect(screen.getByLabelText('editor')).toHaveValue('edited line\n');

    fireEvent.click(screen.getByTitle('Show diff'));

    expect(screen.queryByLabelText('editor')).toBeNull();
    expect(screen.getByTestId('diff-saved').textContent).toBe('saved line\n');
    expect(screen.getByTestId('diff-edited').textContent).toBe('edited line\n');

    fireEvent.click(screen.getByTitle('Show source'));

    expect(screen.queryByTestId('diff')).toBeNull();
    expect(screen.getByLabelText('editor')).toHaveValue('edited line\n');
    expect(useWorkspaceStore.getState().editorTabs[0]).toMatchObject({
      content: 'edited line\n',
      originalContent: 'saved line\n',
      isDirty: true,
    });
  });

  it('goes back to the editor when the tab has no unsaved text left', () => {
    openEdited();
    renderPanel();
    fireEvent.click(screen.getByTitle('Show diff'));
    expect(screen.getByTestId('diff')).toBeTruthy();

    // The file on disk now holds the text of the tab (a save, or a re-read).
    act(() => useWorkspaceStore.getState().refreshTabContent(PATH, 'edited line\n'));

    expect(screen.queryByTestId('diff')).toBeNull();
    expect(screen.getByLabelText('editor')).toHaveValue('edited line\n');
    // A later edit opens in the editor, not in a diff the user left behind.
    act(() => useWorkspaceStore.getState().markDirty(PATH, 'edited again\n'));
    expect(screen.queryByTestId('diff')).toBeNull();
    expect(screen.getByLabelText('editor')).toHaveValue('edited again\n');
  });
});

describe('WorkspacePanel Show diff on a tab that is not active', () => {
  const A = 'src/a.py';
  const B = 'src/b.py';

  it('opens the comparison of that tab at once, and Show source brings its unsaved text back', () => {
    const ws = useWorkspaceStore.getState();
    ws.openTab(B, 'b saved\n', 'python');
    ws.markDirty(B, 'b unsaved\n');
    ws.openTab(A, 'a saved\n', 'python');
    expect(useWorkspaceStore.getState().activeTabPath).toBe(A);
    renderPanel();
    expect(screen.getByLabelText('editor')).toHaveValue('a saved\n');

    // Only B is dirty, so the one Show diff button is on the tab of B.
    fireEvent.click(screen.getByTitle('Show diff'));

    expect(useWorkspaceStore.getState().activeTabPath).toBe(B);
    expect(screen.getByTestId('diff-saved').textContent).toBe('b saved\n');
    expect(screen.getByTestId('diff-edited').textContent).toBe('b unsaved\n');

    fireEvent.click(screen.getByTitle('Show source'));

    expect(screen.queryByTestId('diff')).toBeNull();
    expect(screen.getByLabelText('editor')).toHaveValue('b unsaved\n');
    const tabs = useWorkspaceStore.getState().editorTabs;
    expect(tabs.find((t) => t.path === B)).toMatchObject({
      content: 'b unsaved\n',
      originalContent: 'b saved\n',
      isDirty: true,
    });
    expect(tabs.find((t) => t.path === A)).toMatchObject({
      content: 'a saved\n',
      originalContent: 'a saved\n',
      isDirty: false,
    });
  });
});
