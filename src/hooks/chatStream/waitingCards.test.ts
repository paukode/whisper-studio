import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { dropRuntime, getChatStore, useRuntimeIndex } from '@/stores/sessionRuntimes';
import type { PendingApproval } from '@/stores/chatStore';
import { reloadHistory, useSessionStore } from '@/stores/sessionStore';
import type { ChatMessage } from '@/types/chat';
import { sendChatTurn } from '../useChatStream';
import { SKIPPED_CARD_RESULT } from './skippedCards';
import { closeWaitingCards, dropWaitingCards } from './waitingCards';
import { sendWithWorkspaceRefs } from './workspaceFileTurn';
import { loadedSessions } from '@/test/loadedSessions';

const SID = 'waiting-sess';
const chat = () => getChatStore(SID).getState();

function card(toolUseId: string): PendingApproval {
  return { sessionId: SID, cardId: `card-${toolUseId}`, toolUseId, action: 'Bash', category: 'cli', summary: 'echo b >> two.txt' } as PendingApproval;
}

const ask: ChatMessage = { role: 'user', content: 'Run echo a, then echo b.', timestamp: 't1' };
const commandRow: ChatMessage = {
  role: 'assistant',
  content: '',
  timestamp: 't2',
  toolUse: [{ toolId: 'tu_b', approvalCardId: 'card-tu_b', toolName: 'Bash', input: {}, status: 'complete' }],
};

function question(toolUseId: string, extra: Partial<NonNullable<ChatMessage['userQuestions']>[number]> = {}): ChatMessage {
  return {
    role: 'assistant',
    content: '',
    timestamp: `q-${toolUseId}`,
    userQuestions: [{ question: 'Which fruit?', options: ['Apple', 'Banana', 'Cherry'], toolUseId, ...extra }],
  };
}

function sseDone(): Response {
  return new Response(new ReadableStream<Uint8Array>({
    start(c) { c.enqueue(new TextEncoder().encode('data: [DONE]\n\n')); c.close(); },
  }), { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
}

function sentChatBodies(): Array<Record<string, unknown>> {
  return vi.mocked(globalThis.fetch).mock.calls
    .filter((c) => String(c[0]).includes('/api/chat'))
    .map((c) => JSON.parse(String((c[1] as RequestInit).body)) as Record<string, unknown>);
}

beforeEach(() => {
  for (const id of useRuntimeIndex.getState().liveIds) {
    dropRuntime(id);
    useSessionStore.getState().dropLiveSession(id);
  }
  useSessionStore.setState({ currentSessionId: SID, liveSessions: loadedSessions(SID), sessions: [] });
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => sseDone());
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('closeWaitingCards', () => {
  it('closes the approval cards, says so on their rows and keeps their ids', () => {
    const previous = {
      ...commandRow,
      id: 'first-call-row',
      toolUse: [{ ...commandRow.toolUse![0], approvalCardId: 'earlier-card', result: 'First result' }],
    };
    chat().setMessages([previous, ask, commandRow]);
    chat().enqueueApproval(card('tu_b'));

    closeWaitingCards(SID);

    expect(chat().currentApproval).toBeNull();
    expect(chat().messages[0]).toEqual(previous);
    expect(chat().messages[2].toolUse?.[0]).toMatchObject({ status: 'stopped', result: SKIPPED_CARD_RESULT });
    expect(chat().skippedCards).toEqual(['card-tu_b']);
  });

  it('closes a question of the current turn as not answered, never one already answered or older', () => {
    chat().setMessages([
      question('tu_old'),
      { role: 'user', content: 'Something else.', timestamp: 't3' },
      question('tu_done', { answered: true, answer: 'Apple' }),
      question('tu_fruit'),
    ]);

    closeWaitingCards(SID);

    const qs = chat().messages.map((m) => m.userQuestions?.[0]);
    expect(qs[0]?.skipped).toBeUndefined();
    expect(qs[2]?.skipped).toBeUndefined();
    expect(qs[3]?.skipped).toBe(true);
    expect(chat().skippedCards).toEqual(['tu_fruit']);
  });

  it('closes a waiting folder card, and leaves an answered one alone', () => {
    const folder = (toolId: string, status: 'pending' | 'complete'): ChatMessage => ({
      role: 'assistant',
      content: '',
      timestamp: `f-${toolId}`,
      toolUse: [{ toolId, toolName: 'ws_workspace_prompt', input: {}, status }],
    });
    chat().setMessages([ask, folder('tu_done', 'complete'), folder('tu_wait', 'pending')]);

    closeWaitingCards(SID);

    expect(chat().messages[1].toolUse?.[0].status).toBe('complete');
    expect(chat().messages[2].toolUse?.[0]).toMatchObject({ status: 'stopped', result: SKIPPED_CARD_RESULT });
    expect(chat().skippedCards).toEqual(['tu_wait']);
  });

  it('retains unsent skips on a refresh of the same cards but not an explicit decline', () => {
    const folder: ChatMessage = {
      ...commandRow,
      toolUse: [{ toolId: 'folder', toolName: 'ws_workspace_prompt', input: {}, status: 'pending' }],
    };
    const open = [ask, commandRow, folder, question('fruit')];
    chat().setMessages(open);
    chat().enqueueApproval(card('tu_b'));
    closeWaitingCards(SID);
    const closed = chat().messages;
    for (const rows of [open, closed]) {
      chat().setHistory(rows, {}, 0);
      expect(chat().skippedCards).toEqual(['card-tu_b', 'fruit', 'folder']);
    }

    // Another window answered the folder card with "Not now".
    const declined: ChatMessage = {
      ...folder,
      toolUse: [{ ...folder.toolUse![0], status: 'complete', result: 'Workspace left unchanged' }],
    };
    chat().setHistory([closed[0], closed[1], declined, closed[3]], {}, 0);
    expect(chat().skippedCards).toEqual(['card-tu_b', 'fruit']);
    expect(chat().messages[2].toolUse).toEqual(declined.toolUse);
  });

  it('does nothing when no card waits', () => {
    chat().setMessages([ask, commandRow]);
    closeWaitingCards(SID);
    expect(chat().skippedCards).toEqual([]);
  });
});

describe('a message sent while a card waits', () => {
  it('names the closed cards on its request, and forgets them once the server accepts it', async () => {
    chat().setMessages([ask, commandRow]);
    chat().enqueueApproval(card('tu_b'));

    await sendChatTurn('Stop here. Tell me what two.txt contains.', { sessionId: SID });

    expect(sentChatBodies()[0]).toMatchObject({
      question: 'Stop here. Tell me what two.txt contains.',
      skipped_cards: ['card-tu_b'],
      approved_tool_result: null,
    });
    expect(chat().currentApproval).toBeNull();
    expect(chat().skippedCards).toEqual([]);
  });

  it.each([409, 502])('keeps the closed cards for a retry after a non-card HTTP %i', async (status) => {
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(status === 409
      ? Response.json({ error: 'session_busy' }, { status })
      : new Response('down', { status }));
    chat().setMessages([ask, commandRow]);
    chat().enqueueApproval(card('tu_b'));

    await sendChatTurn('Stop here.', { sessionId: SID });

    expect(chat().skippedCards).toEqual(['card-tu_b']);
  });

  it('retries the skipped question after a failed file upload is saved and reloaded', async () => {
    chat().setHistory([ask, question('fruit')], {}, 0);
    const live = {
      id: SID, title: 'Upload', customTitle: true, generatedTitle: false, createdAt: 't1', updatedAt: 't1',
      segments: [], chatHistory: [], speakerNames: {},
    };
    useSessionStore.setState({ liveSessions: { [SID]: live } });
    let saved: ChatMessage[] = [];
    vi.mocked(globalThis.fetch).mockImplementation(async (url, init) => {
      if (String(url).startsWith('/api/workspace/file?')) return new Response('file contents');
      if (url === '/api/upload') return Response.json({ detail: 'File is too large' }, { status: 413 });
      if (url === `/api/sessions/${SID}`) {
        if (init?.method !== 'PUT') return Response.json({ ...live, chatHistory: saved });
        saved = JSON.parse(String(init.body)).chatHistory;
        return Response.json({ ok: true });
      }
      return sseDone();
    });

    sendWithWorkspaceRefs(SID, 'Read this file.', { refs: [{ path: 'document.txt' }] });
    await vi.waitFor(() => expect(chat().messages[2]?.content).toContain('File is too large'));
    expect(sentChatBodies()).toEqual([]);
    await useSessionStore.getState().saveSession(SID);
    expect(saved.map((row) => row.role)).toEqual(['user', 'assistant', 'user']);
    expect(saved[1].userQuestions?.[0]).toMatchObject({ toolUseId: 'fruit', skipped: true });
    expect(await reloadHistory(SID)).toBe(true);

    expect(await sendChatTurn('Continue without the file.', { sessionId: SID })).toBe(true);
    expect(sentChatBodies().map((body) => body.skipped_cards)).toEqual([['fruit']]);
    expect(chat().skippedCards).toEqual([]);
  });

  it('skips only the replacement card after a refused skip and a history refresh', async () => {
    // Successive session GETs return the same stored row IDs. Without them
    // the chat legitimately assigns new IDs and the fixture describes two turns.
    const originalAsk = { ...ask, id: 'first-user' };
    const oldQuestion = { ...question('old'), id: 'first-card' };
    chat().setHistory([originalAsk, oldQuestion], {}, 0);
    const declined = { ...question('declined', { answered: true, answer: 'No thanks' }), id: 'declined-card' };
    // The old row may still be visible, above the replacement turn.
    const stored = [originalAsk, { ...question('old', { skipped: true }), id: oldQuestion.id },
      { ...ask, id: 'replacement-user', content: 'New plan' }, declined, { ...question('current'), id: 'replacement-card' }];
    vi.mocked(globalThis.fetch).mockImplementation(async (url, init) => {
      if (String(url) === `/api/sessions/${SID}`) {
        return Response.json({ id: SID, chatHistory: stored, historyRev: 0 });
      }
      if (String(url) === '/api/chat') {
        const { skipped_cards: ids } = JSON.parse(String(init?.body));
        if (ids?.length === 1 && ids[0] === 'current') return sseDone();
        return Response.json({ error: 'That card does not belong to the current turn.' }, { status: 409 });
      }
      return Response.json({ ok: true });
    });

    expect(await sendChatTurn('Skip the old question.', { sessionId: SID })).toBe(false);
    expect(await reloadHistory(SID)).toBe(true);
    expect(chat().skippedCards).toEqual([]);
    expect(chat().messages[stored.length - 1].userQuestions).toEqual(question('current').userQuestions);
    const resumed = await sendChatTurn('Skip the current question.', { sessionId: SID });

    expect(sentChatBodies().map((body) => body.skipped_cards)).toEqual([['old'], ['current']]);
    expect(resumed).toBe(true);
    expect(chat().messages[3].userQuestions).toEqual(declined.userQuestions);
    expect(chat().skippedCards).toEqual([]);
  });

  it('keeps a skip whose paused row this window holds but the server does not yet', async () => {
    const rows = [{ ...ask, id: 'u1' }, { ...question('fruit'), id: 'a1' }];
    chat().setHistory(rows, {}, 0);
    chat().addSkippedCards(['fruit']);
    vi.mocked(globalThis.fetch).mockImplementation(async (url) => (String(url) === `/api/sessions/${SID}`
      ? Response.json({ id: SID, chatHistory: [rows[0]], historyRev: 0 })
      : Response.json({ ok: true })));

    expect(await reloadHistory(SID)).toBe(true);
    expect(chat().messages.map((row) => row.id)).toEqual(['u1', 'a1']);
    expect(chat().skippedCards).toEqual(['fruit']);
  });

  it('retries only the genuine skip when one ID in a batch is refused', async () => {
    chat().setMessages([ask, question('current')]);
    chat().addSkippedCards(['old']);
    vi.mocked(globalThis.fetch).mockResolvedValueOnce(Response.json({
      error: 'That card does not belong to the current turn.', rejected_skip_ids: ['old'],
    }, { status: 409 }));

    expect(await sendChatTurn('Skip these.', { sessionId: SID })).toBe(false);
    expect(chat().skippedCards).toEqual(['current']);
    expect(await sendChatTurn('Continue.', { sessionId: SID })).toBe(true);
    expect(sentChatBodies().map((body) => body.skipped_cards)).toEqual([['old', 'current'], ['current']]);
  });

  it('sends no closed cards with a card answer', async () => {
    chat().setMessages([ask, question('tu_fruit')]);

    await sendChatTurn('', { sessionId: SID, approvedToolResult: [{ tool_use_id: 'tu_fruit', content: 'Apple' }] });

    expect(sentChatBodies()[0].skipped_cards).toBeUndefined();
    expect(chat().messages[1].userQuestions?.[0].skipped).toBeUndefined();
  });
});

describe('dropWaitingCards', () => {
  it('forgets the cards and the closed ids without closing anything on the server', () => {
    chat().enqueueApproval(card('tu_b'));
    chat().addSkippedCards(['tu_x']);

    dropWaitingCards(SID);

    expect(chat().currentApproval).toBeNull();
    expect(chat().skippedCards).toEqual([]);
    expect(globalThis.fetch).not.toHaveBeenCalled();
  });
});
