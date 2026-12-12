/**
 * Memory: a list of the assistant's memory files; a click opens one fact in
 * the same dialog with its header as fields over the rich editor. Save
 * writes the header back with every other header line kept, and leaving
 * with unsaved changes asks first.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryViewerModal } from './MemoryViewerModal';
import { useSessionStore } from '@/stores/sessionStore';
import { del, get, post, put } from '@/api/client';

type SessionRow = ReturnType<typeof useSessionStore.getState>['sessions'][number];
type Mock = ReturnType<typeof vi.fn>;

const LISTING = {
  has_project: true,
  tiers: [
    {
      scope: 'global',
      index: '',
      files: [
        {
          filename: 'user_role.md',
          name: 'User Role',
          description: 'payments engineer',
          type: 'user',
          scope: 'global',
          mtime: '2026-07-11T00:00:00+00:00',
          size: 120,
        },
      ],
    },
    {
      scope: 'project',
      index: '',
      files: [
        {
          filename: 'goals.md',
          name: 'Q3 Goals',
          description: 'ship the viewer',
          type: 'project',
          scope: 'project',
          mtime: '2026-07-11T00:00:00+00:00',
          size: 80,
        },
      ],
    },
  ],
};

const FILE =
  '---\nname: User Role\ndescription: payments engineer\ntype: user\noriginSessionId: abc-123\n---\nWorks on the **ledger**.\n';

vi.mock('@/api/client', () => ({
  get: vi.fn(),
  put: vi.fn(() => Promise.resolve({ saved: true })),
  post: vi.fn(() => Promise.resolve({ promoted: true })),
  del: vi.fn(() => Promise.resolve({ deleted: true })),
}));

/** The file on disk: GET reads it and PUT writes it, as the server does. */
let disk = FILE;

function serve(listing: unknown = LISTING) {
  (get as Mock).mockImplementation((url: string) =>
    Promise.resolve(url.startsWith('/api/memory?') ? listing : { content: disk }),
  );
  (put as Mock).mockImplementation((_url: string, body: { content: string }) => {
    disk = body.content;
    return Promise.resolve({ saved: true });
  });
}

function renderModal(props: Partial<React.ComponentProps<typeof MemoryViewerModal>> = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onClose = vi.fn();
  const view = render(
    <QueryClientProvider client={qc}>
      <MemoryViewerModal isOpen onClose={onClose} {...props} />
    </QueryClientProvider>,
  );
  return { ...view, qc, onClose: props.onClose ?? onClose };
}

const tab = (name: 'Global' | 'Project') =>
  screen.getByRole('button', { name: new RegExp(`^${name}`) }) as HTMLButtonElement;

async function listed() {
  await waitFor(() => expect(screen.getByText('User Role')).toBeTruthy());
}

/** Open the fact and wait for the editor to hold its body. */
async function openFact(name: string) {
  fireEvent.click(screen.getByText(name));
  await waitFor(() => expect(screen.getByText('ledger')).toBeTruthy());
}

/** Type at the end of the body, as a user would. */
function typeText(container: HTMLElement, text: string) {
  type Chain = { focus: (at: string) => Chain; insertContent: (t: string) => Chain; run: () => boolean };
  const prose = container.querySelector('.pm-prose') as HTMLElement & { editor?: { chain: () => Chain } };
  act(() => { prose.editor!.chain().focus('end').insertContent(text).run(); });
}

const saveButton = () => screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement;

beforeEach(() => {
  vi.clearAllMocks();
  disk = FILE;
  serve();
});

afterEach(() => useSessionStore.setState({ currentSessionId: null, sessions: [] }));

describe('MemoryViewerModal list', () => {
  it("asks for the memory of the session's folder", async () => {
    useSessionStore.setState({
      currentSessionId: 's1',
      sessions: [{ id: 's1', title: 'quiz', workspacePath: '/Users/me/code/quiz' } as SessionRow],
    });
    renderModal();
    await listed();
    expect(get).toHaveBeenCalledWith('/api/memory?folder=%2FUsers%2Fme%2Fcode%2Fquiz');
  });

  it('renders nothing when closed', () => {
    const { container } = render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryViewerModal isOpen={false} onClose={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(container.firstChild).toBeNull();
  });

  it('lists the global facts as rows with name, type and description', async () => {
    renderModal();
    await listed();
    expect(screen.getByText('payments engineer')).toBeTruthy();
    expect(screen.getByText('user')).toBeTruthy();
    expect(screen.queryByText('Q3 Goals')).toBeNull();
    expect(tab('Global').getAttribute('aria-pressed')).toBe('true');
    expect(tab('Global').textContent).toContain('1');
  });

  it('shows one short line for an empty tier', async () => {
    serve({ has_project: true, tiers: [{ ...LISTING.tiers[0], files: [] }, LISTING.tiers[1]] });
    renderModal();
    await waitFor(() => expect(screen.getByText('No global memories yet.')).toBeTruthy());
  });

  it('disables the project tab for a session with no folder', async () => {
    serve({ has_project: false, tiers: [LISTING.tiers[0]] });
    renderModal();
    await listed();
    expect(tab('Project').disabled).toBe(true);
    expect(tab('Project').title).toMatch(/no folder/);
  });
});

describe('MemoryViewerModal editor', () => {
  it('opens a fact with the header as fields and the body in the editor', async () => {
    renderModal();
    await listed();
    await openFact('User Role');
    expect((screen.getByLabelText('Name') as HTMLInputElement).value).toBe('User Role');
    expect((screen.getByLabelText('Description') as HTMLInputElement).value).toBe('payments engineer');
    expect((screen.getByLabelText('Type') as HTMLSelectElement).value).toBe('user');
    expect(screen.getByRole('heading', { name: 'User Role' })).toBeTruthy();
    // The header never shows in the body.
    expect(screen.queryByText(/originSessionId/)).toBeNull();
    expect(saveButton().disabled).toBe(true);
    expect(screen.queryByRole('button', { name: /promote to global/i })).toBeNull();
  });

  it('saves a changed field with the body as markdown and keeps the other header lines', async () => {
    renderModal();
    await listed();
    await openFact('User Role');
    fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'ledger lead: payments' } });
    expect(saveButton().disabled).toBe(false);
    fireEvent.click(saveButton());
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    const [url, body] = (put as Mock).mock.calls[0];
    expect(url).toBe('/api/memory/file');
    expect(body).toMatchObject({ scope: 'global', filename: 'user_role.md', folder: '' });
    expect(body.content).toBe(
      '---\nname: User Role\ndescription: ledger lead: payments\ntype: user\noriginSessionId: abc-123\n---\nWorks on the **ledger**.\n',
    );
    // The refetch after Save returns the text just written: the editor stays and shows Saved.
    const fileReads = () => (get as Mock).mock.calls.filter(([u]) => String(u).startsWith('/api/memory/file')).length;
    await waitFor(() => expect(fileReads()).toBe(2));
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('Saved'));
    expect((screen.getByLabelText('Description') as HTMLInputElement).value).toBe('ledger lead: payments');
    expect(saveButton().disabled).toBe(true);
  });

  it('saves a body change with the header unchanged', async () => {
    const { container } = renderModal();
    await listed();
    await openFact('User Role');
    typeText(container, ' More.');
    expect(saveButton().disabled).toBe(false);
    fireEvent.click(saveButton());
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    const { content } = (put as Mock).mock.calls[0][1];
    expect(content.startsWith('---\nname: User Role\ndescription: payments engineer\ntype: user\noriginSessionId: abc-123\n---\n')).toBe(true);
    expect(content).toContain('More.');
  });

  it('asks before Back drops unsaved changes', async () => {
    renderModal();
    await listed();
    await openFact('User Role');
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Role' } });
    fireEvent.click(screen.getByRole('button', { name: 'Back to list' }));
    expect(screen.getByText('Discard your changes?')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Keep editing' }));
    expect((screen.getByLabelText('Name') as HTMLInputElement).value).toBe('Role');
    fireEvent.click(screen.getByRole('button', { name: 'Back to list' }));
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    await listed();
    expect(screen.queryByLabelText('Name')).toBeNull();
    expect(put).not.toHaveBeenCalled();
  });

  it('asks before Escape closes with unsaved changes', async () => {
    const { onClose } = renderModal();
    await listed();
    await openFact('User Role');
    fireEvent.change(screen.getByLabelText('Type'), { target: { value: 'feedback' } });
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Discard' }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('goes back at once when nothing changed', async () => {
    renderModal();
    await listed();
    await openFact('User Role');
    fireEvent.click(screen.getByRole('button', { name: 'Back to list' }));
    await listed();
    expect(screen.queryByText('Discard your changes?')).toBeNull();
  });

  it('asks before it deletes, then deletes and shows the list', async () => {
    renderModal();
    await listed();
    await openFact('User Role');
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    expect(screen.getByText('Delete this memory?')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(del).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
    await waitFor(() =>
      expect(del).toHaveBeenCalledWith('/api/memory/file?scope=global&filename=user_role.md&folder='),
    );
    await waitFor(() => expect(screen.queryByLabelText('Name')).toBeNull());
  });

  it('offers promote on the project tab only', async () => {
    renderModal();
    await listed();
    fireEvent.click(tab('Project'));
    await waitFor(() => expect(screen.getByText('Q3 Goals')).toBeTruthy());
    await openFact('Q3 Goals');
    fireEvent.click(screen.getByRole('button', { name: /promote to global/i }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/api/memory/promote', { filename: 'goals.md', folder: '' }));
  });

  it('shows the file on disk again after a reopen', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = (isOpen: boolean) => (
      <QueryClientProvider client={qc}>
        <MemoryViewerModal isOpen={isOpen} onClose={vi.fn()} />
      </QueryClientProvider>
    );
    const { rerender } = render(view(true));
    await listed();
    await openFact('User Role');
    rerender(view(false));
    rerender(view(true));
    await listed();
    expect(screen.queryByRole('button', { name: 'Back to list' })).toBeNull();

    disk = FILE.replace('payments engineer', 'staff engineer');
    fireEvent.click(screen.getByText('User Role'));
    await waitFor(() => expect((screen.getByLabelText('Description') as HTMLInputElement).value).toBe('staff engineer'));
  });
});

describe('MemoryViewerModal backdrop', () => {
  it('closes on a genuine backdrop press', async () => {
    const { container, onClose } = renderModal();
    await listed();
    const overlay = container.querySelector('.settings-overlay') as HTMLElement;
    fireEvent.mouseDown(overlay);
    fireEvent.click(overlay);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('does not close when a selection starts inside and ends on the backdrop', async () => {
    const { container, onClose } = renderModal();
    await listed();
    const overlay = container.querySelector('.settings-overlay') as HTMLElement;
    fireEvent.mouseDown(screen.getByRole('heading', { name: 'Memory' }));
    fireEvent.click(overlay);
    expect(onClose).not.toHaveBeenCalled();
  });
});
