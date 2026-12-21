import { act, fireEvent, render, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { useSessionStore } from '@/stores/sessionStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import { useSettingsStore } from '@/stores/settingsStore';
import { useComposerAttachmentsStore } from '@/stores/composerAttachmentsStore';
import { awaitRecovery } from '@/stores/reconnectRecovery';
import { useSendQueueStore } from '@/stores/sendQueueStore';
import { editorOf, pressKey, typeInto } from '@/test/composer';
import { ChatInput } from './ChatInput';

const h = vi.hoisted(() => ({ send: vi.fn(), sendMidTurn: vi.fn(), abort: vi.fn(), stop: vi.fn() }));
vi.mock('@/hooks/useChatStream', () => ({ useChatStream: () => h }));
vi.mock('@/hooks/useChatInputMic', () => ({ useChatInputMic: () => ({ stop: h.stop }) }));
vi.mock('@/stores/reconnectRecovery', () => ({ awaitRecovery: vi.fn() }));

const A = 'draft-a';
const B = 'draft-b';
const original = { id: 'first', filename: 'original.txt' };
const later = { id: 'second', filename: 'new.txt' };

function renderComposer() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Composer() {
    const id = useSessionStore((s) => s.currentSessionId);
    return <ChatInput sessionId={id} />;
  }
  return render(<QueryClientProvider client={client}><ThemeProvider><Composer /></ThemeProvider></QueryClientProvider>);
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((res) => { resolve = res; });
  return { promise, resolve };
}

const select = (id: string) => act(() => useSessionStore.setState({ currentSessionId: id }));
const addChip = (id: string, chip: typeof original) => act(() =>
  useComposerAttachmentsStore.getState().update(id, (prev) => [...prev, chip]));

beforeEach(() => {
  h.send.mockReset().mockResolvedValue(true);
  h.sendMidTurn.mockReset();
  h.abort.mockClear();
  h.stop.mockClear();
  useSendQueueStore.setState({ bySession: {} });
  vi.mocked(awaitRecovery).mockReset().mockResolvedValue(true);
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => Response.json({}));
  useSessionStore.setState({ currentSessionId: A, liveSessions: {}, sessions: [] });
  useSettingsStore.setState({ models: [{ key: 'm', name: 'Model' }], selectedModel: 'm', needsLocalModel: false });
  getChatStore(A).getState().finishStream();
  useComposerAttachmentsStore.setState({ bySession: {} });
});
afterEach(() => vi.restoreAllMocks());

describe('a composer submit that waits', () => {
  it('takes only the submitted text and chips after recovery', async () => {
    const recovery = deferred<boolean>();
    vi.mocked(awaitRecovery).mockReturnValueOnce(recovery.promise);
    renderComposer();
    addChip(A, original);
    typeInto('first message');
    pressKey('Enter');
    typeInto('next draft');
    addChip(A, later);
    await act(async () => recovery.resolve(true));

    expect(h.send).toHaveBeenCalledWith('first message', expect.objectContaining({ attachmentIds: ['first'] }));
    expect(editorOf().getText()).toBe('next draft');
    expect(useComposerAttachmentsStore.getState().bySession[A]).toEqual([later]);
  });

  it('does not clear a replacement draft even if it has the same words', async () => {
    const recovery = deferred<boolean>();
    vi.mocked(awaitRecovery).mockReturnValueOnce(recovery.promise);
    renderComposer();
    typeInto('continue');
    pressKey('Enter');
    typeInto('something else');
    typeInto('continue');
    await act(async () => recovery.resolve(true));
    expect(h.send).toHaveBeenCalledTimes(1);
    expect(editorOf().getText()).toBe('continue');
  });

  it('restores a refused send in its own chat, not according to the visible draft', async () => {
    const response = deferred<boolean>();
    h.send.mockReturnValueOnce(response.promise);
    renderComposer();
    addChip(A, original);
    typeInto('for A');
    pressKey('Enter');
    await waitFor(() => expect(h.send).toHaveBeenCalledTimes(1));
    select(B);
    typeInto('only B');
    addChip(B, later);
    await act(async () => response.resolve(false));
    expect(editorOf().getText()).toBe('only B');
    select(A);
    expect(editorOf().getText()).toBe('for A');
    expect(useComposerAttachmentsStore.getState().bySession[A]).toEqual([original]);
  });

  it('restores a refused send next to a file added while it waited', async () => {
    const recovery = deferred<boolean>();
    vi.mocked(awaitRecovery).mockReturnValueOnce(recovery.promise);
    h.send.mockResolvedValueOnce(false);
    renderComposer();
    addChip(A, original);
    typeInto('hello');
    pressKey('Enter');
    addChip(A, later);
    await act(async () => recovery.resolve(true));
    await waitFor(() => expect(h.send).toHaveBeenCalledTimes(1));
    expect(h.send.mock.calls[0][1].attachmentIds).toEqual(['first']);
    expect(editorOf().getText()).toBe('hello');
    expect(useComposerAttachmentsStore.getState().bySession[A]).toEqual([original, later]);
  });

  it('does not restore over an edited draft when the visible chat is empty', async () => {
    const response = deferred<boolean>();
    h.send.mockReturnValueOnce(response.promise);
    renderComposer();
    typeInto('first message');
    pressKey('Enter');
    await waitFor(() => expect(h.send).toHaveBeenCalledTimes(1));
    typeInto('next question for A');
    select(B);
    await act(async () => response.resolve(false));
    select(A);
    expect(editorOf().getText()).toBe('next question for A');
  });

  it('queues a mid-turn message and keeps a newer draft and its files', async () => {
    getChatStore(A).getState().startTurn('streaming');
    renderComposer();
    typeInto('also check this');
    pressKey('Enter');
    typeInto('next question');
    addChip(A, later);
    await act(async () => {});
    // The message is queued (not folded into the turn); the newer draft the user
    // kept typing, and the file added after Enter, stay in the composer.
    expect(h.sendMidTurn).not.toHaveBeenCalled();
    expect(useSendQueueStore.getState().bySession[A]?.[0]?.text).toBe('also check this');
    expect(editorOf().getText()).toBe('next question');
    expect(useComposerAttachmentsStore.getState().bySession[A]).toEqual([later]);
  });

  it('waits for its own upload and ignores files added later or in another chat', async () => {
    const upload = deferred<Response>();
    vi.mocked(fetch).mockImplementation(async (url) => url === '/api/upload' ? upload.promise : Response.json({}));
    const { container } = renderComposer();
    fireEvent.change(container.querySelector('#fileInput')!, { target: { files: [new File(['A'], original.filename)] } });
    typeInto('read this');
    pressKey('Enter');
    addChip(A, later);
    select(B);
    addChip(B, { id: 'private', filename: 'only-b.txt' });
    typeInto('B draft');
    await act(async () => upload.resolve(Response.json({ attachments: [original] })));
    await waitFor(() => expect(h.send).toHaveBeenCalledWith('read this', expect.objectContaining({ attachmentIds: ['first'] })));
    expect(useComposerAttachmentsStore.getState().bySession[A]).toEqual([later]);
    expect(editorOf().getText()).toBe('B draft');
    expect(h.stop).not.toHaveBeenCalled();
  });
});
