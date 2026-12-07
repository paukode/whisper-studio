import type { ChatMessage } from '@/types/chat';
import { questionsOf } from '@/utils/questionsOf';

/** What a closed approval or folder call's row says. */
export const SKIPPED_CARD_RESULT = 'Not run: you sent a new message instead.';

/** A history load can replace the pause without changing historyRev. Carry a
 *  pending skip across it only if the same card still belongs to this turn.
 *  Include cards closed by an unaccepted send, but not explicit answers. */
export function retainedSkipIds(pending: string[], messages: ChatMessage[]): string[] {
  if (!pending.length) return pending;
  const current = new Set<string>();
  // A file send adds its user row before uploading. If it never reached
  // /api/chat, the last assistant turn still owns the pending cards.
  let sawAssistant = false;
  for (let i = messages.length - 1; i >= 0; i--) {
    const row = messages[i];
    if (row.role === 'user' && sawAssistant) break;
    if (row.role !== 'assistant') continue;
    sawAssistant = true;
    for (const q of questionsOf(row)) if (!q.answered) current.add(q.toolUseId);
    for (const t of row.toolUse ?? []) {
      const skipped = t.status === 'stopped' && t.result === SKIPPED_CARD_RESULT;
      if (t.toolName === 'ws_workspace_prompt' && (t.status === 'pending' || skipped)) current.add(t.toolId);
      // An approval is shown as complete while it waits, but its verdict
      // (isError) is only set when the call is resolved (committedToolUse).
      if (t.approvalCardId && ((t.status === 'complete' && t.isError === undefined) || skipped)) {
        current.add(t.approvalCardId);
      }
    }
  }
  return pending.filter((id) => current.has(id));
}
