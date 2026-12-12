/**
 * useChatStream — SSE chat stream handler.
 *
 * Parallel-sessions contract: a send binds its OWNING session's chat
 * store at send time and never lets go. The stream keeps writing into
 * that session — visible or not — while the user switches around. One
 * in-flight stream per session (a re-send aborts only that session's
 * stream), up to MAX_ACTIVE_SESSIONS sessions active at once.
 *
 * The SSE parsing engine (readSSEStream) lives in ./chatStream/sseStream,
 * the approval-continuation pump (sendApprovalContinuation) in
 * ./chatStream/approvalContinuation, and the team-report folding helpers in
 * ./chatStream/teamProgress. This file keeps the React hook that wires them
 * to component state.
 */
import { useCallback, useEffect } from 'react';
import { streamFetch } from '@/api/streamSocket';
import {
  countActiveSessions,
  getChatStore,
  getTranscriptionStore,
  sessionHydration,
} from '@/stores/sessionRuntimes';
import { reloadHistory, sessionFolder, useSessionStore } from '@/stores/sessionStore';
import { awaitRecovery } from '@/stores/reconnectRecovery';
import { newRowId } from '@/stores/chatStore';
import { refreshSessionUsage } from '@/stores/sessionUsage';
import { useSettingsStore } from '@/stores/settingsStore';
import { fillModelSettings, sessionModelView } from '@/stores/sessionModelSettings';
import { modelSettingsRecord } from '@/stores/modelSettingsResolve';
import { useUIStore } from '@/stores/uiStore';
import type { ChatMessage, ToolUseEvent } from '@/types/chat';
import { toError } from '@/utils/toError';
import { ensureRetentionEnabled } from '@/components/chat/dataRetentionConsent';
import { _sseEventLog, committedToolUse, readSSEStream } from './chatStream/sseStream';
import { emptyResponseFallback } from './chatStream/emptyResponse';
import { autoTitleFailed, requestAutoTitle } from './chatStream/autoTitle';
import { pausedTurnSettings, turnModelSettings } from './chatStream/turnSettings';
import { buildHistoryPayload } from './chatStream/history';
import {
  abortSessionStream,
  buildStoppedMessage,
  hasLiveStream,
  killSessionStream,
  registerStreamController,
  releaseStreamController,
  wasKillFinalized,
} from './chatStream/streamControl';
import { closeWaitingCards, sessionIdle } from './chatStream/waitingCards';
import { resetStuckSession } from './chatStream/clearConversation';

export interface SendOptions {
  forceSkill?: string;
  /** What the user's chat bubble shows, when it should differ from the
   *  `question` sent to the model — e.g. a bare `/skill` command whose
   *  payload carries a synthetic anchor sentence the user never typed. */
  displayText?: string;
  /** The command `displayText` stands for, recorded on the user row so the
   *  row can be sent again (./chatStream/resend). */
  command?: ChatMessage['command'];
  hideUserMessage?: boolean;
  /** Either a single tool_result (single AskUser / approval) or
   *  an array (multi-question batch submit from a tabbed card). The backend
   *  accepts both shapes via /api/chat. */
  approvedToolResult?:
    | { tool_use_id: string; content: string }
    | Array<{ tool_use_id: string; content: string }>;
  attachmentIds?: string[];
  attachmentNames?: string[];
  /** Omitted: the chat active at call time. Null: a new chat. */
  sessionId?: string | null;
  /** The id of the user row this send adds: an edit's new version head
   *  (./chatStream/versions). Default: a new id. */
  rowId?: string;
  /** A turn the app starts on its own because background commands this
   *  session started have finished (./backgroundWake): the server words the
   *  request, nothing is asked of the user, and the composer keeps focus. */
  runtimeWake?: { task_ids: string[] };
  /** The `starting` leg this send continues (a /file upload, see
   *  ./chatStream/workspaceFileTurn): a refused send ends that leg, and
   *  never a leg it does not own. */
  leg?: number;
  /** Send only when the session is idle at the moment the send claims it:
   *  no turn starting or streaming, and no approval, question or folder card
   *  waiting (a typed message would close those cards). Checked after the
   *  consent prompt, with no await between the check and the claim, so a
   *  turn that started meanwhile is never replaced. A busy session refuses
   *  with a toast and nothing is sent (`/init`). */
  onlyIfIdle?: boolean;
}

export interface UseChatStreamReturn {
  /** Resolves to false when the turn was refused before the server ran it
   *  (consent declined, the parallel ceiling, a busy session), else true. */
  send: (question: string, opts?: SendOptions) => Promise<boolean>;
  /** Send a message while a turn for this session is ALREADY streaming.
   *  Delivered into that running turn instead of starting (or being
   *  refused by) a second one — see server/chat/engine/midturn_inbox.py.
   *  Resolves to whether it was actually delivered (strictly binary: no
   *  message is shown, and no state changes, unless this is true). */
  sendMidTurn: (question: string) => Promise<boolean>;
  abort: () => void;
}

/** What the user's bubble shows: `displayText` (what the user typed) when
 *  the send gives one, because the payload `question` of a /skill send may be
 *  only the words after the command, or a synthetic anchor sentence that must
 *  never be rendered. */
export function buildDisplayQuestion(
  question: string,
  opts?: Pick<SendOptions, 'displayText'>,
): string {
  return opts?.displayText ?? question;
}

/** The user-facing parallelism ceiling: how many sessions may be ACTIVE
 *  (streaming / mid-approval / recording) at once. The transport sets no
 *  lower bound: each active session's stream is a WebSocket
 *  (src/api/streamSocket.ts), which the web view's 6-connection limit does
 *  not count, and on the server each model call runs on a thread of its own
 *  (server/infrastructure/own_thread.py). The chat tool pool
 *  (server/chat/__init__.py) is sized from this number. */
export const MAX_ACTIVE_SESSIONS = 8;

/** A JSON answer from /api/chat: the "queued into the running turn" reply
 *  (server/chat/routes.py) or a refusal carrying its reason. */
interface ChatJsonReply {
  queued_into_running_turn?: boolean;
  error?: string;
  /** Sent only when the route can identify skips that cannot resume this pause. */
  rejected_skip_ids?: string[];
  /** STALE_HISTORY: the request carried an older history_rev than the
   *  stored chat (a Clear or a versions operation came first); nothing of it
   *  was queued or run (server/chat/request_rev.py). */
  error_code?: string;
  detail?: unknown;
}

/** A refusal of a request sent before the chat's history changed: this
 *  window's copy is old, so it loads the stored chat again. */
function reloadIfStale(sessionId: string, data: ChatJsonReply | null): void {
  if (data?.error_code !== 'STALE_HISTORY') return;
  reloadHistory(sessionId).catch((err) => console.warn('Failed to reload the chat history:', err));
}

function isJsonReply(response: Response): boolean {
  return (response.headers.get('content-type') || '').includes('application/json');
}

async function readJsonReply(response: Response): Promise<ChatJsonReply | null> {
  try {
    const data: unknown = await response.json();
    return data && typeof data === 'object' ? (data as ChatJsonReply) : null;
  } catch {
    return null;
  }
}

/** The reason a JSON reply gives, in the server's own words when it has any. */
function jsonReplyError(data: ChatJsonReply | null, status: number): string {
  if (data?.error) return data.error;
  if (typeof data?.detail === 'string' && data.detail) return data.detail;
  return `Chat request failed: unexpected reply (HTTP ${status})`;
}

/** The one notice for "your text went into the turn already running in this
 *  session", shared by the composer's steer path and a full send the server
 *  queued the same way. */
function toastQueuedIntoRunningTurn(): void {
  useUIStore.getState().addToast({
    type: 'info',
    message:
      'Added to the running turn. The assistant reads it right away while it is still thinking, else after its current step, and answers it below your message.',
    duration: 5000,
    key: 'midturn-queued',
    persist: false,
  });
}

/** A send that replaced this session's own live stream got queued into
 *  that stream's turn, which is closing: say so, since no reply will come. */
function toastQueuedIntoReplacedTurn(): void {
  useUIStore.getState().addToast({
    type: 'error',
    message:
      'Not answered: the turn this message replaced was still closing on the server and took the message, so no reply will come. Use Regenerate on your message to send it again.',
    duration: 8000,
    key: 'queued-into-replaced-turn',
    source: 'chat',
  });
}

// Sessions with a mid-turn message still waiting for the server's answer.
// The composer keeps the text until the server confirms it, so a slow
// confirmation looked like a message that went nowhere and invited another
// Enter; every press posted the same text again, and once the server caught
// up it queued each copy into the running turn.
const midTurnInFlight = new Set<string>();


/** A send refused before its stream opened. The leg still starting for it
 *  (a /file upload, `opts.leg`) ends with it, or the session would look busy
 *  with nothing running. Only that leg: a send that owns no leg leaves the
 *  session's phase alone, so it never ends another turn's upload. */
function refuseSend(sessionId: string | null | undefined, leg: number | undefined): false {
  if (sessionId && leg !== undefined) {
    const chat = getChatStore(sessionId).getState();
    if (chat.turnPhase === 'starting' && chat.turnSeq === leg) chat.finishStream(undefined, leg);
  }
  return false;
}

/** Whether the session's metadata (and with it its own model settings) is
 *  loaded, after the load still in flight for it (a session opened from the
 *  sidebar or restored at startup). Without it a turn would run on the
 *  latest pick of another session, and the server never reads the session's
 *  stored settings because the body names them. */
async function sessionMetaLoaded(sessionId: string): Promise<boolean> {
  const loaded = () => !!useSessionStore.getState().liveSessions[sessionId];
  if (loaded()) return true;
  await sessionHydration(sessionId);
  return loaded();
}

/**
 * Send one chat turn and stream its answer into the owning session (the one
 * active at call time, or `opts.sessionId`). Everything after the call is
 * bound to that session. A module function, not only the hook's, so the
 * background wake (./chatStream/backgroundWake) can start a turn too.
 * Resolves to false when the turn was refused before the server ran it.
 */
export async function sendChatTurn(question: string, opts?: SendOptions): Promise<boolean> {
  const sessionStore = useSessionStore.getState;

  // Bind before the first wait. An explicit null came from the welcome
  // composer: it starts a session, never sends into a newly selected chat.
  const boundSessionId = opts?.sessionId === undefined ? sessionStore().currentSessionId : opts.sessionId;
  // A fresh send waits until its chat holds the rows the event channel
  // missed while it was down (stores/reconnectRecovery). A continuation and
  // a wake do not wait. On a failure the recovery says why in a toast.
  if (!opts?.approvedToolResult && !opts?.runtimeWake && !(await awaitRecovery(boundSessionId))) {
    return refuseSend(boundSessionId, opts?.leg);
  }
  // The turn runs on the bound session's own settings: a session still
  // loading is waited for, and one that did not load is not sent into.
  if (boundSessionId && !(await sessionMetaLoaded(boundSessionId))) {
    if (!opts?.runtimeWake) {
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Not sent: this chat has not loaded. Open it again from the sidebar, then send.',
        duration: 5000,
        key: 'send-unloaded',
        source: 'chat',
      });
    }
    return refuseSend(boundSessionId, opts?.leg);
  }
  const settings = useSettingsStore.getState();

  // Model + effort + Ultracode of the BOUND session (the welcome composer:
  // the latest pick, which the session it creates stores as its own).
  // Resolved once: the body carries them, and any card this turn pauses on
  // keeps the same values so the resumed half can never finish on different
  // settings than it started. An answer to a question or folder prompt IS
  // such a resumed half: it runs on the settings recorded with its card, not
  // on what the session's picker shows now.
  const sessionRecord = modelSettingsRecord(sessionModelView(boundSessionId));
  const answered = opts?.approvedToolResult;
  const settingsForTurn = (answered && boundSessionId && pausedTurnSettings(
    getChatStore(boundSessionId).getState().messages,
    (Array.isArray(answered) ? answered : [answered]).map((a) => a.tool_use_id),
  )) || turnModelSettings(boundSessionId);

  // Gate Mythos-class models (e.g. Fable 5) behind data-retention consent.
  // The gate tests the model this turn runs on: an answered card resumes on
  // its own saved model, which can differ from the picker's. A saved model
  // that is no longer in the list has no flag to test, so the gate passes
  // and the server decides. If the user declines, abort the send.
  const turnModel = settings.models.find((m) => m.key === settingsForTurn.model);
  if (turnModel?.requires_data_retention && !settings.dataRetentionEnabled) {
    // A wake asks nothing of the user: without consent it does not run.
    if (opts?.runtimeWake) return false;
    const ok = await ensureRetentionEnabled(turnModel.name ?? turnModel.key);
    if (!ok) return refuseSend(boundSessionId, opts?.leg);
  }

  const activeSessionId = boundSessionId ?? sessionStore().createSession(undefined, sessionRecord);

  // The idle claim: synchronous from here to the claim below (abort, close
  // the waiting cards, start the turn), so nothing can start in between.
  if (opts?.onlyIfIdle && !sessionIdle(activeSessionId)) {
    useUIStore.getState().addToast({
      type: 'info',
      message: 'Not sent: this chat is busy or waits on a card. Wait for the reply, or answer the card, then try again.',
      duration: 4000,
      key: 'send-busy',
      persist: false,
    });
    return false;
  }
  const chat = getChatStore(activeSessionId);
  const store = () => chat.getState();

  // Parallelism ceiling: activating a session beyond the cap gets a
  // warning, not a queue. Re-sends/continuations in an already-active
  // session always pass.
  const alreadyActive = store().isStreaming || store().currentApproval !== null;
  if (!alreadyActive && countActiveSessions(activeSessionId) >= MAX_ACTIVE_SESSIONS) {
    // A wake checks the ceiling itself and waits for a free slot.
    if (opts?.runtimeWake) return false;
    useUIStore.getState().addToast({
      type: 'error',
      message: `${MAX_ACTIVE_SESSIONS} sessions are already active. Wait for one to finish (or stop it) before starting another.`,
      duration: 5000,
      key: 'parallel-cap',
      source: 'chat',
    });
    return false;
  }

  // Abort any in-flight stream FOR THIS SESSION only. Remember whether
  // there was one: the server releases that turn's slot only once it sees
  // the disconnect, so for a moment it still counts the turn as running and
  // may queue this send into the very turn just cancelled here. (A leg
  // still running its approved action holds no server slot.)
  const replacesLiveStream =
    hasLiveStream(activeSessionId) && store().turnPhase !== 'approvedAction';
  abortSessionStream(activeSessionId);

  const isContinuation = !!opts?.approvedToolResult;

  // A new message closes the cards the session waits on and continues
  // their paused turn (./chatStream/waitingCards). A wake is the app's own
  // turn, not the user's answer, so it leaves them.
  if (!isContinuation && !opts?.runtimeWake) closeWaitingCards(activeSessionId);
  const skippedCards = isContinuation || opts?.runtimeWake ? [] : [...store().skippedCards];

  // Add user message (unless hidden or continuation)
  // The id the store gave the user row: a 409 below takes it back.
  let userRowId: string | undefined;
  if (!opts?.hideUserMessage && !isContinuation) {
    const displayQuestion = buildDisplayQuestion(question, opts);
    const userMsg: ChatMessage = {
      ...(opts?.rowId ? { id: opts.rowId } : {}),
      role: 'user',
      content: displayQuestion,
      timestamp: new Date().toISOString(),
      ...(opts?.attachmentNames?.length ? { attachmentNames: opts.attachmentNames } : {}),
      ...(opts?.attachmentIds?.length ? { attachmentIds: opts.attachmentIds } : {}),
      ...(opts?.command ? { command: opts.command } : {}),
    };
    store().addMessage(userMsg);
    userRowId = store().messages[store().messages.length - 1]?.id;
  }

  // A genuinely new turn (not a continuation) starts with a clean auto-mode
  // breaker notice — it's turn-scoped on the backend too (reset_auto_mode_breaker
  // fires on the same is_new_turn signal), so a banner left over from a prior
  // turn must not linger into this one.
  if (!isContinuation) {
    store().clearAutoModeBreaker();
    // The offer was about the turn before this one.
    store().setCodeChecksOffer(null);
  }

  // A session saved before sessions owned their settings stores what this
  // turn shows at its first turn (fill only: a stored key stays).
  fillModelSettings(activeSessionId, sessionRecord);

  const leg = store().startTurn('streaming');

  const controller = new AbortController();
  // An answered question or folder card resumes the turn that asked; only a
  // new message starts a turn (the `since` a Stop scopes its kill to).
  registerStreamController(activeSessionId, controller, { startsTurn: !isContinuation });

  // Build transcript from the OWNING session's transcript store. Keep the
  // speaker label on every line (same format as the panel/sidebar exports)
  // so summary skills can attribute lines and list attendees from diarization.
  const { segments, speakerNames } = getTranscriptionStore(activeSessionId).getState();
  const withSpeakers = (segs: typeof segments) =>
    segs.map(s => `[${speakerNames[s.speaker] ?? s.speaker}] ${s.text}`).join('\n');
  const transcript = withSpeakers(segments);

  // Build history (exclude just-added user message). UI-only rows
  // (role='cron_event') are filtered here too — the backend filters
  // again via visible_chat_history() as defence-in-depth, but it's
  // wasteful to ship them over the wire.
  // A wake added no message of its own (its words come from the server), so
  // the last row, the result that woke it, travels as history.
  const cappedHistory = buildHistoryPayload(store().messages, isContinuation || !!opts?.runtimeWake);

  const body: Record<string, unknown> = {
    question,
    transcript,
    history: cappedHistory,
    // The revision of the chat this history is a part of: the summary a
    // long turn leaves is stored only in that revision
    // (server/chat/turn_end_compaction.py).
    history_rev: store().historyRev,
    attachment_ids: opts?.attachmentIds ?? [],
    attachment_names: opts?.attachmentNames ?? [],
    ...settingsForTurn,
    force_skill: opts?.forceSkill ?? null,
    session_id: activeSessionId,
    // The folder the session was started in: the server makes the home of a
    // session it has not stored yet there (server/chat/routes.py).
    session_folder: sessionFolder(activeSessionId),
    // Local thinking and tools have no per-turn client flags: the backend
    // keys both on the model registry's capability flags. The CTX slider value DOES ride on every turn: it is the source of
    // truth for the llama-server context size, so a lazy server start after
    // a backend restart can never run at a stale size (the chip and the
    // server always agree). Ignored by cloud models.
    local_context_window: settings.localContextWindow,
    session_denials: store().sessionDenials,
    session_approvals: store().sessionApprovals,
    approved_tool_result: opts?.approvedToolResult ?? null,
    ...(skippedCards.length > 0 ? { skipped_cards: skippedCards } : {}),
    ...(opts?.runtimeWake ? { runtime_wake: opts.runtimeWake } : {}),
  };
  // MCP servers are resolved by the backend from each server's persisted
  // `enabled` flag (toggled live in Settings > MCP), so we don't send a
  // per-request override.

  let fullResponse = '';

  try {
    // A reply streams for minutes: over a WebSocket (@/api/streamSocket).
    const response = await streamFetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: controller.signal,
    });

    if (response.status === 409) {
      // Server-side same-session guard: this session already has a stream in
      // flight (another tab, or a previous reply whose connection was
      // suspended/abandoned). Surface the server's actionable guidance: the
      // slot auto-reclaims after a short timeout, or the user can reset it
      // now from the toast. A refusal with an error_code (the model, a stale
      // or unreadable history) is not a busy session: no reset there.
      // The server did not take the message: its bubble goes, and the
      // composer gets the text back (ChatInput), so it shows one time.
      if (userRowId) {
        store().setMessages(store().messages.filter((m) => m.id !== userRowId));
      }
      store().finishStream(undefined, leg);
      // A wake that found a turn running has nothing to say: that turn
      // carries the results in its history.
      if (opts?.runtimeWake) return false;
      let msg = 'This session is busy. If it looks stuck, reset it.';
      const data = await readJsonReply(response);
      const rejected = data?.rejected_skip_ids;
      if (Array.isArray(rejected)) store().clearSkippedCards(skippedCards.filter((id) => rejected.includes(id)));
      if (data?.error) msg = data.error;
      reloadIfStale(activeSessionId, data);
      useUIStore.getState().addToast({
        type: 'error',
        message: msg,
        duration: 6000,
        key: 'parallel-409',
        source: 'chat',
        action: data?.error_code ? undefined : { label: 'Reset session', run: () => void resetStuckSession(activeSessionId) },
      });
      return false;
    }
    // A JSON body is never an SSE stream. The server answers a send that
    // lands while a turn is still running in this session by queueing the
    // text into that turn, and every refusal carries its reason as JSON.
    // Handing either to the SSE reader parsed zero events and ended the
    // send in total silence: no reply, no toast, no error.
    if (isJsonReply(response)) {
      const data = await readJsonReply(response);
      if (response.ok && data?.queued_into_running_turn === true) {
        // The user's bubble stays and the thinking indicator ends here.
        store().finishStream(undefined, leg);
        if (replacesLiveStream) {
          // The running turn the server queued into is the one this send
          // just aborted: it ends on the disconnect and nothing answers.
          toastQueuedIntoReplacedTurn();
        } else {
          // Delivered into a turn that really runs; say where it went.
          toastQueuedIntoRunningTurn();
        }
        return true;
      }
      throw new Error(jsonReplyError(data, response.status));
    }
    if (!response.ok || !response.body) {
      throw new Error(`Chat request failed: ${response.status}`);
    }
    // The server resumed their turn: the closed cards are spent.
    if (skippedCards.length > 0) store().clearSkippedCards(skippedCards);

    const result = await readSSEStream(response, activeSessionId, controller.signal, settingsForTurn);
    // A kill switch may have finalized this stream while the read loop was
    // draining (signal.aborted exits the loop NORMALLY, landing here on the
    // success path) — appending anything now would resurrect the answer.
    if (wasKillFinalized(controller)) return true;
    fullResponse = result.fullResponse;

    // Empty-answer message: see ./chatStream/emptyResponse (shared with the
    // approval-resume leg).
    // Skip when a user_question was emitted — the question card IS the response
    // — and when a mid-turn card already flushed this turn's text into the
    // transcript, where "no text response from the model" would be a lie
    // printed directly under the model's own paragraphs.
    if (
      !fullResponse &&
      !result.hasPendingApprovals &&
      !result.hasUserQuestion &&
      result.flushedSegments === 0
    ) {
      fullResponse = emptyResponseFallback(store());
    }

    // Build tool trace entries from accumulated skill data.
    const finalToolUse: ToolUseEvent[] = result.skillTraces.map(committedToolUse);

    // When the turn has no text of its own but did work, add a message with
    // the accumulated tool traces so they don't vanish when finishStream
    // clears the streaming state. Two ways to get there: a pending approval
    // paused the turn, or a card flushed the text above it and the model
    // called more tools before ending. Team reports folded so far ride along
    // — neither case may orphan a live team card.
    let toolRowAdded = false;
    if (
      !fullResponse &&
      (result.hasPendingApprovals || result.flushedSegments > 0) &&
      finalToolUse.length > 0
    ) {
      store().addMessage({
        role: 'assistant',
        content: '',
        timestamp: new Date().toISOString(),
        toolUse: finalToolUse,
        teamReports: store().takeTeamReports(),
        _thinkingMs: result.thinkingMs > 0 ? Math.round(result.thinkingMs) : undefined,
        _thinkingText: result.thinkingText || undefined,
        _thinkingOpen: (result.thinkingText && store().thinkingOpen) || undefined,
      });
      toolRowAdded = true;
    }
    // That row holds the turn's traces now. A final message still built
    // below (an artifact, a visual or a plan with no closing text) must not
    // show the same chips a second time.
    const toolUseForFinal = toolRowAdded ? [] : finalToolUse;

    // Atomically stop streaming AND add the final message in a single
    // store update so there's no render frame where neither the streaming
    // bubble nor the final message is visible (prevents flicker).
    //
    // The program_artifact event was deliberately deferred (see
    // readSSEStream) so that the artifact card renders BELOW the
    // explanation text in the same message, instead of above the text in
    // an earlier message that also re-displayed the same tool chips.
    // A round with no text but an artifact, visual or plan still commits a
    // message (with empty content) so the card renders.
    const finalContent = fullResponse;
    // Move the turn-local team reports onto the message being committed —
    // this is what makes the agent rows permanent (and persisted, since
    // chat_history serializes messages verbatim). Returns undefined if an
    // earlier commit site (approval pause) already took them.
    const turnTeamReports = store().takeTeamReports();
    const assistantMsg: ChatMessage | undefined = (finalContent || result.pendingArtifact || result.pendingVisuals.length > 0 || result.pendingPlan || turnTeamReports)
      ? {
          role: 'assistant',
          content: finalContent,
          timestamp: new Date().toISOString(),
          skills: result.skillsUsed.length > 0 ? result.skillsUsed : undefined,
          traces: toolUseForFinal.length > 0 ? result.skillTraces : undefined,
          toolUse: toolUseForFinal.length > 0 ? toolUseForFinal : undefined,
          teamReports: turnTeamReports,
          programArtifact: result.pendingArtifact ?? undefined,
          visuals: result.pendingVisuals.length > 0 ? result.pendingVisuals : undefined,
          plan: result.pendingPlan ?? undefined,
          _thinkingMs: result.thinkingMs > 0 ? Math.round(result.thinkingMs) : undefined,
          _thinkingText: result.thinkingText || undefined,
          _thinkingOpen: (result.thinkingText && store().thinkingOpen) || undefined,
          _usage: result.usage,
        }
      : undefined;
    store().finishStream(assistantMsg, leg);

    // Auto-generate the title ONCE, after the first exchange (fire-and-forget,
    // don't block UI). Reads the OWNING session's metadata, not the viewed one.
    // Skipping when a title already exists (custom or generated) keeps the name
    // stable instead of re-titling every turn.
    const msgs = store().messages;
    if (msgs.length >= 2 && activeSessionId && !isContinuation) {
      const liveSession = sessionStore().liveSessions[activeSessionId];
      if (
        liveSession && !liveSession.customTitle && !liveSession.generatedTitle
        && !autoTitleFailed(activeSessionId)
      ) {
        // Role-labelled so the model titles from the user's request, not the
        // assistant's prose (mirrors how Claude names a conversation).
        const convoText = msgs
          .filter(m => m.role === 'user' || m.role === 'assistant')
          .map(m => `${m.role === 'user' ? 'User' : 'Assistant'}: ${m.content}`)
          .join('\n')
          .slice(0, 2000);
        void requestAutoTitle(activeSessionId, convoText, title =>
          sessionStore().updateSessionTitle(activeSessionId, title, false));
      }
    }

  } catch (err) {
    if (toError(err).name === 'AbortError') {
      // The kill switch already finalized UI state (and appended the
      // "(Stopped)" message) synchronously; only a plain re-send abort
      // still needs the fallback finalization here.
      if (!wasKillFinalized(controller)) {
        // Same commit as the kill switch: partial prose, the tool activity
        // shown so far and any live team card land as one "(Stopped)"
        // message in the same pass that clears the streaming state.
        store().finishStream(buildStoppedMessage(store()), leg);
      }
    } else {
      console.error('[Chat] Error:', err);
      const errorMsg = err instanceof Error ? err.message : 'Chat request failed';
      store().finishStream({
        role: 'assistant',
        content: `*Error: ${errorMsg}*`,
        timestamp: new Date().toISOString(),
      }, leg);
    }
  } finally {
    releaseStreamController(activeSessionId, controller);
    // Ensure this leg is closed (no-op if finishStream already ran, or a
    // newer leg took the session over).
    if (store().isStreaming) store().finishStream(undefined, leg);
    // The recorded rounds now include this turn's: their pricing note (a
    // GPT round's dated list-rate note) and estimate count reach the readout.
    void refreshSessionUsage(activeSessionId);
    // Re-focus chat input, unless the app started this turn: the user may be
    // typing somewhere else.
    if (!opts?.runtimeWake) {
      const chatInput = document.getElementById('chatInput');
      chatInput?.focus();
    }
  }
  return true;
}

/**
 * Bind the composer's operations to its session, including commands that
 * call send after a wait. Without a binding, use the chat active at call time.
 */
export function useChatStream(sessionId?: string | null): UseChatStreamReturn {
  // Re-attach the live SSE event log to ``window.__lastSSE`` on each
  // mount so HMR doesn't strand devtools subscribers on a stale array.
  useEffect(() => {
    window.__lastSSE = _sseEventLog;
    return () => {
      // Leave the reference in place on unmount — devtools probes are
      // single-shot reads, not subscriptions, so a stale-but-correct
      // pointer is better than ``undefined`` between mounts.
    };
  }, []);

  const send = useCallback(
    (question: string, opts?: SendOptions) => sendChatTurn(question, { sessionId, ...opts }),
    [sessionId],
  );

  // Send a message while THIS session's turn is already streaming. Unlike
  // `send`, this never touches the running stream's AbortController or
  // `isStreaming` — the ORIGINAL turn keeps owning both. Strictly binary, on
  // purpose: either the backend confirms it queued the text into the inbox
  // the running turn drains (server/chat/engine/midturn_inbox.py) and the
  // message appears, or nothing is shown and the caller is told it wasn't
  // delivered — never a silent middle state where the message looks sent
  // but wasn't, or quietly turns into something else. Returns whether it was
  // delivered, so the composer only clears the input on confirmed success.
  const sendMidTurn = useCallback(async (question: string): Promise<boolean> => {
    const activeSessionId = sessionId === undefined ? useSessionStore.getState().currentSessionId : sessionId;
    if (!activeSessionId) {
      // Every outcome of a send attempt tells the user what happened; a
      // silent false would look like a dead Enter key.
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Not delivered: this window has no active session to add the message to.',
        duration: 5000,
      });
      return false;
    }

    // No stream is open yet, so no turn holds the server's slot and the server
    // would refuse this anyway. Say what is actually happening instead of "no
    // longer running".
    const phase = getChatStore(activeSessionId).getState().turnPhase;
    if (phase === 'approvedAction' || phase === 'starting') {
      useUIStore.getState().addToast({
        type: 'error',
        message: phase === 'approvedAction'
          ? 'Not sent: the approved action is still running, and the turn resumes as soon as it finishes. Send your message once the reply is streaming, or press Stop.'
          : 'Not sent: the turn is still getting ready (uploading a file). Send your message once the reply is streaming, or press Stop.',
        duration: 5000,
      });
      return false;
    }

    // One delivery at a time per session: a second message waits until the
    // first is confirmed or refused, so a retry can never double-queue it.
    if (midTurnInFlight.has(activeSessionId)) {
      useUIStore.getState().addToast({
        type: 'info',
        message: 'Still delivering your last message to the running turn. Your text stays in the box until it lands.',
        duration: 4000,
        key: 'midturn-in-flight',
      });
      return false;
    }
    midTurnInFlight.add(activeSessionId);

    // Held below the live reply from now on, not from the confirmation: the
    // turn can read the message (and its stream place it) before the reply to
    // this request arrives. A stream that already ended has no one to place
    // it; the message joins the transcript once delivery is confirmed.
    const chat = getChatStore(activeSessionId).getState();
    const note: ChatMessage = { id: newRowId(), role: 'user', content: question, timestamp: new Date().toISOString() };
    const held = chat.isStreaming;
    if (held) chat.queueMidTurnNote(note);

    let delivered = false;
    let stale: ChatJsonReply | null = null;
    try {
      // Deliberately a minimal body: the backend only needs `question`,
      // `session_id` and `history_rev` to queue it into the turn that's
      // actually running.
      // `midturn` tells it this body may ONLY be queued: if the turn took its
      // last look at the inbox before the request arrived, the backend
      // answers 409 instead of starting a fresh turn from an incomplete
      // body, and that outcome is reported as NOT delivered. That window
      // opens at the last look and lasts until [DONE], a moment
      // (server/chat/engine/runner.py).
      const response = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // The revision of the chat the message was typed in: one sent
        // before a Clear is refused (server/chat/request_rev.py).
        body: JSON.stringify({
          question,
          session_id: activeSessionId,
          midturn: true,
          history_rev: getChatStore(activeSessionId).getState().historyRev,
        }),
      });
      // Delivered only when the server SAYS it queued the text; a 200 alone
      // (or any other JSON body) is not a confirmation.
      if (isJsonReply(response)) {
        const data = await readJsonReply(response);
        delivered = response.ok && data?.queued_into_running_turn === true;
        if (data?.error_code === 'STALE_HISTORY') stale = data;
      } else {
        void response.body?.cancel();
      }
    } catch {
      delivered = false;
    } finally {
      midTurnInFlight.delete(activeSessionId);
    }

    if (delivered) {
      if (!held) getChatStore(activeSessionId).getState().addMessage(note);
      // Say where the message went: it is folded into the turn that is
      // already running, not a turn of its own. Without this, the silence
      // after sending read as a lost message.
      toastQueuedIntoRunningTurn();
    } else if (stale) {
      if (held) getChatStore(activeSessionId).getState().dropMidTurnNote(note);
      useUIStore.getState().addToast({ type: 'error', message: stale.error ?? 'Not delivered.', duration: 5000 });
      reloadIfStale(activeSessionId, stale);
    } else {
      if (held) getChatStore(activeSessionId).getState().dropMidTurnNote(note);
      useUIStore.getState().addToast({
        type: 'error',
        message:
          'Not delivered: the server no longer counts this turn as running, so nothing was sent. Send it again as a new message, or press Stop first if the assistant still looks busy.',
        duration: 5000,
      });
    }
    return delivered;
  }, [sessionId]);

  // Stop button: other sessions keep streaming.
  const abort = useCallback(() => {
    killSessionStream(sessionId === undefined ? useSessionStore.getState().currentSessionId : sessionId);
  }, [sessionId]);

  return { send, sendMidTurn, abort };
}
