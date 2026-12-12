/**
 * The per-turn model settings every /api/chat body carries, shared by the
 * fresh-turn path and the approval-resume path.
 *
 * Each session owns its model, effort level and Ultracode switch
 * (stores/sessionModelSettings), and each request sends the values of the
 * session it runs in, never of the session in view. A request that omits
 * them falls back on the server, which for an approval continuation meant the
 * second half of one turn ran on different settings than the first: a Max
 * turn finished at normal effort, a turn that started with the Workflow tools
 * resumed without them, and a paused local turn resumed on the default cloud
 * model.
 */
import { activeEffortLevel, activeUltracode } from '@/stores/settingsStore';
import { sessionModelView, type ModelPick } from '@/stores/sessionModelSettings';
import type { ChatMessage, TurnModelSettings } from '@/types/chat';
import { questionsOf } from '@/utils/questionsOf';

/** What a turn on these resolved settings sends. */
function turnSettingsOf(view: ModelPick): TurnModelSettings {
  return {
    model: view.selectedModel,
    // An on-device model thinks at its own level (none … max), kept apart from
    // the cloud effort level.
    effort_level: activeEffortLevel(view),
    // The switch AND a model that can orchestrate: always a boolean, so an
    // explicit false reaches the server and never falls through to its config.
    ultracode: activeUltracode(view),
  };
}

/** The settings a turn in `sessionId` runs on (null: the welcome composer,
 *  which runs on the latest pick). sendChatTurn sends these, unless the turn
 *  resumes a paused one (pausedTurnSettings). */
export function turnModelSettings(sessionId: string | null): TurnModelSettings {
  return turnSettingsOf(sessionModelView(sessionId));
}

/** The settings a question or folder-prompt answer resumes its turn on: those
 *  recorded on the message whose card is being answered (readSSEStream stamps
 *  them there when the turn pauses). Null when none of `toolUseIds` belongs
 *  to such a message, which is only the case for a row saved before turns
 *  recorded their settings; the session's own settings are then the only
 *  record there is. */
export function pausedTurnSettings(
  messages: ChatMessage[],
  toolUseIds: string[],
): TurnModelSettings | null {
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i];
    if (!m.turnSettings) continue;
    const cardIds = [
      ...questionsOf(m).map((q) => q.toolUseId),
      ...(m.toolUse ?? []).filter((t) => t.toolName === 'ws_workspace_prompt').map((t) => t.toolId),
    ];
    if (cardIds.some((id) => toolUseIds.includes(id))) return m.turnSettings;
  }
  return null;
}
