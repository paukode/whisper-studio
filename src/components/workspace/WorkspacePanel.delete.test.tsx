import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { get, post } from '@/api/client';
import { DialogHost } from '@/components/common/Dialog';
import { useUIStore } from '@/stores/uiStore';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { WorkspacePanel } from './WorkspacePanel';

vi.mock('@/api/client', () => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock('@/components/git/GitChangesPanel', () => ({ GitChangesPanel: () => null }));
vi.mock('./MonacoEditor', () => ({
  MonacoEditor: ({ content, onContentChange }: { content: string; onContentChange: (s: string) => void }) => (
    <textarea aria-label="editor" value={content} onChange={(e) => onContentChange(e.target.value)} />
  ),
}));

const file = { path: './notes.txt', name: 'notes.txt', type: 'file' };
const readFile = vi.fn<() => Promise<{ content: string }>>();

beforeEach(() => {
  let exists = true;
  readFile.mockReset().mockResolvedValue({ content: 'saved' });
  vi.mocked(get).mockImplementation(async (url) => {
    if (url.startsWith('/api/workspace/list-dir?')) return { entries: exists ? [file] : [] };
    if (url.startsWith('/api/workspace/file?')) return readFile();
    return {}; // index status
  });
  vi.mocked(post).mockImplementation(async (url) => {
    if (url === '/api/workspace/delete') exists = false;
    return {}; // also accepts the success notification
  });
  useWorkspaceStore.setState({ editorTabs: [], activeTabPath: null, fileTree: [] });
  useUIStore.setState({ dialogStack: [] });
  useUIStore.getState().setWsConnected(true, '/projects/current');
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});

afterEach(() => {
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

async function renderTree() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <WorkspacePanel />
      <DialogHost />
    </QueryClientProvider>,
  );
  return screen.findByRole('button', { name: 'File: notes.txt' });
}

function deleteFromTree(row: HTMLElement) {
  fireEvent.contextMenu(row);
  fireEvent.click(screen.getByText('Delete'));
  expect(window.confirm).toHaveBeenCalledWith('Delete notes.txt?');
  expect(post).toHaveBeenCalledWith('/api/workspace/delete', { path: file.path });
}

it('closes the clean tab for the deleted tree entry', async () => {
  const row = await renderTree();
  fireEvent.doubleClick(row);
  expect(await screen.findByRole('tab')).toHaveAttribute('title', 'notes.txt');
  deleteFromTree(row);
  await screen.findByText('No files found');
  expect(screen.queryByRole('tab')).toBeNull();
});

it.each(['Cancel', 'Discard'])('honors %s in the dirty-tab prompt after Delete', async (choice) => {
  const row = await renderTree();
  fireEvent.doubleClick(row);
  fireEvent.change(await screen.findByLabelText('editor'), { target: { value: 'unsaved notes' } });
  deleteFromTree(row);
  const dialog = await screen.findByRole('dialog', { name: 'Discard unsaved changes?' });
  fireEvent.click(within(dialog).getByRole('button', { name: choice }));
  await screen.findByText('No files found');
  expect(screen.queryByRole('dialog')).toBeNull();
  if (choice === 'Cancel') expect(screen.getByLabelText('editor')).toHaveValue('unsaved notes');
  else expect(screen.queryByRole('tab')).toBeNull();
});

it('does not offer to discard a same-name tab kept from another folder', async () => {
  const row = await renderTree();
  fireEvent.doubleClick(row);
  fireEvent.change(await screen.findByLabelText('editor'), { target: { value: 'work from the first folder' } });
  act(() => useUIStore.getState().setWsConnected(true, '/projects/second'));
  deleteFromTree(await screen.findByRole('button', { name: 'File: notes.txt' }));
  await screen.findByText('No files found');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByLabelText('editor')).toHaveValue('work from the first folder');
});

it('ignores a file GET that arrives after its tree entry was deleted', async () => {
  let release!: () => void;
  readFile.mockImplementationOnce(() => new Promise((resolve) => {
    release = () => resolve({ content: 'deleted text' });
  }));
  const row = await renderTree();
  fireEvent.doubleClick(row);
  expect(readFile).toHaveBeenCalledOnce();
  deleteFromTree(row);
  await screen.findByText('No files found');
  await act(async () => release());
  expect(screen.queryByRole('tab')).toBeNull();
});
