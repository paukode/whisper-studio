/**
 * Every cut of the transcript runs in one order: stop the stream, save and
 * wait for the save, ask what the cut undoes, ask the user only when some
 * changes cannot be undone, run the operation, then show what the server
 * stored. Cancel in the dialog changes nothing more.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const calls: string[] = [];

vi.mock('@/api/sessions', () => ({
  updateSession: vi.fn(async () => { calls.push('save'); return { ok: true }; }),
  previewVersions: vi.fn(),
  runVersionsOp: vi.fn(),
}));
vi.mock('./streamControl', () => ({ killSessionStream: vi.fn(() => { calls.push('kill'); }) }));
vi.mock('@/stores/uiStore', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/stores/uiStore')>()),
  dialogConfirm: vi.fn(),
}));

import * as sessionsApi from '@/api/sessions';
import { dropRuntime, getChatStore, getTranscriptionStore, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { dialogConfirm, useUIStore } from '@/stores/uiStore';
import type { ChatMessage } from '@/types/chat';
import type { Session } from '@/types/session';
import type { VersionsOpResult, VersionsPreview } from '@/types/versions';
import { killSessionStream } from './streamControl';
import { deleteLastReply, runVersionsCut, switchVersion } from './versions';

const SID = 'sess-versions';
const chat = () => getChatStore(SID).getState();
const row = (id: string, role: ChatMessage['role'], content: string): ChatMessage => ({
  id, role, content, timestamp: `2026-12-05T10:00:0${id.length}Z`,
});
const BEFORE = [row('u1', 'user', 'first'), row('a1', 'assistant', 'answer'), row('u2', 'user', 'second'), row('a2', 'assistant', 'reply')];

const preview = (blocked: VersionsPreview['blocked'] = []): VersionsPreview => ({ undo: [], redo: [], blocked });
const result = (over: Partial<VersionsOpResult['report']> = {}): VersionsOpResult => ({
  chat_history: BEFORE.slice(0, 2),
  forks: { u2: { pos: 1, count: 2, siblings: ['u2', 'u3'] } },
  history_rev: 7,
  report: { undone: [], redone: [], skipped: [], ...over },
});

beforeEach(() => {
  calls.length = 0;
  const live: Session = {
    id: SID, title: 'T', customTitle: false, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
    segments: [], chatHistory: [], speakerNames: {},
  };
  useSessionStore.setState({ currentSessionId: SID, liveSessions: { [SID]: live } });
  chat().setHistory(BEFORE, {}, 3);
  vi.mocked(sessionsApi.previewVersions).mockImplementation(async () => { calls.push('preview'); return preview(); });
  vi.mocked(sessionsApi.runVersionsOp).mockImplementation(async () => { calls.push('op'); return result(); });
  vi.mocked(dialogConfirm).mockImplementation(async () => { calls.push('dialog'); return true; });
  useUIStore.setState({ toasts: [], toastQueue: [] });
});

afterEach(() => {
  for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
  useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
  vi.clearAllMocks();
});

describe('a versions operation', () => {
  it('stops the stream and saves (with the version count) before it asks the server anything', async () => {
    expect(await runVersionsCut(SID, 'edit', { row_id: 'u2', new_head_id: 'u3' })).toBe(true);

    expect(calls).toEqual(['kill', 'save', 'preview', 'op']);
    expect(killSessionStream).toHaveBeenCalledWith(SID);
    const [, saved] = vi.mocked(sessionsApi.updateSession).mock.calls[0];
    expect(saved.historyRev).toBe(3);
    expect(saved.chatHistory).toEqual(BEFORE);
    expect(sessionsApi.previewVersions).toHaveBeenCalledWith(SID, 'edit', { row_id: 'u2', new_head_id: 'u3' });
    expect(sessionsApi.runVersionsOp).toHaveBeenCalledWith(SID, 'edit', { row_id: 'u2', new_head_id: 'u3' });
  });

  it('shows what the server stored, with its switchers and count, and the next save sends nothing', async () => {
    await runVersionsCut(SID, 'switch', { row_id: 'u2', to_head: 'u3' });

    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1']);
    expect(chat().forks).toEqual(result().forks);
    expect(chat().historyRev).toBe(7);
    expect(useSessionStore.getState().isSaved(SID)).toBe(true);
    expect(chat().versionsBusy).toBe(false);
  });

  it.each(['title', 'transcript', 'speaker'])('saves a %s edit made after the pre-switch save', async (field) => {
    let respond!: (value: VersionsOpResult) => void;
    vi.mocked(sessionsApi.runVersionsOp).mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
    const switching = switchVersion(SID, 'u2', 'u3');
    await vi.waitFor(() => expect(sessionsApi.runVersionsOp).toHaveBeenCalled());
    const segment = { id: 's1', speaker: 'Speaker 1', timestamp: 1, text: 'Meeting notes', edited: false };
    const transcript = getTranscriptionStore(SID).getState();
    if (field === 'title') useSessionStore.getState().updateSessionTitle(SID, 'Renamed', true);
    if (field === 'transcript') transcript.addSegment(segment);
    if (field === 'speaker') transcript.renameSpeaker('Speaker 1', 'Kim');
    respond(result());
    expect(await switching).toBe(true);

    expect(useSessionStore.getState().isSaved(SID)).toBe(false);
    await useSessionStore.getState().saveSession(SID);
    expect(sessionsApi.updateSession).toHaveBeenNthCalledWith(2, SID, expect.objectContaining({
      chatHistory: result().chat_history, historyRev: 7, title: field === 'title' ? 'Renamed' : 'T',
      segments: field === 'transcript' ? [segment] : [], speakerNames: field === 'speaker' ? { 'Speaker 1': 'Kim' } : {},
    }));
    expect(useSessionStore.getState().isSaved(SID)).toBe(true);
  });

  it('asks nothing when every change can be undone', async () => {
    await runVersionsCut(SID, 'delete', { row_id: 'u2' });
    expect(dialogConfirm).not.toHaveBeenCalled();
  });

  it('lists what cannot be undone, and Continue runs the operation', async () => {
    vi.mocked(sessionsApi.previewVersions).mockResolvedValue(
      preview([{ label: 'Bash', reason: 'A command cannot be undone.' }]),
    );
    expect(await runVersionsCut(SID, 'delete_reply', { row_id: 'u2' })).toBe(true);

    expect(dialogConfirm).toHaveBeenCalledWith(expect.objectContaining({
      title: 'Some changes cannot be undone',
      danger: true,
      confirmText: 'Continue',
    }));
    expect(sessionsApi.runVersionsOp).toHaveBeenCalledTimes(1);
  });

  it('Cancel in the dialog changes nothing more', async () => {
    vi.mocked(sessionsApi.previewVersions).mockResolvedValue(
      preview([{ label: 'DeleteFile', path: 'notes.md', reason: 'A deleted file cannot be restored.' }]),
    );
    vi.mocked(dialogConfirm).mockResolvedValue(null);
    const before = chat().messages;

    expect(await runVersionsCut(SID, 'switch', { row_id: 'u2', to_head: 'u3' })).toBe(false);

    expect(sessionsApi.runVersionsOp).not.toHaveBeenCalled();
    expect(chat().messages).toBe(before);
    expect(chat().historyRev).toBe(3);
    expect(chat().versionsBusy).toBe(false);
  });

  it('says which files it undid and restored, refreshes the workspace, and warns about skipped ones', async () => {
    vi.mocked(sessionsApi.runVersionsOp).mockResolvedValue(result({
      undone: ['a.ts', 'b.ts'],
      redone: ['c.ts'],
      skipped: [{ path: 'd.ts', label: 'Edit', reason: 'changed since' }],
    }));
    const refresh = vi.fn();
    window.addEventListener('whisper-workspace-refresh', refresh);
    try {
      await runVersionsCut(SID, 'switch', { row_id: 'u2', to_head: 'u3' });
    } finally {
      window.removeEventListener('whisper-workspace-refresh', refresh);
    }

    const toasts = useUIStore.getState().toasts.map((t) => [t.type, t.message]);
    expect(toasts).toContainEqual(['success', 'Undid changes to 2 files']);
    expect(toasts).toContainEqual(['success', 'Restored 1 file']);
    expect(toasts.some(([type, msg]) => type === 'warning' && msg.includes('d.ts'))).toBe(true);
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it('asks the server nothing when the save failed', async () => {
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.mocked(sessionsApi.updateSession).mockRejectedValueOnce(new Error('server down'));

    expect(await runVersionsCut(SID, 'delete', { row_id: 'u2' })).toBe(false);
    expect(sessionsApi.previewVersions).not.toHaveBeenCalled();
    expect(sessionsApi.runVersionsOp).not.toHaveBeenCalled();
  });

  it('says so when the server refuses, and leaves the transcript as it was', async () => {
    vi.mocked(sessionsApi.runVersionsOp).mockRejectedValue(new Error('The session is still busy.'));
    const before = chat().messages;

    expect(await runVersionsCut(SID, 'delete', { row_id: 'u2' })).toBe(false);
    expect(chat().messages).toBe(before);
    const error = useUIStore.getState().toasts.find((t) => t.type === 'error');
    expect(error?.message).toContain('The session is still busy.');
  });

  it('runs one operation at a time per session', async () => {
    const first = runVersionsCut(SID, 'switch', { row_id: 'u2', to_head: 'u3' });
    expect(await switchVersion(SID, 'u2', 'u3')).toBe(false);
    expect(await first).toBe(true);
    expect(sessionsApi.runVersionsOp).toHaveBeenCalledTimes(1);
  });

  it('a message sent into the cut turn and not read yet does not join the transcript', async () => {
    const note = row('n1', 'user', 'also this');
    chat().queueMidTurnNote(note);
    vi.mocked(killSessionStream).mockImplementationOnce(() => {
      calls.push('kill');
      // A stopped stream adds the held messages to the transcript.
      chat().finishStream();
    });

    expect(await runVersionsCut(SID, 'edit', { row_id: 'u2', new_head_id: 'u3' })).toBe(true);
    // The save before the operation still has u2 as the last user row.
    const [, saved] = vi.mocked(sessionsApi.updateSession).mock.calls[0];
    expect(saved.chatHistory?.map((m) => m.id)).toEqual(['u1', 'a1', 'u2', 'a2']);
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1']);
    expect(chat().pendingMidTurn).toEqual([]);
  });

  it('a held message is added as a plain stop adds it when the operation does not run', async () => {
    const note = row('n1', 'user', 'also this');
    chat().queueMidTurnNote(note);
    vi.mocked(sessionsApi.previewVersions).mockResolvedValue(
      preview([{ label: 'Bash', reason: 'A command cannot be undone.' }]),
    );
    vi.mocked(dialogConfirm).mockResolvedValue(null);

    expect(await runVersionsCut(SID, 'delete', { row_id: 'u2' })).toBe(false);
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a1', 'u2', 'a2', 'n1']);
  });

  it('Delete on the reply cuts after the last user message', async () => {
    await deleteLastReply(SID);
    expect(sessionsApi.runVersionsOp).toHaveBeenCalledWith(SID, 'delete_reply', { row_id: 'u2' });
  });
});
