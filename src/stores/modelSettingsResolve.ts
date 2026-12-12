/**
 * Per-session model settings: the pure part (no store imports), shared by the
 * session store and stores/sessionModelSettings.
 *
 * A session owns its model, cloud effort level, on-device thinking level and
 * Ultracode switch (Session.modelSettings). The settings store keeps the
 * LATEST PICK: the last choice the user made in any session, which seeds a new
 * session and stands in for a key a session has not stored yet. What a session
 * runs on is resolved at READ time from both (resolveModelSettings), so a
 * model-list load never rewrites a session's stored choice.
 */
import type { ModelSettings } from '@/types/session';
import type { ModelEntry } from '@/types/settings';
import { clampEffort, EFFORT_ORDER } from '@/utils/effort';

/** The on-device thinking levels (Off to Max). */
export const LOCAL_THINKING_LEVELS = ['none', 'low', 'medium', 'high', 'max'];

/** The model settings a surface reads: the shape of the settings store's
 *  latest pick, so the selectors that read it (activeEffortLevel,
 *  activeUltracode, chatModelBlockReason) read a session the same way. */
export interface ModelPick {
  models: ModelEntry[];
  needsLocalModel: boolean;
  /** The effective model key ('' when nothing is selectable). */
  selectedModel: string;
  effortLevel: string;
  localThinkingLevel: string;
  /** The stored switch; activeUltracode gates it on the model. */
  ultracode: boolean;
}

/** The level a model choice reconciles: the local thinking level for an
 *  on-device model, the cloud effort level for the rest. Models with no
 *  levels leave both untouched so they restore when switching back. */
export function reconcileLevels(
  model: ModelEntry | undefined,
  effortLevel: string,
  localThinkingLevel: string,
): { effortLevel?: string; localThinkingLevel?: string } {
  const allowed = model?.effort_levels ?? [];
  if (allowed.length === 0) return {};
  if (model?.is_local) return { localThinkingLevel: clampEffort(localThinkingLevel, allowed) };
  return { effortLevel: clampEffort(effortLevel, allowed) };
}

/** The well-formed keys of a stored `modelSettings` value, or undefined when
 *  the value is no object. A key with a bad value is dropped (unset). */
export function cleanModelSettings(raw: unknown): ModelSettings | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const r = raw as Record<string, unknown>;
  const out: ModelSettings = {};
  if (typeof r.model === 'string' && r.model) out.model = r.model;
  if (typeof r.effortLevel === 'string' && (EFFORT_ORDER as readonly string[]).includes(r.effortLevel)) {
    out.effortLevel = r.effortLevel;
  }
  if (typeof r.localThinkingLevel === 'string' && LOCAL_THINKING_LEVELS.includes(r.localThinkingLevel)) {
    out.localThinkingLevel = r.localThinkingLevel;
  }
  if (typeof r.ultracode === 'boolean') out.ultracode = r.ultracode;
  return out;
}

/**
 * What a session runs on: each stored key, else the latest pick's. A stored
 * model the loaded list no longer offers falls back to the latest pick (an
 * empty list is not loaded yet, so the stored model stands). The level of the
 * effective model is clamped to what it offers. Nothing is written back.
 */
export function resolveModelSettings(latest: ModelPick, stored?: ModelSettings): ModelPick {
  const { models } = latest;
  const offered = (key: string) => models.length === 0 || models.some((m) => m.key === key);
  const selectedModel = stored?.model && offered(stored.model) ? stored.model : latest.selectedModel;
  const levels = {
    effortLevel: stored?.effortLevel ?? latest.effortLevel,
    localThinkingLevel: stored?.localThinkingLevel ?? latest.localThinkingLevel,
  };
  return {
    models,
    needsLocalModel: latest.needsLocalModel,
    selectedModel,
    ...levels,
    ...reconcileLevels(models.find((m) => m.key === selectedModel), levels.effortLevel, levels.localThinkingLevel),
    ultracode: stored?.ultracode ?? latest.ultracode,
  };
}

/** The full record of a resolved pick, as a session stores it. */
export function modelSettingsRecord(view: ModelPick): ModelSettings {
  return {
    ...(view.selectedModel ? { model: view.selectedModel } : {}),
    effortLevel: view.effortLevel,
    localThinkingLevel: view.localThinkingLevel,
    ultracode: view.ultracode,
  };
}

/** The keys of `record` that `stored` lacks; empty when it has them all. */
export function missingModelSettings(stored: ModelSettings | undefined, record: ModelSettings): ModelSettings {
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(record)) {
    if (value !== undefined && stored?.[key as keyof ModelSettings] === undefined) out[key] = value;
  }
  return out as ModelSettings;
}

/** The latest pick as a full record, for a new session to start on. The
 *  settings store is not imported here or by the session store (its module
 *  load starts work of its own), so stores/sessionModelSettings registers the
 *  source when it loads. */
let latestPick: () => ModelSettings | undefined = () => undefined;

export function setLatestPickSource(source: () => ModelSettings | undefined): void {
  latestPick = source;
}

export function latestPickRecord(): ModelSettings | undefined {
  return latestPick();
}

/** Picker changes made in a session whose metadata is still loading: the
 *  load merges them over what it read, so the change is not lost. */
const pendingChanges = new Map<string, ModelSettings>();

export function notePendingModelSettings(id: string, change: ModelSettings): void {
  pendingChanges.set(id, { ...pendingChanges.get(id), ...change });
}

export function peekPendingModelSettings(id: string): ModelSettings | undefined {
  return pendingChanges.get(id);
}

/** The stored settings with the changes made while the session loaded, which
 *  are then spent. */
export function takePendingModelSettings(id: string, stored: ModelSettings | undefined): ModelSettings | undefined {
  const pending = pendingChanges.get(id);
  if (!pending) return stored;
  pendingChanges.delete(id);
  return { ...stored, ...pending };
}

export function dropPendingModelSettings(id: string): void {
  pendingChanges.delete(id);
}

/** Model changes asked on the welcome composer that have not committed yet
 *  (an on-device load, a consent screen), each with the session the welcome
 *  composer became meanwhile (createSession adopts its draft). */
const welcomeChanges = new Set<{ sessionId: string | null }>();

/** The welcome composer became session `id`: a change it asked that is still
 *  pending belongs to that session now. */
export function noteWelcomeBecame(id: string): void {
  for (const change of welcomeChanges) change.sessionId ??= id;
}

/** Bind a model change to the composer that asked it. `target` is the
 *  session to change when the change commits: `sessionId`, or for the
 *  welcome composer (null) the first session it became meanwhile, else null
 *  (the latest pick only). `release` ends the binding. */
export function bindModelChange(sessionId: string | null): { target: () => string | null; release: () => void } {
  if (sessionId) return { target: () => sessionId, release: () => undefined };
  const change = { sessionId: null as string | null };
  welcomeChanges.add(change);
  return { target: () => change.sessionId, release: () => welcomeChanges.delete(change) };
}
