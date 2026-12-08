/**
 * The version of a stored row. A window changes a row in place (an answer
 * on a question card, the outcome of an approved action) and saves its
 * whole chat history. The server takes the change only from a save that
 * has the version of the stored row
 * (server/infrastructure/sessions.py _with_stored_versions), and its answer
 * gives the row's new version. The window sends that version with its next
 * save, so it can change the row again. A window with an old copy of the
 * row sends the old version, and its copy is not written.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ChatMessage } from '@/types/chat';
import type { Session } from '@/types/session';

vi.mock('@/api/sessions', () => ({
  getSessions: vi.fn(),
  getSession: vi.fn(),
  getSummaries: vi.fn(),
  createSession: vi.fn(),
  updateSession: vi.fn(),
  deleteSession: vi.fn(),
  bulkDeleteSessions: vi.fn(),
  setSessionFlags: vi.fn(),
  branchSession: vi.fn(),
}));

class FakeEventSource {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSED = 2;
  readyState = FakeEventSource.CONNECTING;
  onopen: (() => void) | null = null;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  close() {
    this.readyState = FakeEventSource.CLOSED;
  }
}

const SID = 'sess-row-versions';
const at = (seconds: number) => new Date(Date.UTC(2026, 11, 6, 10, 0, seconds)).toISOString();
const ASKED: ChatMessage = { id: 'u1', role: 'user', content: 'deploy', timestamp: at(0) };
/** An assistant row with a question card, as the server sent it. */
const card = (rev?: number): ChatMessage => ({
  id: 'a-card',
  role: 'assistant',
  content: '',
  timestamp: at(1),
  userQuestions: [{ question: 'Which region?', options: ['north', 'south'], toolUseId: 'ask-1' }],
  ...(rev === undefined ? {} : { rev }),
});
const live: Session = {
  id: SID, title: 'T', customTitle: false, generatedTitle: false, createdAt: 'c', updatedAt: 'u',
  segments: [], chatHistory: [], speakerNames: {},
};

/** A window that loaded the session with `loaded` as its chat history. */
async function windowWith(loaded: ChatMessage[]) {
  vi.resetModules();
  const api = await import('@/api/sessions');
  const runtimes = await import('./sessionRuntimes');
  const store = await import('./sessionStore');
  vi.mocked(api.updateSession).mockResolvedValue({ ok: true, stale: false, revs: {} });
  store.useSessionStore.setState({ currentSessionId: SID, liveSessions: { [SID]: live } });
  const entry = runtimes.getRuntime(SID);
  entry.chat.getState().setHistory(loaded, {}, 0);
  entry.hydrated = true;
  store.noteServerHolds(SID);
  const chat = () => entry.chat.getState();
  /** Change the card row in place, as an answer or an outcome does. */
  const changeCard = (patch: Partial<ChatMessage>) =>
    chat().setMessages(chat().messages.map((m) => (m.id === 'a-card' ? { ...m, ...patch } : m)));
  const save = async () => {
    await store.useSessionStore.getState().saveSession(SID);
    // The answer of the save is handled in a later microtask.
    await Promise.resolve();
  };
  /** The card row of the n-th save this window sent. */
  const sentCard = (n: number) =>
    vi.mocked(api.updateSession).mock.calls[n][1].chatHistory?.find((m) => m.id === 'a-card');
  return { api, store, chat, changeCard, save, sentCard };
}

beforeEach(() => {
  vi.stubGlobal('EventSource', FakeEventSource);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('the version a save sends with a row', () => {
  it('is the version the server sent the row with', async () => {
    const { changeCard, save, sentCard } = await windowWith([ASKED, card(3)]);
    changeCard({ content: 'Pick one.' });
    await save();
    expect(sentCard(0)).toMatchObject({ content: 'Pick one.', rev: 3 });
  });

  it('is the one the answer to the save that changed the row gave', async () => {
    const { api, changeCard, save, sentCard } = await windowWith([ASKED, card()]);
    vi.mocked(api.updateSession).mockResolvedValueOnce({ ok: true, stale: false, revs: { 'a-card': 1 } });
    changeCard({ content: 'Pick one.' });
    await save();
    // The row the server knew had no version.
    expect(sentCard(0)?.rev).toBeUndefined();
    changeCard({ content: 'Pick one, then I deploy.' });
    await save();
    expect(sentCard(1)).toMatchObject({ content: 'Pick one, then I deploy.', rev: 1 });
  });

  it('is taken from a stale answer too, when this window does not load the chat again', async () => {
    const { api, chat, changeCard, save, sentCard } = await windowWith([ASKED, card()]);
    // The save lacks a row of another window (stale) and changed the card.
    let answer: (value: { ok: boolean; stale: boolean; revs: Record<string, number> }) => void = () => {};
    vi.mocked(api.updateSession).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    changeCard({ content: 'Pick one.' });
    const saving = save();
    // A row came while the save was on its way: no load follows the answer.
    chat().addMessage({ id: 'u2', role: 'user', content: 'and the logs', timestamp: at(5) });
    answer({ ok: true, stale: true, revs: { 'a-card': 1 } });
    await saving;
    expect(api.getSession).not.toHaveBeenCalled();
    changeCard({ content: 'Pick one, then I deploy.' });
    await save();
    expect(sentCard(1)).toMatchObject({ content: 'Pick one, then I deploy.', rev: 1 });
  });

  it('stays the old one for a change the server did not take', async () => {
    // Another window answered the card: the stored row has version 1. This
    // window holds the copy from before, and its save is stale. A turn
    // streams here, so the chat is not loaded again yet.
    const { api, chat, changeCard, save, sentCard } = await windowWith([ASKED, card()]);
    vi.mocked(api.updateSession).mockResolvedValue({ ok: true, stale: true, revs: {} });
    chat().startTurn('streaming');
    changeCard({ content: 'Pick one.' });
    await save();
    changeCard({ content: 'Pick one, then I deploy.' });
    await save();
    expect(sentCard(1)?.rev).toBeUndefined();
    expect(api.getSession).not.toHaveBeenCalled();
  });

  it('is the one on the row after the server sent the chat history again', async () => {
    const { api, changeCard, save, sentCard } = await windowWith([ASKED, card()]);
    vi.mocked(api.updateSession).mockResolvedValueOnce({ ok: true, stale: false, revs: { 'a-card': 1 } });
    changeCard({ content: 'Pick one.' });
    await save();
    // The next save is stale: the window loads the stored chat, where
    // another window changed the card two more times.
    const answered = { ...card(3), content: 'Pick one.', userQuestions: [
      { question: 'Which region?', options: ['north', 'south'], toolUseId: 'ask-1', answered: true, answer: 'north' },
    ] };
    vi.mocked(api.getSession).mockResolvedValue({ ...live, chatHistory: [ASKED, answered], historyRev: 0 });
    vi.mocked(api.updateSession).mockResolvedValueOnce({ ok: true, stale: true, revs: {} });
    changeCard({ content: 'Pick one, then I deploy.' });
    await save();
    await vi.waitFor(() => expect(api.getSession).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => expect(sentCard(1)?.content).toBe('Pick one, then I deploy.'));
    changeCard({ content: 'Thanks.' });
    await save();
    expect(sentCard(2)).toMatchObject({ content: 'Thanks.', rev: 3 });
    expect(sentCard(2)?.userQuestions?.[0]).toMatchObject({ answer: 'north' });
  });

  it('of a second change is the one the answer to the save in flight gave', async () => {
    const { api, store, changeCard, sentCard } = await windowWith([ASKED, card()]);
    let answer: (value: { ok: boolean; stale: boolean; revs: Record<string, number> }) => void = () => {};
    vi.mocked(api.updateSession).mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    changeCard({ content: 'Pick one.' });
    const first = store.useSessionStore.getState().saveSession(SID);
    // The card changes again before the answer to the first save came.
    changeCard({ content: 'Pick one, then I deploy.' });
    const second = store.useSessionStore.getState().saveSession(SID);
    expect(api.updateSession).toHaveBeenCalledTimes(1);
    answer({ ok: true, stale: false, revs: { 'a-card': 1 } });
    await first;
    await second;
    expect(api.updateSession).toHaveBeenCalledTimes(2);
    expect(sentCard(1)).toMatchObject({ content: 'Pick one, then I deploy.', rev: 1 });
  });

  it('is on no row of a save that changed no stored row', async () => {
    const { api, chat, save } = await windowWith([ASKED, card()]);
    chat().addMessage({ id: 'u2', role: 'user', content: 'and the logs', timestamp: at(5) });
    await save();
    const sent = vi.mocked(api.updateSession).mock.calls[0][1].chatHistory;
    // The rows of the store themselves: nothing was copied.
    expect(sent).toBe(chat().messages);
  });
});

describe('a reconnect read crossing a save', () => {
  const answerCard = async () => {
    const { markQuestionsAnswered } = await import('@/hooks/chatStream/pausedAnswer');
    markQuestionsAnswered(SID, [{ tool_use_id: 'ask-1', content: 'north' }], true);
  };

  it.each(['insert', 'update', 'other window'])('keeps the next answer if the GET sees the pending %s', async (kind) => {
    const inserting = kind === 'insert';
    const { api, store, chat, save, sentCard, changeCard } = await windowWith(inserting ? [ASKED] : [ASKED, card(2)]);
    if (inserting) chat().addMessage(card());
    else changeCard({ content: 'Choose a region' });
    let acknowledge!: (result: { ok: boolean; revs: Record<string, number> }) => void;
    vi.mocked(api.updateSession).mockReturnValueOnce(new Promise((resolve) => { acknowledge = resolve; }));
    const pending = save();
    await answerCard();
    const rev = inserting ? undefined : 3;
    const received = { ...sentCard(0)!, rev: kind === 'other window' ? 4 : rev };
    if (kind === 'other window') received.content = 'Different question';
    vi.mocked(api.getSession).mockResolvedValueOnce({ ...live, chatHistory: [ASKED, received] });
    await store.reloadHistory(SID);
    acknowledge({ ok: true, revs: rev ? { 'a-card': rev } : {} });
    await pending;
    await save();
    if (kind === 'other window') {
      expect(chat().messages[1]).toEqual(received);
      expect(api.updateSession).toHaveBeenCalledTimes(1);
    } else {
      expect(chat().messages[1].userQuestions?.[0].answer).toBe('north');
      expect(sentCard(1)?.userQuestions?.[0].answer).toBe('north');
      expect(sentCard(1)?.rev).toBe(rev);
    }
  });

  it.each(['submitted card', 'conflicting card', 'new history revision'])(
    'reconciles an insert after a stale PUT when reconnect returns the %s', async (kind) => {
      const { api, store, chat, save, sentCard } = await windowWith([ASKED]);
      const { markChannelDown, recoverOnReconnect, awaitRecovery } = await import('./reconnectRecovery');
      chat().addMessage(card());
      let acknowledge!: (result: Awaited<ReturnType<typeof api.updateSession>>) => void;
      vi.mocked(api.updateSession).mockReturnValueOnce(new Promise((resolve) => { acknowledge = resolve; }));
      const saving = save();
      expect(sentCard(0)?.userQuestions?.[0].answer).toBeUndefined();
      await answerCard();

      let respond!: (value: Session) => void;
      vi.mocked(api.getSession).mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
      markChannelDown([SID]);
      recoverOnReconnect([SID]);
      await vi.waitFor(() => expect(api.getSession).toHaveBeenCalledWith(SID));
      acknowledge({ ok: true, stale: true, revs: {} });
      await saving;
      expect(chat().messages[1].userQuestions?.[0].answer).toBe('north');

      const missed = { ...ASKED, id: 'missed', content: 'another window' };
      const received = kind === 'conflicting card' ? { ...card(1), content: 'Different question' } : card();
      const historyRev = kind === 'new history revision' ? 1 : 0;
      respond({ ...live, historyRev, chatHistory: [ASKED, missed, received] });
      expect(await awaitRecovery(SID)).toBe(true);
      expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'missed', 'a-card']);
      if (kind === 'submitted card') {
        expect(chat().messages[2].userQuestions?.[0].answer).toBe('north');
        expect(store.useSessionStore.getState().isSaved(SID)).toBe(false);
        await save();
        expect(sentCard(1)?.userQuestions?.[0].answer).toBe('north');
        expect(vi.mocked(api.updateSession).mock.calls[1][1].chatHistory?.[1]).toEqual(missed);
      } else {
        expect(chat().messages[2]).toEqual(received);
        expect(store.useSessionStore.getState().isSaved(SID)).toBe(true);
        await save();
        expect(api.updateSession).toHaveBeenCalledTimes(1);
      }
    },
  );

  it('keeps a new card the GET did not yet include when its save was acknowledged', async () => {
    const { api, store, chat, save } = await windowWith([ASKED]);
    let respond!: (value: Session) => void;
    vi.mocked(api.getSession).mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
    const pending = store.reloadHistory(SID);
    chat().addMessage(card());
    await save();
    respond({ ...live, chatHistory: [ASKED] });
    expect(await pending).toBe(true);
    expect(chat().messages).toEqual([ASKED, card()]);
    await save();
    expect(api.updateSession).toHaveBeenCalledTimes(1);
  });

  it('puts the acknowledged row back before a row the server added after it', async () => {
    const { api, store, chat, save } = await windowWith([ASKED]);
    const report: ChatMessage = { id: 'rep-1', role: 'task_report', content: '', timestamp: at(2) };
    let respond!: (value: Session) => void;
    vi.mocked(api.getSession).mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
    const pending = store.reloadHistory(SID);
    chat().addMessage(card());
    await save();
    respond({ ...live, chatHistory: [ASKED, report] });
    expect(await pending).toBe(true);
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a-card', 'rep-1']);
  });

  it.each([false, true])('keeps the acknowledged answer and revision (edited again: %s)', async (editAgain) => {
    const { api, store, chat, changeCard, save, sentCard } = await windowWith([ASKED, card(2)]);
    const { markChannelDown, recoverOnReconnect, awaitRecovery } = await import('./reconnectRecovery');
    await answerCard();
    let respond!: (value: Session) => void;
    vi.mocked(api.getSession).mockReturnValueOnce(new Promise((resolve) => { respond = resolve; }));
    markChannelDown([SID]);
    recoverOnReconnect([SID]);
    await vi.waitFor(() => expect(api.getSession).toHaveBeenCalledWith(SID));
    vi.mocked(api.updateSession).mockResolvedValueOnce({ ok: true, revs: { 'a-card': 3 } });
    await save();
    if (editAgain) changeCard({ content: 'Deployment finished.' });

    respond({ ...live, chatHistory: [ASKED, card(2)] });
    expect(await awaitRecovery(SID)).toBe(true);
    expect(chat().messages[1]).toMatchObject({ rev: 3, userQuestions: [{ answer: 'north' }] });
    expect(store.useSessionStore.getState().isSaved(SID)).toBe(!editAgain);
    await save();
    if (editAgain) expect(sentCard(1)).toMatchObject({ rev: 3, content: 'Deployment finished.', userQuestions: [{ answer: 'north' }] });
    else expect(api.updateSession).toHaveBeenCalledTimes(1);
  });
});

describe('a retry of a save whose answer was lost', () => {
  it('gives the stored version, and the next change of the row goes with it', async () => {
    const { api, changeCard, save, sentCard } = await windowWith([ASKED, card()]);
    // The first attempt changed the card (the server stored version 1), but
    // its answer was lost. The retry says the same as the stored row.
    vi.mocked(api.updateSession).mockRejectedValueOnce(new Error('network'));
    vi.mocked(api.updateSession).mockResolvedValueOnce({ ok: true, stale: false, revs: { 'a-card': 1 } });
    changeCard({ content: 'Pick one.' });
    await save().catch(() => undefined);
    await save();
    expect(sentCard(1)).toMatchObject({ content: 'Pick one.' });
    expect(sentCard(1)?.rev).toBeUndefined();
    changeCard({ content: 'Pick one, then I deploy.' });
    await save();
    expect(sentCard(2)).toMatchObject({ content: 'Pick one, then I deploy.', rev: 1 });
  });
});

describe('a load of the chat after a stale save', () => {
  /** A save that comes back stale: this window lacks rows another window
   *  wrote. The load it starts waits until `load` is called. */
  async function staleSaveWithPendingLoad(start: ChatMessage[]) {
    const win = await windowWith(start);
    let load: (value: Session) => void = () => {};
    vi.mocked(win.api.getSession).mockReturnValueOnce(new Promise((resolve) => { load = resolve; }));
    vi.mocked(win.api.updateSession).mockResolvedValueOnce({ ok: true, stale: true, revs: {} });
    win.chat().setMessages([...win.chat().messages]);
    await win.save();
    await vi.waitFor(() => expect(win.api.getSession).toHaveBeenCalledTimes(1));
    return { ...win, load: (rows: ChatMessage[]) => load({ ...live, chatHistory: rows, historyRev: 0 }) };
  }

  it('keeps an unsaved card answer given before a reload, without overwriting a newer stored answer', async () => {
    const { api, store, chat, changeCard, save, sentCard } = await windowWith([ASKED, card(2)]);
    changeCard({ userQuestions: card().userQuestions?.map((q) => ({ ...q, answered: true, answer: 'north' })) });
    vi.mocked(api.getSession).mockResolvedValueOnce({ ...live, chatHistory: [ASKED, card(2)] });
    await store.reloadHistory(SID);
    expect(chat().messages[1].userQuestions?.[0]).toMatchObject({ answer: 'north' });
    await save();
    expect(sentCard(0)?.userQuestions?.[0]).toMatchObject({ answer: 'north' });
    expect(sentCard(0)?.rev).toBe(2);

    changeCard({ content: 'mine' });
    vi.mocked(api.getSession).mockResolvedValueOnce({ ...live, chatHistory: [ASKED, { ...card(4), content: 'theirs' }] });
    await store.reloadHistory(SID);
    expect(chat().messages[1]).toMatchObject({ content: 'theirs', rev: 4 });
    expect(store.useSessionStore.getState().isSaved(SID)).toBe(true);
  });

  it('keeps a card answer given while the load was on its way, and the next save stores it', async () => {
    const { api, store, chat, changeCard, save, sentCard, load } =
      await staleSaveWithPendingLoad([ASKED, card(2)]);
    const other: ChatMessage[] = [
      { id: 'u-other', role: 'user', content: 'status', timestamp: at(30) },
      { id: 'a-other', role: 'assistant', content: 'green', timestamp: at(40) },
    ];
    // The user answers the card before the load comes back.
    changeCard({ userQuestions: card().userQuestions?.map((q) => ({ ...q, answered: true, answer: 'north' })) });
    load([ASKED, card(2), ...other]);
    await vi.waitFor(() => expect(chat().messages.map((m) => m.id)).toContain('u-other'));
    expect(chat().messages.map((m) => m.id)).toEqual(['u1', 'a-card', 'u-other', 'a-other']);
    const row = chat().messages.find((m) => m.id === 'a-card');
    expect(row?.userQuestions?.[0]).toMatchObject({ answered: true, answer: 'north' });
    expect(store.useSessionStore.getState().isSaved(SID)).toBe(false);
    // The next save sends the answer with the stored version, so the server
    // takes it, and keeps the other window's rows.
    await save();
    expect(sentCard(1)).toMatchObject({ rev: 2 });
    expect(sentCard(1)?.userQuestions?.[0]).toMatchObject({ answer: 'north' });
    expect(vi.mocked(api.updateSession).mock.calls[1][1].chatHistory?.map((m) => m.id))
      .toEqual(['u1', 'a-card', 'u-other', 'a-other']);
  });

  it('keeps the stored row when another window changed it, as the server does', async () => {
    const { chat, changeCard, load } = await staleSaveWithPendingLoad([ASKED, card(2)]);
    changeCard({ content: 'mine' });
    load([ASKED, { ...card(3), content: 'theirs' }]);
    await vi.waitFor(() => expect(chat().messages.find((m) => m.id === 'a-card')?.content).toBe('theirs'));
  });

  it('with no change here leaves the window saved', async () => {
    const { store, chat, load } = await staleSaveWithPendingLoad([ASKED, card(2)]);
    load([ASKED, card(3)]);
    await vi.waitFor(() => expect(chat().messages.find((m) => m.id === 'a-card')?.rev).toBe(3));
    expect(store.useSessionStore.getState().isSaved(SID)).toBe(true);
  });
});
