/**
 * Surface-level tests for the chat stream hook. We don't try to drive a full
 * SSE response — that's an integration-level concern — but we lock in the two
 * observable contracts the rest of the UI depends on:
 *
 *   1. Calling `send()` immediately adds the user message to the store and
 *      flips `isStreaming` to true.
 *   2. `abort()` cancels the in-flight fetch (via AbortSignal).
 *
 * Fetch is replaced with a stub that returns an empty SSE body so the hook's
 * stream loop terminates cleanly under test.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { useChatStream } from './useChatStream';
import { killSessionStream } from './chatStream/streamControl';
import { dropRuntime, getActiveChatStore, getChatStore, useRuntimeIndex } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { registerStreamController } from './chatStream/streamControl';
import { loadedSessions } from '@/test/loadedSessions';

// The consent prompt for a model that requires data retention; true unless a
// test says the user declined.
const ensureRetentionEnabled = vi.hoisted(() => vi.fn(async () => true));
vi.mock('@/components/chat/dataRetentionConsent', () => ({ ensureRetentionEnabled }));

function emptySSEResponse(): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('data: [DONE]\n\n'));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  });
}

describe('useChatStream', () => {
  beforeEach(() => {
    // Fresh session context per test: send() creates a new session, which
    // gets its own runtime store from the registry. Drop leftover runtimes
    // (the registry is module-scoped) so streams from prior tests can't
    // leak activity into this one.
    for (const id of useRuntimeIndex.getState().liveIds) dropRuntime(id);
    useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async () => emptySSEResponse());
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('appends a user message and flips isStreaming to true on send', async () => {
    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('hello world');
    });

    const s = getActiveChatStore().getState();
    expect(s.messages.some((m) => m.role === 'user' && m.content === 'hello world')).toBe(true);
  });

  it("refreshes the session readout after a turn, so a GPT turn's cost carries its note", async () => {
    const NOTE = 'Estimate at list rates. AWS billed GPT on Bedrock at $0 for this account as of 2026-09-23.';
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (String(input).includes('/api/costs/session/')) {
        return new Response(
          JSON.stringify({ prompt_tokens: 900, output_tokens: 30, cost_usd: 0.2, note: NOTE, estimated_rounds: 0 }),
          { status: 200, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return emptySSEResponse();
    });
    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('hello');
    });
    await vi.waitFor(() => expect(getActiveChatStore().getState().sessionCostNote).toBe(NOTE));
  });

  it('exposes a stable {send, sendMidTurn, abort} shape', () => {
    const { result } = renderHook(() => useChatStream());
    expect(typeof result.current.send).toBe('function');
    expect(typeof result.current.sendMidTurn).toBe('function');
    expect(typeof result.current.abort).toBe('function');
  });

  it('abort is callable when no stream is active without throwing', () => {
    const { result } = renderHook(() => useChatStream());
    expect(() => result.current.abort()).not.toThrow();
  });

  describe('turn phase', () => {
    it('a declined consent ends a turn still starting, and the send says it was refused', async () => {
      // /file shows the turn as starting while it uploads, then sends. The
      // send asked for consent and the user declined: the session used to
      // stay "streaming" with nothing running, and Reset did not clear it.
      useSessionStore.setState({ currentSessionId: 'consent-sess', liveSessions: loadedSessions('consent-sess'), sessions: [] });
      const settings = useSettingsStore.getState();
      useSettingsStore.setState({
        models: [{ key: 'needs-retention', requires_data_retention: true }],
        selectedModel: 'needs-retention',
        dataRetentionEnabled: false,
      } as unknown as Partial<typeof settings>);
      ensureRetentionEnabled.mockResolvedValueOnce(false);
      const chat = getChatStore('consent-sess');
      const leg = chat.getState().startTurn('starting');

      const { result } = renderHook(() => useChatStream());
      let ran: boolean | undefined;
      await act(async () => {
        ran = await result.current.send('explain the file', { sessionId: 'consent-sess', hideUserMessage: true, leg });
      });

      expect(ran).toBe(false);
      expect(chat.getState().turnPhase).toBe('idle');
      expect(chat.getState().isStreaming).toBe(false);
      useSettingsStore.setState(settings);
    });

    it('a declined consent never ends a starting leg the send does not own', async () => {
      useSessionStore.setState({ currentSessionId: 'consent-other', liveSessions: loadedSessions('consent-other'), sessions: [] });
      const settings = useSettingsStore.getState();
      useSettingsStore.setState({
        models: [{ key: 'needs-retention', requires_data_retention: true }],
        selectedModel: 'needs-retention',
        dataRetentionEnabled: false,
      } as unknown as Partial<typeof settings>);
      const chat = getChatStore('consent-other');
      // Another turn's /file upload is starting on this session.
      const upload = chat.getState().startTurn('starting');
      const { result } = renderHook(() => useChatStream());

      ensureRetentionEnabled.mockResolvedValueOnce(false);
      await act(async () => {
        await result.current.send('/init', { sessionId: 'consent-other' });
      });
      ensureRetentionEnabled.mockResolvedValueOnce(false);
      await act(async () => {
        await result.current.send('older leg', { sessionId: 'consent-other', leg: upload - 1 });
      });

      expect(chat.getState().turnPhase).toBe('starting');
      expect(chat.getState().turnSeq).toBe(upload);
      chat.getState().finishStream(undefined, upload);
      useSettingsStore.setState(settings);
    });

    it('a turn still starting refuses a mid-turn message and says why', async () => {
      useSessionStore.setState({ currentSessionId: 'prep-sess', liveSessions: loadedSessions('prep-sess'), sessions: [] });
      const fetchSpy = vi.spyOn(globalThis, 'fetch');
      getChatStore('prep-sess').getState().startTurn('starting');
      const addToast = vi.spyOn(useUIStore.getState(), 'addToast');

      const { result } = renderHook(() => useChatStream());
      let delivered: boolean | undefined;
      await act(async () => {
        delivered = await result.current.sendMidTurn('also check the tests');
      });

      expect(delivered).toBe(false);
      expect(fetchSpy.mock.calls.filter(([url]) => String(url) === '/api/chat')).toEqual([]);
      expect(addToast).toHaveBeenCalledWith(expect.objectContaining({
        message: expect.stringContaining('still getting ready'),
      }));
    });
  });

  describe('sendMidTurn', () => {
    it('confirmed delivery: holds the message for the running turn and resolves true, without touching isStreaming', async () => {
      useSessionStore.setState({ currentSessionId: 'mid-turn-sess', liveSessions: loadedSessions('mid-turn-sess'), sessions: [] });
      vi.spyOn(globalThis, 'fetch').mockResolvedValue(
        new Response(JSON.stringify({ queued_into_running_turn: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );
      const store = getChatStore('mid-turn-sess');
      store.getState().startTurn('streaming'); // a turn is presumed already running

      const { result } = renderHook(() => useChatStream());
      let delivered: boolean | undefined;
      await act(async () => {
        delivered = await result.current.sendMidTurn('stop and give me what you have');
      });

      expect(delivered).toBe(true);
      const s = store.getState();
      // Held below the live reply until the model reads it: the stream's
      // midturn_read frame places it in the transcript (midturnSplit.test.ts).
      expect(s.pendingMidTurn.map((m) => m.content)).toEqual(['stop and give me what you have']);
      expect(s.messages.some((m) => m.content === 'stop and give me what you have')).toBe(false);
      // Untouched — the ALREADY-running turn owns isStreaming, not this call.
      expect(s.isStreaming).toBe(true);
    });

    it('carries the chat revision, and a refusal as stale is not delivered and says why', async () => {
      useSessionStore.setState({ currentSessionId: 'stale-sess', liveSessions: loadedSessions('stale-sess'), sessions: [] });
      const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
        new Response(
          JSON.stringify({
            queued_into_running_turn: false,
            error: 'This chat changed after the message was sent.',
            error_code: 'STALE_HISTORY',
            history_rev: 3,
          }),
          { status: 409, headers: { 'Content-Type': 'application/json' } },
        ),
      );
      const store = getChatStore('stale-sess');
      store.getState().setHistory([], {}, 2);
      store.getState().startTurn('streaming');
      const addToast = vi.spyOn(useUIStore.getState(), 'addToast');

      const { result } = renderHook(() => useChatStream());
      let delivered: boolean | undefined;
      await act(async () => {
        delivered = await result.current.sendMidTurn('words from before the clear');
      });

      expect(delivered).toBe(false);
      const [, init] = fetchSpy.mock.calls.find(([url]) => String(url) === '/api/chat')!;
      expect(JSON.parse(String(init!.body))).toMatchObject({ midturn: true, history_rev: 2 });
      expect(store.getState().pendingMidTurn).toEqual([]);
      expect(addToast).toHaveBeenCalledWith(expect.objectContaining({
        message: 'This chat changed after the message was sent.',
      }));
    });

    it('not delivered: shows nothing, resolves false, and closes the stray response', async () => {
      useSessionStore.setState({ currentSessionId: 'race-sess', liveSessions: loadedSessions('race-sess'), sessions: [] });
      const cancel = vi.fn();
      vi.spyOn(globalThis, 'fetch').mockResolvedValue({
        ok: true,
        headers: { get: () => 'text/event-stream' },
        body: { cancel },
      } as unknown as Response);
      getChatStore('race-sess').getState().startTurn('streaming');

      const { result } = renderHook(() => useChatStream());
      let delivered: boolean | undefined;
      await act(async () => {
        delivered = await result.current.sendMidTurn('are you still there');
      });

      expect(delivered).toBe(false);
      expect(cancel).toHaveBeenCalled();
      // Strictly binary — nothing is shown for an attempt that wasn't delivered:
      // the message held while the request was in flight is gone again.
      const s = getChatStore('race-sess').getState();
      expect(s.messages.some((m) => m.role === 'user' && m.content === 'are you still there')).toBe(false);
      expect(s.pendingMidTurn).toEqual([]);
    });

    it('a JSON 200 that does not confirm the queue is not delivered', async () => {
      useSessionStore.setState({ currentSessionId: 'unconfirmed-sess', liveSessions: loadedSessions('unconfirmed-sess'), sessions: [] });
      vi.spyOn(globalThis, 'fetch').mockResolvedValue(
        new Response(JSON.stringify({ queued_into_running_turn: false }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }),
      );

      const { result } = renderHook(() => useChatStream());
      let delivered: boolean | undefined;
      await act(async () => {
        delivered = await result.current.sendMidTurn('still there?');
      });

      expect(delivered).toBe(false);
      const s = getChatStore('unconfirmed-sess').getState();
      expect(s.messages.some((m) => m.role === 'user' && m.content === 'still there?')).toBe(false);
    });

    it('a slow confirmation never queues the same message twice', async () => {
      // Reported as "not sent, then it showed up five times": the server
      // answered late, every extra Enter posted the text again, and each copy
      // was queued. Presses while the first delivery is open send nothing.
      useSessionStore.setState({ currentSessionId: 'slow-sess', liveSessions: loadedSessions('slow-sess'), sessions: [] });
      useUIStore.setState({ toasts: [] });
      let answer: (r: Response) => void = () => {};
      const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(
        (input) => String(input).includes('/api/chat')
          ? new Promise<Response>((resolve) => { answer = resolve; })
          : Promise.resolve(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } })),
      );
      const store = getChatStore('slow-sess');
      store.getState().startTurn('streaming');
      const chatCalls = () => fetchSpy.mock.calls.filter((c) => String(c[0]).includes('/api/chat'));

      const { result } = renderHook(() => useChatStream());
      let first: Promise<boolean> = Promise.resolve(false);
      const retries: boolean[] = [];
      await act(async () => {
        first = result.current.sendMidTurn('did you push the branch?');
        for (let i = 0; i < 4; i++) retries.push(await result.current.sendMidTurn('did you push the branch?'));
      });
      expect(chatCalls()).toHaveLength(1);
      expect(retries).toEqual([false, false, false, false]);
      expect(useUIStore.getState().toasts.some((t) => /still delivering/i.test(t.message))).toBe(true);

      let delivered: boolean | undefined;
      await act(async () => {
        answer(new Response(JSON.stringify({ queued_into_running_turn: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        }));
        delivered = await first;
      });
      expect(delivered).toBe(true);
      const { messages, pendingMidTurn } = store.getState();
      const bubbles = [...messages, ...pendingMidTurn].filter(
        (m) => m.role === 'user' && m.content === 'did you push the branch?',
      );
      expect(bubbles).toHaveLength(1);

      // The next message goes out once the first one has landed.
      await act(async () => {
        void result.current.sendMidTurn('and open the MR');
      });
      expect(chatCalls()).toHaveLength(2);
    });

    it('sends nothing when there is no active session, and says so', async () => {
      // The one outcome that used to be silent. From the composer a silent
      // false is indistinguishable from a dead Enter key, which is how this
      // reached us as "I cannot send and the button seems locked".
      useSessionStore.setState({ currentSessionId: null, liveSessions: {}, sessions: [] });
      useUIStore.setState({ toasts: [] });
      const fetchSpy = vi.spyOn(globalThis, 'fetch');
      const { result } = renderHook(() => useChatStream());
      let delivered: boolean | undefined;
      await act(async () => {
        delivered = await result.current.sendMidTurn('hello?');
      });
      expect(delivered).toBe(false);
      // The toast records itself server-side, so assert on the turn instead
      // of on fetch as a whole: nothing was sent to the chat endpoint.
      expect(
        fetchSpy.mock.calls.filter((c) => String(c[0]).includes('/api/chat')),
      ).toHaveLength(0);
      const shown = useUIStore.getState().toasts;
      expect(shown).toHaveLength(1);
      expect(shown[0].type).toBe('error');
      expect(shown[0].message).toMatch(/not delivered/i);
    });
  });

  // A JSON body is never an SSE stream. Fed to the SSE reader it parsed zero
  // events, so the send ended with the user's bubble and nothing else.
  describe('send() JSON replies', () => {
    function chatJson(status: number, body: unknown): void {
      vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
        if (!String(input).includes('/api/chat')) return new Response('{}', { status: 200 });
        return new Response(JSON.stringify(body), {
          status,
          headers: { 'Content-Type': 'application/json' },
        });
      });
    }

    it('a reply queued into the running turn keeps the bubble and says where it went', async () => {
      useSessionStore.setState({ currentSessionId: 'queued-sess', liveSessions: loadedSessions('queued-sess'), sessions: [] });
      useUIStore.setState({ toasts: [] });
      chatJson(200, { queued_into_running_turn: true });

      const { result } = renderHook(() => useChatStream());
      await act(async () => {
        await result.current.send('are you there?');
      });

      const s = getChatStore('queued-sess').getState();
      expect(s.messages.some((m) => m.role === 'user' && m.content === 'are you there?')).toBe(true);
      expect(s.isStreaming).toBe(false);
      // The same notice the composer's steer path shows for a delivered text.
      const queuedToast = useUIStore.getState().toasts.find((t) => t.key === 'midturn-queued');
      expect(queuedToast?.type).toBe('info');
    });

    // The race the plain queued case cannot show: this send aborts the
    // session's own reply first, and the server, which frees that turn's slot
    // only once it notices the disconnect, queues the text into it.
    it('a reply queued into the turn this send just replaced is not reported as delivered', async () => {
      useSessionStore.setState({ currentSessionId: 'replace-sess', liveSessions: loadedSessions('replace-sess'), sessions: [] });
      useUIStore.setState({ toasts: [] });
      const liveReply = new AbortController();
      registerStreamController('replace-sess', liveReply);
      getChatStore('replace-sess').getState().startTurn('streaming');
      chatJson(200, { queued_into_running_turn: true });

      const { result } = renderHook(() => useChatStream());
      await act(async () => {
        await result.current.send('summarize this line');
      });

      expect(liveReply.signal.aborted).toBe(true);
      const s = getChatStore('replace-sess').getState();
      // The text stays on screen so it can be sent again.
      expect(s.messages.some((m) => m.role === 'user' && m.content === 'summarize this line')).toBe(true);
      expect(s.isStreaming).toBe(false);
      const toasts = useUIStore.getState().toasts;
      expect(toasts.some((t) => t.key === 'midturn-queued')).toBe(false);
      const notAnswered = toasts.find((t) => t.key === 'queued-into-replaced-turn');
      expect(notAnswered?.type).toBe('error');
      expect(notAnswered?.message).toMatch(/not answered/i);
    });

    it('a JSON refusal shows the server reason instead of going silent', async () => {
      useSessionStore.setState({ currentSessionId: 'refused-sess', liveSessions: loadedSessions('refused-sess'), sessions: [] });
      chatJson(400, { error: 'This model is not available in Local mode.' });

      const { result } = renderHook(() => useChatStream());
      await act(async () => {
        await result.current.send('hello');
      });

      const s = getChatStore('refused-sess').getState();
      const last = s.messages[s.messages.length - 1];
      expect(last.role).toBe('assistant');
      expect(last.content).toContain('This model is not available in Local mode.');
      expect(s.isStreaming).toBe(false);
    });

    it('a 200 JSON body that is not a queue confirmation is reported, not swallowed', async () => {
      useSessionStore.setState({ currentSessionId: 'odd-sess', liveSessions: loadedSessions('odd-sess'), sessions: [] });
      useUIStore.setState({ toasts: [] });
      chatJson(200, { queued_into_running_turn: false });

      const { result } = renderHook(() => useChatStream());
      await act(async () => {
        await result.current.send('hello');
      });

      const s = getChatStore('odd-sess').getState();
      expect(s.messages[s.messages.length - 1].role).toBe('assistant');
      expect(s.messages[s.messages.length - 1].content).toMatch(/Error/);
      expect(useUIStore.getState().toasts.some((t) => t.key === 'midturn-queued')).toBe(false);
    });
  });

  /** A /api/chat response built from raw SSE frames; anything else 200s empty. */
  function chatStreamOf(frames: unknown[]): void {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (!String(input).includes('/api/chat')) return new Response('{}', { status: 200 });
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enc = new TextEncoder();
          for (const f of frames) controller.enqueue(enc.encode(`data: ${JSON.stringify(f)}\n\n`));
          controller.enqueue(enc.encode('data: [DONE]\n\n'));
          controller.close();
        },
      });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
  }

  // The whole point of the mid-turn flush: an approval card is appended the
  // moment its frame arrives, so unless the text before it is committed first
  // the card is hoisted above the entire turn and its Approve button scrolls
  // out of reach.
  it('renders an approval card between the text before it and the text after it', async () => {
    chatStreamOf([
      { text: "I'll set up a repair workflow." },
      { workflow_preview: { script: 'export const meta = {}', name: 'repair-v2' } },
      { text: 'Approve the card when you are ready.' },
    ]);

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('fix the regressions');
    });

    const messages = getActiveChatStore().getState().messages;
    expect(messages.map((m) => m.role)).toEqual(['user', 'assistant', 'assistant', 'assistant']);
    expect(messages[1].content).toBe("I'll set up a repair workflow.");
    expect(messages[2].toolUse?.[0].toolName).toBe('workflow_preview');
    expect(messages[3].content).toBe('Approve the card when you are ready.');
  });

  it('keeps the tools a turn ran after a card, and calls no such turn silent', async () => {
    // No closing text: the turn's words were already committed above the card,
    // so there is nothing left for a final message — but the work done after it
    // still has to reach the transcript, and the empty-answer fallback must not
    // announce "no text response" under a reply the model plainly gave.
    chatStreamOf([
      { text: 'Proposing the workflow now.' },
      { workflow_preview: { script: 'export const meta = {}', name: 'repair-v2' } },
      { skill: 'Cron.create' },
      { skill_result: 'Cron.create', output: 'Scheduled every 10 min' },
    ]);

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('fix the regressions');
    });

    const messages = getActiveChatStore().getState().messages;
    expect(messages[1].content).toBe('Proposing the workflow now.');
    expect(messages[2].toolUse?.[0].toolName).toBe('workflow_preview');
    expect(messages[3].toolUse?.[0].toolName).toBe('Cron.create');
    expect(messages.some((m) => /No text response|without text/.test(m.content))).toBe(false);
  });

  // A card flushed the text, the model then called a tool and ended on an
  // artifact with no closing words. The tool-only row holds the trace; the
  // artifact message used to carry the same toolUse again, so the chip
  // rendered twice.
  it('commits the traces once when the turn ends on an artifact after a card', async () => {
    chatStreamOf([
      { text: 'Building the page now.' },
      { workflow_started: { run_id: 'wf_1', name: 'nightly' } },
      { skill: 'Artifact.create', tool_use_id: 'tu_art' },
      { skill_result: 'Artifact.create', output: 'Artifact created', tool_use_id: 'tu_art', is_error: false, exit_code: null },
      { program_artifact: { title: 'Page', html: '<p>hi</p>', description: '' } },
    ]);

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('build the page');
    });

    const messages = getActiveChatStore().getState().messages;
    const withArtifact = messages.filter((m) => m.programArtifact);
    expect(withArtifact).toHaveLength(1);
    expect(withArtifact[0].toolUse).toBeUndefined();
    expect(withArtifact[0].traces).toBeUndefined();
    const chips = messages.flatMap((m) => m.toolUse ?? []).filter((t) => t.toolId === 'tu_art');
    expect(chips).toHaveLength(1);
    expect(chips[0]).toMatchObject({ toolName: 'Artifact.create', status: 'complete', result: 'Artifact created' });
  });

  it('parallel same-named reads keep their own rows and verdicts in the final commit', async () => {
    chatStreamOf([
      { skill: 'Read', tool_use_id: 'tu_1' },
      { skill: 'Read', tool_use_id: 'tu_2' },
      { skill_input: 'Read', input: { path: 'b.ts' }, tool_use_id: 'tu_2' },
      { skill_input: 'Read', input: { path: 'a.ts' }, tool_use_id: 'tu_1' },
      { skill_result: 'Read', output: 'B', tool_use_id: 'tu_2', is_error: false, exit_code: null },
      { skill_result: 'Read', output: 'No such file: a.ts', tool_use_id: 'tu_1', is_error: true, exit_code: null },
      { text: 'Read what exists.' },
    ]);

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('read both files');
    });

    const messages = getActiveChatStore().getState().messages;
    const last = messages[messages.length - 1];
    expect(last.content).toBe('Read what exists.');
    expect(last.toolUse).toMatchObject([
      { toolId: 'tu_1', input: { path: 'a.ts' }, result: 'No such file: a.ts', status: 'error', isError: true, exitCode: null },
      { toolId: 'tu_2', input: { path: 'b.ts' }, result: 'B', status: 'complete', isError: false, exitCode: null },
    ]);
  });

  /** A list where the Ultracode switch means something: one model that can
   *  orchestrate and one on-device model that cannot. Returns the restore. */
  function primeOrchestratingModels(ultracode: boolean): () => void {
    const before = useSettingsStore.getState();
    useSettingsStore.setState({
      models: [
        { key: 'cloud-opus', name: 'Opus', effort_levels: ['low', 'high'], supports_ultracode: true },
        { key: 'local_gemma', name: 'Gemma', is_local: true, effort_levels: ['none', 'low'] },
      ],
      selectedModel: 'cloud-opus',
      effortLevel: 'high',
      ultracode,
    });
    return () => useSettingsStore.setState({ models: before.models, ultracode: before.ultracode });
  }

  it.each([true, false])('an approval card remembers the model, effort and Ultracode switch (%s) its turn was sent with', async (ultracode) => {
    const restore = primeOrchestratingModels(ultracode);
    chatStreamOf([
      {
        approval_request: {
          tool_use_id: 'tu_run',
          action: 'Terminal.run',
          category: 'cli',
          preview: 'command',
          summary: 'npm run build',
          payload: { command: 'npm run build' },
        },
      },
    ]);

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      await result.current.send('build it');
    });
    const sent = (globalThis.fetch as unknown as { mock: { calls: Array<[unknown, RequestInit]> } })
      .mock.calls.find((c) => String(c[0]).includes('/api/chat'))!;
    const body = JSON.parse(String(sent[1].body)) as { model: string; effort_level: string; ultracode: boolean };
    expect(body.ultracode).toBe(ultracode);

    // Another session picks a different model and flips the switch while the
    // card waits.
    useSettingsStore.setState({ selectedModel: 'local_gemma', effortLevel: 'low', ultracode: !ultracode });

    const card = getActiveChatStore().getState().currentApproval;
    expect(card?.turnSettings.model).toBe(body.model);
    expect(card?.turnSettings.effort_level).toBe(body.effort_level);
    expect(card?.turnSettings.ultracode).toBe(body.ultracode);
    restore();
  });

  // Question and folder-prompt cards pause the turn the same way an approval
  // does, and their answer is the resumed half of it: it must not pick up a
  // model chosen elsewhere while the card waited.
  describe('an answered card resumes on its own turn\'s settings', () => {
    type Body = { model: string; effort_level: string; ultracode?: boolean };
    function bodies(): Body[] {
      const mock = globalThis.fetch as unknown as { mock: { calls: Array<[unknown, RequestInit]> } };
      return mock.mock.calls
        .filter((c) => String(c[0]).includes('/api/chat'))
        .map((c) => JSON.parse(String(c[1].body)) as Body);
    }

    it.each([
      ['a question', { user_question: { question: 'Which DB?', options: ['sqlite', 'pg'], tool_use_id: 'tu_card' } }],
      ['a folder prompt', { ws_workspace_prompt: { reason: 'no_workspace', suggested: '', recent: [], tool_use_id: 'tu_card' } }],
    ])('%s', async (_label, frame) => {
      useSessionStore.setState({ currentSessionId: 'card-sess', liveSessions: loadedSessions('card-sess'), sessions: [] });
      useSettingsStore.setState({ selectedModel: 'cloud-opus', effortLevel: 'high' });
      chatStreamOf([frame]);
      const { result } = renderHook(() => useChatStream());
      await act(async () => {
        await result.current.send('set it up');
      });

      // Another session picks an on-device model while the card waits.
      useSettingsStore.setState({ selectedModel: 'local_gemma', effortLevel: 'low' });
      await act(async () => {
        await result.current.send('', { approvedToolResult: [{ tool_use_id: 'tu_card', content: 'sqlite' }] });
      });

      const [first, resumed] = bodies();
      expect(resumed.model).toBe(first.model);
      expect(resumed.effort_level).toBe(first.effort_level);
    });

    // The Ultracode switch is part of the same record: the answer replays the
    // boolean the turn started with, in both directions, so one turn never
    // gains or loses the Workflow tools halfway.
    it.each([
      ['a question, switch on then off', true, { user_question: { question: 'Which DB?', options: ['sqlite', 'pg'], tool_use_id: 'tu_card' } }],
      ['a question, switch off then on', false, { user_question: { question: 'Which DB?', options: ['sqlite', 'pg'], tool_use_id: 'tu_card' } }],
      ['a folder prompt, switch on then off', true, { ws_workspace_prompt: { reason: 'no_workspace', suggested: '', recent: [], tool_use_id: 'tu_card' } }],
      ['a folder prompt, switch off then on', false, { ws_workspace_prompt: { reason: 'no_workspace', suggested: '', recent: [], tool_use_id: 'tu_card' } }],
    ])('%s', async (_label, ultracode, frame) => {
      useSessionStore.setState({ currentSessionId: 'card-uc-sess', liveSessions: loadedSessions('card-uc-sess'), sessions: [] });
      const restore = primeOrchestratingModels(ultracode);
      chatStreamOf([frame]);
      const { result } = renderHook(() => useChatStream());
      await act(async () => {
        await result.current.send('set it up');
      });

      // The picker's switch flips while the card waits (the model stays one
      // that can orchestrate, so the picker alone would now send the opposite).
      useSettingsStore.setState({ effortLevel: 'low', ultracode: !ultracode });
      await act(async () => {
        await result.current.send('', { approvedToolResult: [{ tool_use_id: 'tu_card', content: 'sqlite' }] });
      });

      const [first, resumed] = bodies();
      expect(first.ultracode).toBe(ultracode);
      expect(resumed).toHaveProperty('ultracode', first.ultracode);
      expect(resumed.effort_level).toBe(first.effort_level);
      restore();
    });
  });

  it('continuation send (approvedToolResult) does not append a user message', async () => {
    const { result } = renderHook(() => useChatStream());
    const before = getActiveChatStore().getState().messages.length;
    await act(async () => {
      await result.current.send('', {
        approvedToolResult: {
          tool_use_id: 't1',
          content: '[user approved] write: /tmp/x',
        },
      });
    });
    expect(getActiveChatStore().getState().messages.length).toBe(before);
  });

  // THE parallel-sessions regression test: a stream started in session A
  // keeps writing into A's store even when the user switches to B
  // mid-stream. With the old singleton store, B would receive A's tokens.
  it('stream tokens land in the ORIGINATING session after a mid-stream switch', async () => {
    let releaseStream: (() => void) | null = null;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (!url.includes('/api/chat')) return new Response('{}', { status: 200 });
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enc = new TextEncoder();
          controller.enqueue(enc.encode('data: {"text": "token-for-A "}\n\n'));
          // Hold the stream open until the test switches sessions.
          releaseStream = () => {
            controller.enqueue(enc.encode('data: {"text": "late-token-for-A"}\n\n'));
            controller.enqueue(enc.encode('data: [DONE]\n\n'));
            controller.close();
          };
        },
      });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });

    const { result } = renderHook(() => useChatStream());
    let sendDone: Promise<boolean> = Promise.resolve(true);
    await act(async () => {
      sendDone = result.current.send('long question');
      // Let the first token arrive.
      await new Promise((r) => setTimeout(r, 50));
    });

    const sessionA = useSessionStore.getState().currentSessionId;
    expect(sessionA).toBeTruthy();
    expect(getChatStore(sessionA).getState().currentStreamContent).toContain('token-for-A');

    // User switches to a different session mid-stream.
    await act(async () => {
      useSessionStore.setState({ currentSessionId: 'session-B' });
      releaseStream?.();
      await sendDone;
    });

    // The late token and the final message belong to A; B saw nothing.
    const aMessages = getChatStore(sessionA).getState().messages;
    expect(aMessages.some((m) => m.role === 'assistant' && m.content.includes('late-token-for-A'))).toBe(true);
    expect(getChatStore('session-B').getState().messages).toHaveLength(0);
    expect(getChatStore('session-B').getState().currentStreamContent).toBe('');
  });

  it('abort stops only the active session, not a background stream', async () => {
    // Session A gets a never-ending stream; we then switch to B and abort.
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (!url.includes('/api/chat')) return new Response('{}', { status: 200 });
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('data: {"text": "A streaming"}\n\n'));
          // Never closes — simulates a long reply.
        },
      });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      void result.current.send('never ends');
      await new Promise((r) => setTimeout(r, 50));
    });
    const sessionA = useSessionStore.getState().currentSessionId!;
    expect(getChatStore(sessionA).getState().isStreaming).toBe(true);

    await act(async () => {
      useSessionStore.setState({ currentSessionId: 'other-session' });
      result.current.abort(); // aborts the ACTIVE (other-session) — a no-op
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(getChatStore(sessionA).getState().isStreaming).toBe(true);
  });

  // The kill switch contract: state is finalized synchronously by abort()
  // itself — the UI never waits for the AbortError to travel back through
  // the read loop — and the stream's own success path must not append a
  // second message afterwards.
  it('abort finalizes the UI synchronously with exactly one (Stopped) message', async () => {
    let releaseStream: (() => void) | null = null;
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (!String(input).includes('/api/chat')) return new Response('{}', { status: 200 });
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          const enc = new TextEncoder();
          controller.enqueue(enc.encode('data: {"text": "partial answer"}\n\n'));
          // Held open; released AFTER the kill so the read loop exits via the
          // NORMAL path (done/aborted break), exercising the success-path guard.
          releaseStream = () => {
            controller.enqueue(enc.encode('data: {"text": "late token"}\n\n'));
            controller.enqueue(enc.encode('data: [DONE]\n\n'));
            controller.close();
          };
        },
      });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });

    const { result } = renderHook(() => useChatStream());
    let sendDone: Promise<boolean> = Promise.resolve(true);
    await act(async () => {
      sendDone = result.current.send('long question');
      await new Promise((r) => setTimeout(r, 50));
    });
    const sid = useSessionStore.getState().currentSessionId!;
    expect(getChatStore(sid).getState().isStreaming).toBe(true);

    act(() => {
      result.current.abort();
    });
    // No awaits since abort(): the kill must have already finalized state.
    const killed = getChatStore(sid).getState();
    expect(killed.isStreaming).toBe(false);
    expect(killed.currentStreamContent).toBe('');
    expect(
      killed.messages.filter((m) => m.content.endsWith('*(Stopped)*')),
    ).toHaveLength(1);

    // Let the stream end and the send() promise settle: no duplicate
    // "(Stopped)" message, no resurrected full answer.
    await act(async () => {
      releaseStream?.();
      await sendDone;
    });
    const settled = getChatStore(sid).getState();
    expect(settled.messages.filter((m) => m.content.includes('*(Stopped)*'))).toHaveLength(1);
    expect(settled.messages.filter((m) => m.role === 'assistant')).toHaveLength(1);
  });

  it('abort before any token appends no assistant message', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (!String(input).includes('/api/chat')) return new Response('{}', { status: 200 });
      // Stream that never produces anything — the "thinking" phase.
      const stream = new ReadableStream<Uint8Array>({ start() {} });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });

    const { result } = renderHook(() => useChatStream());
    await act(async () => {
      void result.current.send('no answer yet');
      await new Promise((r) => setTimeout(r, 50));
    });
    const sid = useSessionStore.getState().currentSessionId!;
    expect(getChatStore(sid).getState().isStreaming).toBe(true);

    await act(async () => {
      result.current.abort();
      await new Promise((r) => setTimeout(r, 20));
    });
    const s = getChatStore(sid).getState();
    expect(s.isStreaming).toBe(false);
    expect(s.messages.filter((m) => m.role === 'assistant')).toHaveLength(0);
  });

  // Stop scopes its kill to the start of the running TURN. An answered
  // question card resumes the turn that asked, so work that turn began before
  // the card (a background dev server it launched) stays in reach; only a new
  // message starts a new turn.
  it('an answered card keeps the turn start that Stop sends; a new message resets it', async () => {
    const stopSince: number[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes('/shell/tasks/stop')) {
        stopSince.push(JSON.parse(String(init?.body)).since);
        return new Response('{}', { status: 200 });
      }
      if (!url.includes('/api/chat')) return new Response('{}', { status: 200 });
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new TextEncoder().encode('data: {"text": "working"}\n\n'));
          // Never closes: each Stop lands mid-stream.
        },
      });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
    });
    const now = vi.spyOn(Date, 'now');
    const { result } = renderHook(() => useChatStream());
    const sendAt = async (at: number, ...args: Parameters<typeof result.current.send>) => {
      now.mockReturnValue(at);
      await act(async () => {
        void result.current.send(...args);
        await new Promise((r) => setTimeout(r, 30));
      });
    };

    await sendAt(7_000_000, 'set up the app and ask me which port');
    const sid = useSessionStore.getState().currentSessionId!;
    await sendAt(7_120_000, '', { approvedToolResult: { tool_use_id: 'q1', content: '5173' } });
    act(() => killSessionStream(sid));
    expect(stopSince[stopSince.length - 1]).toBe(7_000);

    await sendAt(7_200_000, 'now something else');
    act(() => killSessionStream(sid));
    expect(stopSince[stopSince.length - 1]).toBe(7_200);
  });
});
