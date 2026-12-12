import { describe, it, expect, vi, beforeEach } from 'vitest';

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock('@/api/client', () => ({ get: getMock }));

import { runInit } from './initCommand';
import { getChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import type { PendingApproval } from '@/stores/chatStore';

const APPROVAL = { cardId: 'c1', toolUseId: 'tu_ap', action: 'ws_edit_file', payload: {} } as unknown as PendingApproval;

const SID = 'sess-init';
const PATH = '/data/projects/northwind-1a2b3c4d/WHISPER.md';
const FOLDER = '/Users/me/code/northwind';
type SessionRow = ReturnType<typeof useSessionStore.getState>['sessions'][number];
const inFolder = (folder: string) =>
  useSessionStore.setState({ currentSessionId: null, sessions: [{ id: SID, title: 'n', workspacePath: folder } as SessionRow] });

describe('/init', () => {
  const addToast = vi.fn();
  const send = vi.fn();
  beforeEach(() => {
    getMock.mockReset();
    addToast.mockReset();
    send.mockReset().mockResolvedValue(true);
    getChatStore(SID).setState({
      messages: [], isStreaming: false, turnPhase: 'idle', currentApproval: null, approvalQueue: [],
    });
    inFolder(FOLDER);
  });

  it('asks the model to create the file at its absolute path, and the bubble shows /init', async () => {
    getMock.mockResolvedValue({ content: '', exists: false, path: PATH });
    await runInit(SID, '/init', send, addToast);

    expect(getMock).toHaveBeenCalledWith(`/api/whisper-md?folder=${encodeURIComponent(FOLDER)}`);
    const [prompt, opts] = send.mock.calls[0];
    expect(prompt).toContain(`${PATH}. The file does not exist yet, so create it.`);
    expect(prompt).toContain('Do not change any other file.');
    expect(prompt).not.toContain('The user adds');
    expect(opts).toEqual({
      displayText: '/init', sessionId: SID, onlyIfIdle: true, command: { name: 'init', note: '', path: PATH },
    });
  });

  it('asks the model to keep what the user wrote when the file exists, and passes the note', async () => {
    getMock.mockResolvedValue({ content: '# Northwind', exists: true, path: PATH });
    await runInit(SID, '/init  say how the export job runs ', send, addToast);

    const [prompt, opts] = send.mock.calls[0];
    expect(prompt).toContain(`Improve the project instructions file of this project: ${PATH}.`);
    expect(prompt).toContain('Keep what the user wrote.');
    expect(prompt.endsWith('The user adds: say how the export job runs')).toBe(true);
    expect(opts.displayText).toBe('/init  say how the export job runs');
  });

  it('sends nothing in a session with no folder, or while a reply streams', async () => {
    inFolder('');
    await runInit(SID, '/init', send, addToast);
    expect(getMock).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ message: expect.stringContaining('has a project folder') }));
    inFolder(FOLDER);

    getChatStore(SID).setState({ isStreaming: true });
    getMock.mockReset();
    await runInit(SID, '/init', send, addToast);
    expect(getMock).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
  });

  it('sends nothing when another turn started while the file path was read', async () => {
    let answer: (profile: unknown) => void = () => {};
    getMock.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const pending = runInit(SID, '/init', send, addToast);
    // A message the user sent meanwhile owns the session now.
    getChatStore(SID).setState({ isStreaming: true });
    answer({ content: '', exists: false, path: PATH });
    await pending;

    expect(send).not.toHaveBeenCalled();
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ message: expect.stringContaining('Wait for the reply') }));
  });

  it('records the command on the row, so a regenerate can build the request again', async () => {
    getMock.mockResolvedValue({ content: '', exists: false, path: PATH });
    await runInit(SID, '/init keep it short', send, addToast);
    expect(send.mock.calls[0][1].command).toEqual({ name: 'init', note: 'keep it short', path: PATH });
  });

  it('sends nothing in a new window with no session: it has no folder', async () => {
    await runInit(null, '/init', send, addToast);
    expect(getMock).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ message: expect.stringContaining('has a project folder') }));
  });

  it('sends nothing and says why when the path cannot be read', async () => {
    getMock.mockRejectedValue(new Error('Server error'));
    await runInit(SID, '/init', send, addToast);
    expect(send).not.toHaveBeenCalled();
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'error' }));
  });

  // /init never closes a card: a typed message would close it and continue
  // its paused turn, so /init refuses while one waits.
  it('sends nothing while an approval card waits, and keeps the card', async () => {
    getChatStore(SID).setState({ currentApproval: APPROVAL });
    await runInit(SID, '/init', send, addToast);
    expect(getMock).not.toHaveBeenCalled();
    expect(send).not.toHaveBeenCalled();
    expect(getChatStore(SID).getState().currentApproval).toBe(APPROVAL);
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ message: expect.stringContaining('waiting card') }));
  });

  it('sends nothing while a question card waits', async () => {
    getChatStore(SID).setState({
      messages: [
        { role: 'user', content: 'set it up', timestamp: 't0' },
        { role: 'assistant', content: 'Which DB?', timestamp: 't1', userQuestions: [{ question: 'Which DB?', options: ['a'], toolUseId: 'tu_q' }] },
      ],
    });
    await runInit(SID, '/init', send, addToast);
    expect(send).not.toHaveBeenCalled();
  });

  it('sends nothing when a turn paused on a card while the file path was read', async () => {
    let answer: (profile: unknown) => void = () => {};
    getMock.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const pending = runInit(SID, '/init', send, addToast);
    // A message sent meanwhile streamed, paused for approval and its stream
    // ended: nothing streams, but its card waits.
    getChatStore(SID).setState({ currentApproval: APPROVAL });
    answer({ content: '', exists: false, path: PATH });
    await pending;

    expect(send).not.toHaveBeenCalled();
    expect(getChatStore(SID).getState().currentApproval).toBe(APPROVAL);
  });

  it('sends nothing when a turn is still starting (a /file upload)', async () => {
    getChatStore(SID).getState().startTurn('starting');
    await runInit(SID, '/init', send, addToast);
    expect(send).not.toHaveBeenCalled();
    getChatStore(SID).getState().finishStream();
  });

  it('a new window that opened a chat while the path was read sends nothing', async () => {
    let answer: (profile: unknown) => void = () => {};
    getMock.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const pending = runInit(null, '/init', send, addToast);
    useSessionStore.setState({ currentSessionId: 'opened-meanwhile' });
    answer({ content: '', exists: false, path: PATH });
    await pending;
    expect(send).not.toHaveBeenCalled();
  });
});
