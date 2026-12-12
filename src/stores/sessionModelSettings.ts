/**
 * Each chat session owns its model, cloud effort level, on-device thinking
 * level and Ultracode switch (Session.modelSettings, the meta key
 * `modelSettings`). Switching sessions never changes another session's
 * settings, also not one with a turn running, paused or woken in the
 * background.
 *
 * The settings store keeps the LATEST PICK (selectedModel, effortLevel,
 * localThinkingLevel, ultracode, with their own persistence): the last choice
 * the user made in any session. It seeds a new session and stands in for a key
 * a session has not stored yet (a session saved before sessions owned their
 * settings stores the full record at its next turn or picker change).
 *
 * Every surface reads a session through sessionModelView / the
 * useSessionModelSettings hook, and changes it through the setters here, which
 * take the session id (null: the welcome composer, which has no session and
 * changes the latest pick only). Every change in a session also updates the
 * latest pick, so the next new session starts on it.
 */
import { useMemo } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { patchSessionSettings } from '@/api/sessions';
import { ApiError } from '@/types/api';
import type { ModelSettings } from '@/types/session';
import { toError } from '@/utils/toError';
import { changeModelSettings, sessionCreating, useSessionStore } from './sessionStore';
import { useSettingsStore } from './settingsStore';
import { useUIStore } from './uiStore';
import {
  missingModelSettings,
  modelSettingsRecord,
  peekPendingModelSettings,
  reconcileLevels,
  resolveModelSettings,
  setLatestPickSource,
  type ModelPick,
} from './modelSettingsResolve';

export type { ModelPick } from './modelSettingsResolve';

// A new session (sessionStore.createSession) starts on the latest pick.
setLatestPickSource(() => modelSettingsRecord(resolveModelSettings(useSettingsStore.getState())));

/** What the session stored, with any change made while it loads; undefined
 *  for no session (the welcome composer) or a session that stored nothing. */
export function storedModelSettings(sessionId: string | null): ModelSettings | undefined {
  if (!sessionId) return undefined;
  const live = useSessionStore.getState().liveSessions[sessionId]?.modelSettings;
  const pending = peekPendingModelSettings(sessionId);
  return pending ? { ...live, ...pending } : live;
}

/** The settings a session runs on now (null: the latest pick). */
export function sessionModelView(sessionId: string | null): ModelPick {
  return resolveModelSettings(useSettingsStore.getState(), storedModelSettings(sessionId));
}

/** The same, reactive: re-renders when the session's stored settings, the
 *  latest pick or the model list change. */
export function useSessionModelSettings(sessionId: string | null): ModelPick {
  const stored = useSessionStore((s) => (sessionId ? s.liveSessions[sessionId]?.modelSettings : undefined));
  const latest = useSettingsStore(useShallow((s) => ({
    models: s.models,
    needsLocalModel: s.needsLocalModel,
    selectedModel: s.selectedModel,
    effortLevel: s.effortLevel,
    localThinkingLevel: s.localThinkingLevel,
    ultracode: s.ultracode,
  })));
  return useMemo(() => resolveModelSettings(latest, stored), [latest, stored]);
}

/** Store the full resolved record into a session that lacks keys of it
 *  ("saved at next use"). Fill only: a stored key is never overwritten, and
 *  the session's next save carries the keys. */
export function fillModelSettings(sessionId: string, record: ModelSettings): void {
  const live = useSessionStore.getState().liveSessions[sessionId];
  if (!live) return;
  const missing = missingModelSettings(live.modelSettings, record);
  if (Object.keys(missing).length === 0) return;
  useSessionStore.setState((state) => ({
    liveSessions: { ...state.liveSessions, [sessionId]: { ...live, modelSettings: { ...live.modelSettings, ...missing } } },
  }));
}

/** Send a change to the server. A session file that does not exist yet (its
 *  create request still in flight) gets one more try once it exists; with no
 *  file at all, the session's next save carries the change. */
async function sendChange(sessionId: string, change: ModelSettings, held: () => void): Promise<void> {
  try {
    await patchSessionSettings(sessionId, change);
    held();
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      const created = sessionCreating(sessionId);
      if (!created) return;
      await created;
      await patchSessionSettings(sessionId, change).then(held, () => undefined);
      return;
    }
    console.warn('Could not save the session settings:', err);
    useUIStore.getState().addToast({
      type: 'error',
      key: `session-settings-${sessionId}`,
      message: `Could not save this chat's model settings: ${toError(err).message}`,
      duration: 5000,
    });
  }
}

/** Apply a picker change to a session. With its metadata loaded, the keys it
 *  has not stored yet come from what it showed before (so an old session
 *  stores the full record), then the levels the change reconciles, then the
 *  change. A session still loading gets the change alone: what it showed
 *  meanwhile was the latest pick, not its own settings. */
function changeSession(sessionId: string, before: ModelPick, change: ModelSettings, reconciled: ModelSettings = {}): void {
  const live = useSessionStore.getState().liveSessions[sessionId];
  const full = live
    ? { ...missingModelSettings(storedModelSettings(sessionId), modelSettingsRecord(before)), ...reconciled, ...change }
    : change;
  const held = changeModelSettings(sessionId, full);
  void sendChange(sessionId, full, held ?? (() => undefined));
}

/** Choose a session's model. Its level is reconciled to what the model
 *  offers, the way the latest pick's is. */
export function setSessionModel(sessionId: string | null, model: string): void {
  const before = sessionModelView(sessionId);
  useSettingsStore.getState().setSelectedModel(model);
  if (!sessionId) return;
  const entry = before.models.find((m) => m.key === model);
  changeSession(sessionId, before, { model }, reconcileLevels(entry, before.effortLevel, before.localThinkingLevel));
}

export function setSessionEffortLevel(sessionId: string | null, level: string): void {
  const before = sessionModelView(sessionId);
  useSettingsStore.getState().setEffortLevel(level);
  if (sessionId) changeSession(sessionId, before, { effortLevel: level });
}

export function setSessionLocalThinkingLevel(sessionId: string | null, level: string): void {
  const before = sessionModelView(sessionId);
  useSettingsStore.getState().setLocalThinkingLevel(level);
  if (sessionId) changeSession(sessionId, before, { localThinkingLevel: level });
}

/** The level of the session's model: its thinking level on an on-device
 *  model, the cloud effort level otherwise. */
export function setSessionLevel(sessionId: string | null, level: string): void {
  const view = sessionModelView(sessionId);
  const local = !!view.models.find((m) => m.key === view.selectedModel)?.is_local;
  if (local) setSessionLocalThinkingLevel(sessionId, level);
  else setSessionEffortLevel(sessionId, level);
}

export function setSessionUltracode(sessionId: string | null, on: boolean): void {
  const before = sessionModelView(sessionId);
  useSettingsStore.getState().setUltracode(on);
  if (sessionId) changeSession(sessionId, before, { ultracode: on });
}
