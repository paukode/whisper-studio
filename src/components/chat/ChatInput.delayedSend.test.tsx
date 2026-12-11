import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { NewSessionButton } from '@/components/layout/NewSessionButton';
import { MAX_ACTIVE_SESSIONS } from '@/hooks/useChatStream';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { useComposerAttachmentsStore } from '@/stores/composerAttachmentsStore';
import { markChannelDown, recoverOnReconnect, _resetRecoveries } from '@/stores/reconnectRecovery';
import { dropRuntime, getRuntime, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { editorOf, pressKey, typeInto } from '@/test/composer';
import type { Session } from '@/types/session';
import { ChatInput } from './ChatInput';

const A = 'sending-chat';
const B = 'other-chat';
function session(id: string): Session {
  return { id, title: id, createdAt: '', updatedAt: '', customTitle: false, generatedTitle: false,
    segments: [], speakerNames: {}, chatHistory: [] };
}

function mount(withNewSession = false) {
  function Composer() {
    return <>{withNewSession && <NewSessionButton />}<ChatInput sessionId={useSessionStore(s => s.currentSessionId)} /></>;
  }
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><ThemeProvider><Composer /></ThemeProvider></QueryClientProvider>);
}

const pick = (name: string) => fireEvent.change(document.querySelector('#fileInput')!, {
  target: { files: [new File(['file contents'], name)] },
});
const turn = vi.fn<() => Response | Promise<Response>>(() => new Response('data: {"text":"ok"}\n\ndata: [DONE]\n\n', {
  headers: { 'content-type': 'text/event-stream' },
}));
const upload = vi.fn(async (name: string) => Response.json({ attachments: [{ id: `id:${name}`, filename: name }] }));
const requests: Array<{ question: string; session_id: string; attachment_ids: string[] }> = [];
function occupySlots() {
  for (let i = 0; i < MAX_ACTIVE_SESSIONS; i++) getRuntime(`busy-${i}`).chat.getState().startTurn('streaming');
}

beforeEach(() => {
  for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
  useSessionStore.setState({ currentSessionId: A, sessions: [], liveSessions: { [A]: session(A), [B]: session(B) } });
  for (const id of [A, B]) getRuntime(id).hydrated = true;
  useComposerAttachmentsStore.setState({ bySession: {} });
  useUIStore.setState({ toasts: [], toastQueue: [] });
  useSettingsStore.setState({ models: [{ key: 'model', name: 'Model' }], selectedModel: 'model', needsLocalModel: false });
  requests.length = 0;
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (url, init) => {
    if (url === '/api/chat') {
      requests.push(JSON.parse(String(init?.body)));
      return turn();
    }
    if (url === '/api/upload') return upload(((init?.body as FormData).get('files') as File).name);
    if (url === `/api/sessions/${A}` && (!init?.method || init.method === 'GET')) return Response.json(session(A));
    return Response.json({ ok: true, indexes: [], agents: [] });
  });
});
afterEach(() => { _resetRecoveries(); vi.restoreAllMocks(); });

it('keeps the original text and file for retry when two Enters wait for recovery and the send is refused', async () => {
  occupySlots();
  mount();
  markChannelDown([A]);
  pick('original.txt');
  await screen.findByRole('button', { name: 'Remove original.txt' });
  typeInto('try this');
  pressKey('Enter');
  pressKey('Enter');
  await act(async () => recoverOnReconnect([A]));
  expect(useUIStore.getState().toasts.some(t => t.key === 'parallel-cap')).toBe(true);
  expect(requests).toHaveLength(0);
  expect(editorOf().getText()).toBe('try this');
  expect(screen.getByRole('button', { name: 'Remove original.txt' })).toBeVisible();

  dropRuntime('busy-0');
  pressKey('Enter');
  await waitFor(() => expect(requests).toEqual([expect.objectContaining({
    question: 'try this', attachment_ids: ['id:original.txt'], session_id: A,
  })]));
});

it('sends a delayed double Enter once, to A, without clearing B', async () => {
  mount();
  markChannelDown([A]);
  typeInto('private to A');
  pressKey('Enter');
  pressKey('Enter');
  await act(async () => useSessionStore.getState().switchSession(B));
  typeInto('draft in B');
  expect(requests).toHaveLength(0);
  await act(async () => recoverOnReconnect([A]));
  expect(requests).toEqual([expect.objectContaining({ question: 'private to A', session_id: A })]);
  expect(editorOf().getText()).toBe('draft in B');
});

it('does not send or restore a chip removed while the chat is reconnecting', async () => {
  turn.mockReturnValueOnce(Response.json({ error: 'busy' }, { status: 409 }));
  mount();
  markChannelDown([A]);
  pick('removed.txt');
  const remove = await screen.findByRole('button', { name: 'Remove removed.txt' });
  typeInto('retry just this');
  pressKey('Enter');
  fireEvent.click(remove);
  await act(async () => recoverOnReconnect([A]));
  expect(requests).toEqual([expect.objectContaining({ question: 'retry just this', attachment_ids: [] })]);
  expect(editorOf().getText()).toBe('retry just this');
  expect(screen.queryByText('removed.txt')).not.toBeInTheDocument();
});

function heldResponse() {
  let resolve!: (response: Response) => void;
  const promise = new Promise<Response>(r => { resolve = r; });
  return { promise, resolve };
}

it.each(['before', 'after'])('keeps the next draft when its upload finishes %s the welcome upload', async (order) => {
  useSessionStore.setState({ currentSessionId: null });
  const first = heldResponse(), next = heldResponse();
  upload.mockReturnValueOnce(first.promise).mockReturnValueOnce(next.promise);
  mount();
  pick('first.txt');
  typeInto('first message');
  pressKey('Enter');
  typeInto('next message');
  pick('next.txt');
  const finishNext = () => act(async () => next.resolve(Response.json({ attachments: [{ id: 'next', filename: 'next.txt' }] })));
  if (order === 'before') {
    await finishNext();
    await screen.findByRole('button', { name: 'Remove next.txt' });
  }
  await act(async () => first.resolve(Response.json({ attachments: [{ id: 'first', filename: 'first.txt' }] })));
  await waitFor(() => expect(requests).toHaveLength(1));
  const created = useSessionStore.getState().currentSessionId;
  expect(created).toBeTruthy();
  expect(requests[0]).toMatchObject({ question: 'first message', attachment_ids: ['first'], session_id: created });
  expect(editorOf().getText()).toBe('next message');
  if (order === 'after') {
    expect(screen.getByRole('button', { name: 'Cancel upload of next.txt' })).toBeVisible();
    await finishNext();
  }
  await screen.findByRole('button', { name: 'Remove next.txt' });
  pressKey('Enter');
  await waitFor(() => expect(requests[1]).toMatchObject({
    question: 'next message', attachment_ids: ['next'], session_id: created,
  }));
});

it('keeps a pending welcome upload with its send when New session opens another chat', async () => {
  useSessionStore.setState({ currentSessionId: null });
  const first = heldResponse();
  upload.mockReturnValueOnce(first.promise);
  mount(true);
  pick('original.txt');
  typeInto('use the attached file');
  pressKey('Enter');
  const owner = useSessionStore.getState().currentSessionId;
  pressKey('Enter'); // Same submission after the welcome composer has rebound.
  fireEvent.click(screen.getByRole('button', { name: 'New session' }));
  const manual = useSessionStore.getState().currentSessionId;
  const manualText = editorOf().getText();
  const manualHadFile = screen.queryByText('original.txt') !== null;
  typeInto('private draft');
  pick('private.txt');
  await screen.findByRole('button', { name: 'Remove private.txt' });
  expect(requests).toHaveLength(0);

  await act(async () => first.resolve(Response.json({ attachments: [{ id: 'original', filename: 'original.txt' }] })));
  await waitFor(() => expect(requests).toHaveLength(1));
  expect(requests[0]).toMatchObject({ question: 'use the attached file', attachment_ids: ['original'], session_id: owner });
  expect(owner).toBeTruthy();
  expect(manual).toBeTruthy();
  expect(owner).not.toBe(manual);
  expect(manualText).toBe('');
  expect(manualHadFile).toBe(false);
  expect(useSessionStore.getState().currentSessionId).toBe(manual);
  expect(editorOf().getText()).toBe('private draft');
  expect(screen.getByRole('button', { name: 'Remove private.txt' })).toBeVisible();
});

it('keeps a refused first message and its file available at the parallel limit', async () => {
  useSessionStore.setState({ currentSessionId: null });
  occupySlots();
  mount();
  pick('retry.txt');
  await screen.findByRole('button', { name: 'Remove retry.txt' });
  typeInto('keep this');
  pressKey('Enter');
  await waitFor(() => expect(useUIStore.getState().toasts.some(t => t.key === 'parallel-cap')).toBe(true));
  expect(requests).toHaveLength(0);
  expect(editorOf().getText()).toBe('keep this');
  expect(screen.getByRole('button', { name: 'Remove retry.txt' })).toBeVisible();
});

it('restores a first-send 409 to its created chat even when a different chat is selected', async () => {
  useSessionStore.setState({ currentSessionId: null });
  const reply = heldResponse();
  turn.mockReturnValueOnce(reply.promise);
  mount();
  pick('retry.txt');
  await screen.findByRole('button', { name: 'Remove retry.txt' });
  typeInto('keep this');
  pressKey('Enter');
  await waitFor(() => expect(requests).toHaveLength(1));
  const created = requests[0].session_id;
  expect(useSessionStore.getState().currentSessionId).toBe(created);
  await act(async () => useSessionStore.getState().switchSession(B));
  typeInto('B stays private');
  await act(async () => reply.resolve(Response.json({ error: 'busy' }, { status: 409 })));
  expect(editorOf().getText()).toBe('B stays private');
  expect(screen.queryByText('retry.txt')).not.toBeInTheDocument();
  await act(async () => useSessionStore.getState().switchSession(created));
  expect(editorOf().getText()).toBe('keep this');
  expect(screen.getByRole('button', { name: 'Remove retry.txt' })).toBeVisible();
});
