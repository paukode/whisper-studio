/**
 * `/init` through the real send: what /api/chat gets for the command, and
 * for a Regenerate or an edit of its row (./chatStream/resend). The row
 * shows what the user typed. The model gets the whole instruction each time.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock('@/api/client', async (original) => ({ ...(await original<typeof import('@/api/client')>()), get: getMock }));
vi.mock('./chatStream/versions', () => ({ runVersionsCut: vi.fn().mockResolvedValue(true) }));

import { runInit } from './initCommand';
import { sendChatTurn } from './useChatStream';
import { resendUserMessage } from './chatStream/resend';
import { runVersionsCut } from './chatStream/versions';
import { registerStreamController, releaseStreamController } from './chatStream/streamControl';
import { dropRuntime, getChatStore, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { loadedSessions } from '@/test/loadedSessions';

const SID = 'sess-init-resend';
const PATH = '/data/projects/northwind-1a2b3c4d/WHISPER.md';
const TYPED = '/init say how the export job runs';

function emptySSEResponse(): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

describe('/init sent, then sent again', () => {
  let bodies: Array<Record<string, unknown>>;
  const chat = () => getChatStore(SID).getState();
  const turns = () => bodies.filter((b) => b.session_id === SID && typeof b.question === 'string');
  const rows = () => chat().messages.filter((m) => m.role === 'user');
  const addToast = vi.fn();
  /** What GET /api/whisper-md answers now. Other reads of the send get {}. */
  let profile: unknown;
  const profileReads = () => getMock.mock.calls.filter(([url]) => String(url).startsWith('/api/whisper-md?')).length;

  beforeEach(() => {
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    useSessionStore.setState({
      currentSessionId: SID,
      liveSessions: loadedSessions(SID),
      sessions: [{ id: SID, title: 'n', workspacePath: '/Users/me/code/northwind' } as ReturnType<typeof useSessionStore.getState>['sessions'][number]],
    });
    getMock.mockReset();
    getMock.mockImplementation(async (url: string) => (url.startsWith('/api/whisper-md?') ? profile : {}));
    addToast.mockReset();
    vi.mocked(runVersionsCut).mockClear();
    bodies = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (_url, init) => {
      bodies.push(JSON.parse(String(init?.body ?? '{}')));
      return emptySSEResponse();
    });
  });
  afterEach(() => vi.restoreAllMocks());

  it('a regenerate sends the same request, and the row still shows what the user typed', async () => {
    profile = { content: '', exists: false, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    expect(rows().map((m) => m.content)).toEqual([TYPED]);

    await resendUserMessage(chat().messages.findIndex((m) => m.role === 'user'));

    const [first, again] = turns();
    expect(first.question).toContain(`${PATH}. The file does not exist yet, so create it.`);
    expect(String(first.question).endsWith('The user adds: say how the export job runs')).toBe(true);
    expect(again.question).toBe(first.question);
    // The new version of the row is the short command, as the first was.
    const head = vi.mocked(runVersionsCut).mock.calls[0][2].new_head_id;
    expect(chat().messages.find((m) => m.id === head)?.content).toBe(TYPED);
    expect(rows().every((m) => m.content === TYPED)).toBe(true);
  });

  // The cut keeps the file here (its mock changes nothing, as when the user
  // edited WHISPER.md after the turn and the rewind skips it).
  it('a regenerate reads the project again: a file the cut keeps is improved, not created', async () => {
    profile = { content: '', exists: false, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    profile = { content: '# Northwind', exists: true, path: PATH };
    await resendUserMessage(0);

    const again = String(turns()[1].question);
    expect(again).toContain(`Improve the project instructions file of this project: ${PATH}.`);
    expect(again.endsWith('The user adds: say how the export job runs')).toBe(true);
  });

  it('an edit that is still /init sends the instruction with the new note', async () => {
    profile = { content: '# Northwind', exists: true, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    await resendUserMessage(0, '/init list the release steps');

    const again = String(turns()[1].question);
    expect(again).toContain(`Improve the project instructions file of this project: ${PATH}.`);
    expect(again.endsWith('The user adds: list the release steps')).toBe(true);
    expect(rows().slice(-1)[0]?.content).toBe('/init list the release steps');
  });

  it('an edit to other words is a plain message', async () => {
    profile = { content: '# Northwind', exists: true, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    const reads = profileReads();
    await resendUserMessage(0, 'Which commands does the project use?');

    expect(turns()[1].question).toBe('Which commands does the project use?');
    expect(profileReads()).toBe(reads);
    expect(rows().slice(-1)[0]?.command).toBeUndefined();
  });

  it.each([
    ['the server names no file', { content: '', exists: false }, 'has a project folder'],
    [
      'another project is connected',
      { content: '', exists: false, path: '/data/projects/tailspin-9f8e7d6c/WHISPER.md' },
      'another project folder',
    ],
  ])('a regenerate sends nothing and changes nothing when %s', async (_case, now, words) => {
    profile = { content: '', exists: false, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    const toast = vi.spyOn(useUIStore.getState(), 'addToast');
    profile = now;

    expect(await resendUserMessage(0)).toBe(false);

    expect(turns()).toHaveLength(1);
    expect(runVersionsCut).not.toHaveBeenCalled();
    expect(rows()).toHaveLength(1);
    expect(toast).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining(words) }));
  });

  it('a /init whose file path arrives after another turn started does not stop that turn', async () => {
    let answer: (read: unknown) => void = () => {};
    profile = new Promise((resolve) => { answer = resolve; });
    const pending = runInit(SID, '/init', sendChatTurn, addToast);

    // The user sends a message while the path is read: its stream is live.
    const newer = new AbortController();
    registerStreamController(SID, newer, { startsTurn: true });
    chat().addMessage({ role: 'user', content: 'What does the exporter do?', timestamp: 't1' });
    chat().startTurn('streaming');
    answer({ content: '', exists: false, path: PATH });
    await pending;

    expect(newer.signal.aborted).toBe(false);
    expect(turns()).toHaveLength(0);
    expect(rows().map((m) => m.content)).toEqual(['What does the exporter do?']);
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ message: expect.stringContaining('Wait for the reply') }));
    releaseStreamController(SID, newer);
  });

  // The cut undoes the removed turn's writes: the WHISPER.md the first /init
  // created is deleted again. The request is built after the cut, from the
  // project as the cut left it.
  it('a regenerate builds its request from the project after the cut', async () => {
    profile = { content: '', exists: false, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    // The first turn wrote the file; the cut deletes it.
    profile = { content: '# Northwind', exists: true, path: PATH };
    vi.mocked(runVersionsCut).mockImplementationOnce(async () => {
      profile = { content: '', exists: false, path: PATH };
      return true;
    });

    expect(await resendUserMessage(0)).toBe(true);

    const [first, again] = turns();
    expect(again.question).toBe(first.question);
    expect(String(again.question)).toContain(`${PATH}. The file does not exist yet, so create it.`);
    expect(String(again.question).endsWith('The user adds: say how the export job runs')).toBe(true);
  });

  it('a project switched during the cut sends nothing and keeps the new version row', async () => {
    profile = { content: '', exists: false, path: PATH };
    await runInit(SID, TYPED, sendChatTurn, addToast);
    vi.mocked(runVersionsCut).mockImplementationOnce(async () => {
      profile = { content: '', exists: false, path: '/data/projects/tailspin-9f8e7d6c/WHISPER.md' };
      return true;
    });

    expect(await resendUserMessage(0)).toBe(true);

    expect(turns()).toHaveLength(1);
    const head = vi.mocked(runVersionsCut).mock.calls[0][2].new_head_id;
    const row = chat().messages.find((m) => m.id === head);
    expect(row?.content).toBe(TYPED);
    expect(row?.command).toEqual({ name: 'init', note: 'say how the export job runs', path: PATH });
  });
});
