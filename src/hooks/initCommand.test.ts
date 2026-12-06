import { describe, it, expect, vi, beforeEach } from 'vitest';

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }));
vi.mock('@/api/client', () => ({ get: getMock }));

import { runInit } from './initCommand';
import { getChatStore } from '@/stores/sessionRuntimes';

const SID = 'sess-init';
const PATH = '/data/projects/northwind-1a2b3c4d/WHISPER.md';

describe('/init', () => {
  const addToast = vi.fn();
  const send = vi.fn();
  beforeEach(() => {
    getMock.mockReset();
    addToast.mockReset();
    send.mockReset().mockResolvedValue(true);
    getChatStore(SID).setState({ messages: [], isStreaming: false });
  });

  it('asks the model to create the file at its absolute path, and the bubble shows /init', async () => {
    getMock.mockResolvedValue({ content: '', exists: false, path: PATH });
    await runInit(SID, '/init', send, addToast);

    expect(getMock).toHaveBeenCalledWith('/api/whisper-md');
    const [prompt, opts] = send.mock.calls[0];
    expect(prompt).toContain(`${PATH}. The file does not exist yet, so create it.`);
    expect(prompt).toContain('Do not change any other file.');
    expect(prompt).not.toContain('The user adds');
    expect(opts).toEqual({ displayText: '/init', sessionId: SID, command: { name: 'init', note: '', path: PATH } });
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

  it('sends nothing without a connected project, or while a reply streams', async () => {
    getMock.mockResolvedValue({ content: '', exists: false });
    await runInit(SID, '/init', send, addToast);
    expect(send).not.toHaveBeenCalled();
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ message: expect.stringContaining('Connect a project folder') }));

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

  it('runs in a new window with no session yet: send makes the session', async () => {
    getMock.mockResolvedValue({ content: '', exists: false, path: PATH });
    await runInit(null, '/init', send, addToast);
    expect(send).toHaveBeenCalledWith(expect.stringContaining(PATH), {
      displayText: '/init',
      command: { name: 'init', note: '', path: PATH },
    });
  });

  it('sends nothing and says why when the path cannot be read', async () => {
    getMock.mockRejectedValue(new Error('Server error'));
    await runInit(SID, '/init', send, addToast);
    expect(send).not.toHaveBeenCalled();
    expect(addToast).toHaveBeenLastCalledWith(expect.objectContaining({ type: 'error' }));
  });
});
