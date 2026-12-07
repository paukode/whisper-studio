/**
 * The `history` rows every /api/chat request ships, shared by the fresh-turn
 * path and the approval-resume path.
 *
 * A leaf module (not useChatStream) because BOTH request builders need it and
 * sseStream cannot import useChatStream — useChatStream already imports
 * sseStream, so that direction would cycle.
 */
import type { ChatMessage } from '@/types/chat';

/** Backend-owned rows the model must read: agent reports that landed with no
 *  turn running, the wake turn's answer to them, the results of background
 *  commands this chat started, and cross-session messages.
 *  The server relabels each as a user or assistant turn
 *  (visible_chat_history); the one UI-only row (cron_event) stays out of
 *  the prompt. */
const MODEL_ROWS: ReadonlySet<ChatMessage['role']> = new Set([
  'agent_report',
  'agent_answer',
  'session_message',
  'task_report',
  'compact_summary',
]);

/** How many user and assistant rows travel. The backend rows between them
 *  ride along without counting, so a burst of reports never pushes the
 *  conversation out of the window. */
const CONVERSATION_ROWS = 40;

const isConversation = (m: ChatMessage) => m.role === 'user' || m.role === 'assistant';

/** The question cards on an assistant row (one card or a group), as the
 *  history ships them: what was asked and, once answered, the answer. */
function questionsPayload(m: ChatMessage): { userQuestions: Array<Record<string, unknown>> } | undefined {
  if (m.role !== 'assistant') return undefined;
  const questions = m.userQuestions?.length ? m.userQuestions : m.userQuestion ? [m.userQuestion] : [];
  if (questions.length === 0) return undefined;
  return {
    userQuestions: questions.map((q) => ({
      question: q.question,
      options: q.options,
      answered: q.answered === true,
      ...(q.answer !== undefined ? { answer: q.answer } : {}),
    })),
  };
}

/** An assistant row with no text and no question card: a row of tool calls
 *  only. The model gets no message for it (an empty assistant message says
 *  nothing and costs a turn of the history window). */
const isEmptyReply = (m: ChatMessage) =>
  m.role === 'assistant' && !m.content.trim() && !questionsPayload(m);

/** History rows shipped to /api/chat (the last 40 user and assistant rows
 *  that say something, plus the backend rows among them). Per-message attachment ids ride along
 *  so the backend can re-inject each file's content at its original position
 *  (attachments are session state, not turn state). Names only feed the "no
 *  longer available" marker for unresolvable ids.
 *
 *  `isContinuation` keeps the LAST message too: a fresh turn has just appended
 *  the user's new question (which travels as `question`, not history), while a
 *  continuation appended nothing.
 *
 *  A /compact summary row stands in for every row above it, so the payload
 *  starts there, and the summary always travels even when the window cap
 *  falls below it. So does each row the summary names as `unread` (a message
 *  or a report the summarized turn did not read): the summary does not hold
 *  it, so the cap must not drop it. A row below the summary that it names as
 *  `held` (a row the summarized turn read, after an unread one) does not
 *  travel: the summary holds it. `uncapped` sends every row (the /compact
 *  request itself).
 *
 *  Each row travels with its id. The server records the ids as the rows
 *  this turn read (server/chat/turn_end_compaction.py), so the summary of
 *  the turn knows which stored rows the model did not get. */
export function buildHistoryPayload(
  allMessages: ChatMessage[],
  isContinuation: boolean,
  uncapped = false,
): Array<Record<string, unknown>> {
  let rows = allMessages
    .slice(0, isContinuation ? allMessages.length : -1)
    .filter(m => (isConversation(m) || MODEL_ROWS.has(m.role)) && !isEmptyReply(m));
  const lastSummary = rows.map((m) => m.role).lastIndexOf('compact_summary');
  if (lastSummary > 0) rows = rows.slice(lastSummary);
  const summary = lastSummary >= 0 ? rows[0] : undefined;
  const held = new Set(summary?.compactSummary?.held ?? []);
  if (held.size) rows = rows.filter((m) => m.id === undefined || !held.has(m.id));
  let start = 0;
  let counted = 0;
  for (let i = rows.length - 1; i >= 0 && !uncapped; i--) {
    if (isConversation(rows[i]) && ++counted === CONVERSATION_ROWS) {
      start = i;
      break;
    }
  }
  const unread = new Set(summary?.compactSummary?.unread ?? []);
  const below = rows
    .slice(0, start)
    .filter((m) => m === summary || (m.id !== undefined && unread.has(m.id)));
  const kept = [...below, ...rows.slice(start)];
  return kept.map(m => ({
    ...(m.id ? { id: m.id } : {}),
    role: m.role,
    content: m.content,
    ...(m.attachmentIds?.length ? { attachmentIds: m.attachmentIds } : {}),
    ...(m.attachmentNames?.length ? { attachmentNames: m.attachmentNames } : {}),
    ...(m.agentReport ? { agentReport: m.agentReport } : {}),
    ...(m.agentAnswer ? { agentAnswer: m.agentAnswer } : {}),
    ...(m.sessionMessage ? { sessionMessage: m.sessionMessage } : {}),
    ...(m.taskReport ? { taskReport: m.taskReport } : {}),
    // Question cards with their answers: the server writes them into the
    // row's text (sessions.py _question_cards_prompt_view), so the model
    // knows what it asked and what the user said.
    ...(questionsPayload(m) ?? {}),
  }));
}
