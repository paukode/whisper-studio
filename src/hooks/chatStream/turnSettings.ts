/**
 * The per-turn model settings every /api/chat body carries, shared by the
 * fresh-turn path and the approval-resume path.
 *
 * The model, the effort level and the Ultracode switch live in the settings
 * store only (the backend persists none of them per turn), so each request
 * has to send them. A request that omits them falls back to the CONFIG
 * defaults, which for an approval continuation means the second half of one
 * turn silently ran on different settings than the first: a Max turn finished
 * at normal effort, a turn that started with the Workflow tools resumed
 * without them, and a paused local turn resumed on the default cloud model.
 */
import { activeEffortLevel, activeUltracode, useSettingsStore } from '@/stores/settingsStore';
import type { ChatMessage, TurnModelSettings } from '@/types/chat';
import { questionsOf } from '@/utils/questionsOf';

export function turnModelSettings(): TurnModelSettings {
  const s = useSettingsStore.getState();
  return {
    model: s.selectedModel,
    // An on-device model thinks at its own level (none … max), kept apart from
    // the cloud effort level.
    effort_level: activeEffortLevel(s),
    // The switch AND a model that can orchestrate: always a boolean, so an
    // explicit false reaches the server and never falls through to its config.
    ultracode: activeUltracode(s),
  };
}

/** The settings a question or folder-prompt answer resumes its turn on: those
 *  recorded on the message whose card is being answered (readSSEStream stamps
 *  them there when the turn pauses). Null when none of `toolUseIds` belongs
 *  to such a message, which is only the case for a row saved before turns
 *  recorded their settings; the picker is then the only record there is. */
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
