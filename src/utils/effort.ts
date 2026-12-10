/* Per-model effort levels — friendly labels, ordering, and clamping.
 *
 * Mirrors server/infrastructure/effort.py. The backend is the source of
 * truth for which levels each model exposes (sent on /api/models as
 * `effort_levels`); this module only owns the display labels and the
 * client-side clamp used when switching models.
 *
 * The ladder holds thinking levels only. Workflow orchestration (Ultracode)
 * is a separate on/off switch, not a level (settingsStore.activeUltracode). */

export const EFFORT_ORDER = ['none', 'low', 'medium', 'high', 'extra', 'max'] as const;
export type EffortLevel = (typeof EFFORT_ORDER)[number];

const EFFORT_LABELS: Record<string, string> = {
  none: 'None',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  extra: 'Extra',
  max: 'Max',
};

/** What a fresh install starts at; the composer saves the user's pick after that. */
export const DEFAULT_EFFORT = 'medium';

/** Friendly display name for a level key (falls back to the raw value). */
export function effortLabel(level: string): string {
  return EFFORT_LABELS[level] ?? level;
}

/** Display name of an on-device model's thinking level: Off instead of None. */
export function thinkingLabel(level: string): string {
  return level === 'none' ? 'Off' : effortLabel(level);
}

/** Clamp `level` to the nearest allowed level at or below it — matches the
 *  backend and Claude Code's own fallback rule. Returns `level` unchanged
 *  when the model has no effort support (empty `allowed`). A level that
 *  thinks never clamps to 'none': on a None/Max ladder, High stays on at Max. */
export function clampEffort(level: string, allowed: string[]): string {
  if (allowed.length === 0) return level;
  if (allowed.includes(level)) return level;
  let ci = EFFORT_ORDER.indexOf(level as EffortLevel);
  if (ci < 0) ci = EFFORT_ORDER.indexOf(DEFAULT_EFFORT as EffortLevel);
  let best: string | null = null;
  for (const lv of allowed) {
    if (lv === 'none') continue;
    const i = EFFORT_ORDER.indexOf(lv as EffortLevel);
    if (i <= ci && (best === null || i > EFFORT_ORDER.indexOf(best as EffortLevel))) best = lv;
  }
  if (best) return best;
  return allowed.find((lv) => lv !== 'none') ?? allowed[0];
}

/** Map an unknown value onto the default level. */
export function normalizeEffort(level: string | undefined | null): string {
  return level && (EFFORT_ORDER as readonly string[]).includes(level) ? level : DEFAULT_EFFORT;
}
