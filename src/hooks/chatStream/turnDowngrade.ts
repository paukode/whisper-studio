/**
 * The text of the "This turn was downgraded" toast, from the turn_downgrade
 * SSE frame (server/chat/routes.py). The frame names every way the turn
 * differs from what the composer shows: another model (budget fallback), a
 * lower effort, and Ultracode dropped because the model the turn runs on
 * cannot orchestrate. Any one of them can be the only change.
 */
import type { SSEEventData } from '@/types/chat';

export function turnDowngradeMessage(d: NonNullable<SSEEventData['turn_downgrade']>): string {
  const parts: string[] = [];
  if (d.model_changed) parts.push(`model ${d.requested_model} → ${d.effective_model}`);
  if (d.effort_changed) parts.push(`effort ${d.requested_effort} → ${d.effective_effort}`);
  if (d.ultracode_dropped) parts.push('Ultracode off');
  const what = parts.join(', ');
  const why = d.reason ? `(${d.reason})` : '';
  return `${[what, why].filter(Boolean).join(' ')}.`;
}
