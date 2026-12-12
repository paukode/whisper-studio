/**
 * Project memory: the rich text editor for the WHISPER.md of the session's
 * folder. It opens only for a session in a folder, saves markdown to that
 * folder's file, asks before it drops unsaved changes, and offers no Save
 * when the file could not be read.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryEditorModal } from './MemoryEditorModal';
import { useSessionStore } from '@/stores/sessionStore';

type SessionRow = ReturnType<typeof useSessionStore.getState>['sessions'][number];
import { ApiError } from '@/types/api';
import { get, put } from '@/api/client';

vi.mock('@/api/client', () => ({
  get: vi.fn(() => Promise.resolve({ content: '# Rules\n\nUse pnpm.', path: '/Users/me/.whisper/rules/quiz/WHISPER.md' })),
  put: vi.fn(() => Promise.resolve({ saved: true })),
}));

const FOLDER = '/Users/me/code/quiz';

function inFolder(folder: string) {
  useSessionStore.setState({
    currentSessionId: 's1',
    sessions: [{ id: 's1', title: 'quiz', workspacePath: folder } as SessionRow],
  });
}

function renderModal(onClose = vi.fn()) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={qc}>
      <MemoryEditorModal isOpen onClose={onClose} />
    </QueryClientProvider>,
  );
  return { ...view, onClose };
}

async function loaded() {
  await waitFor(() => expect(screen.getByRole('heading', { name: 'Rules' })).toBeTruthy());
}

/** Type at the end of the document, as a user would. */
function typeText(container: HTMLElement, text: string) {
  type Chain = { focus: (at: string) => Chain; insertContent: (t: string) => Chain; run: () => boolean };
  const prose = container.querySelector('.pm-prose') as HTMLElement & { editor?: { chain: () => Chain } };
  act(() => { prose.editor!.chain().focus('end').insertContent(text).run(); });
}

beforeEach(() => {
  vi.clearAllMocks();
  inFolder(FOLDER);
});

afterEach(() => useSessionStore.setState({ currentSessionId: null, sessions: [] }));

describe('MemoryEditorModal', () => {
  it('has nothing to edit for a session with no folder', () => {
    inFolder('');
    const { container } = renderModal();
    expect(container.firstChild).toBeNull();
    expect(get).not.toHaveBeenCalled();
  });

  it("reads the WHISPER.md of the session's folder as formatted text", async () => {
    renderModal();
    await loaded();
    expect(get).toHaveBeenCalledWith(`/api/whisper-md?folder=${encodeURIComponent(FOLDER)}`);
    expect(screen.getByText('/Users/me/.whisper/rules/quiz/WHISPER.md', { exact: false })).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('saves the change as markdown to the same folder', async () => {
    const { container } = renderModal();
    await loaded();
    typeText(container, ' More.');
    const save = screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;
    expect(save.disabled).toBe(false);
    fireEvent.click(save);
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    const [url, body] = (put as ReturnType<typeof vi.fn>).mock.calls[0];
    expect(url).toBe('/api/whisper-md');
    expect(body.folder).toBe(FOLDER);
    expect(body.content).toContain('# Rules');
    expect(body.content).toContain('More.');
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Saved'));
  });

  it('asks before it drops unsaved changes', async () => {
    const { container, onClose } = renderModal();
    await loaded();
    typeText(container, ' More.');
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByText('Discard your changes?')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Keep editing' }));
    expect(screen.queryByText('Discard your changes?')).toBeNull();
    fireEvent.keyDown(document, { key: 'Escape' });
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(put).not.toHaveBeenCalled();
  });

  it('closes at once when nothing changed', async () => {
    const { onClose } = renderModal();
    await loaded();
    fireEvent.click(screen.getByText('Close', { selector: 'button' }));
    expect(onClose).toHaveBeenCalled();
  });

  it('offers no Save when the file could not be read', async () => {
    (get as ReturnType<typeof vi.fn>).mockImplementationOnce(() => Promise.reject(new ApiError(500, 'disk error', '/api/whisper-md', 'GET')));
    renderModal();
    await waitFor(() => expect(screen.getByText(/Load failed: disk error/)).toBeTruthy());
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull();
  });

  it('does not close when a selection starts inside and ends on the backdrop', async () => {
    const { container, onClose } = renderModal();
    await loaded();
    const overlay = container.querySelector('.settings-overlay') as HTMLElement;
    fireEvent.mouseDown(screen.getByRole('heading', { name: 'Project memory' }));
    fireEvent.click(overlay);
    expect(onClose).not.toHaveBeenCalled();
  });
});
