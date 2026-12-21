import { create } from 'zustand';
import type { AppConfig, BackendCapability, ModelEntry, ModelsResponse } from '@/types/settings';
import { get, put } from '@/api/client';
import { putPermissionMode } from '@/api/settings';
import {
  AppConfigResponseSchema,
  ModelsResponseSchema,
  DataRetentionResponseSchema,
  PermissionsResponseSchema,
  SkillsResponseSchema,
} from '@/types/schemas';
import { useUIStore } from './uiStore';
import { normalizeEffort, DEFAULT_EFFORT } from '@/utils/effort';
import { toError } from '@/utils/toError';
import { LOCAL_THINKING_LEVELS, reconcileLevels } from './modelSettingsResolve';

/** Local-model context-window bounds (tokens). 32K is the floor AND the default:
 *  the full tool pool is always advertised and its prompt alone is ~12K tokens,
 *  so anything smaller leaves no room for transcript + conversation. The
 *  chat-input slider raises it incrementally up to Gemma's 256K maximum (which
 *  reloads the model); going above 32K prompts a memory confirmation.
 *  MIN === DEFAULT also means any stale sub-32K value in localStorage is
 *  coerced back up to 32K on read. Persisted to localStorage since the
 *  settings store has no persist middleware. */
const LOCAL_CTX_KEY = 'whisper.localContextWindow';
const LOCAL_CTX_MIN = 32768;
const LOCAL_CTX_MAX = 262144;
const LOCAL_CTX_DEFAULT = 32768;

function readLocalContextWindow(): number {
  try {
    const v = Number(localStorage.getItem(LOCAL_CTX_KEY));
    return Number.isFinite(v) && v >= LOCAL_CTX_MIN && v <= LOCAL_CTX_MAX ? v : LOCAL_CTX_DEFAULT;
  } catch {
    return LOCAL_CTX_DEFAULT;
  }
}

/** Selected chat model is persisted to localStorage so a page refresh keeps the
 *  user's choice instead of snapping back to the backend default. (Same manual
 *  approach as the context window — the settings store has no persist
 *  middleware, and wrapping the whole store would be riskier.) */
const SELECTED_MODEL_KEY = 'whisper.selectedModel';

function readSelectedModel(): string | null {
  try {
    return localStorage.getItem(SELECTED_MODEL_KEY) || null;
  } catch {
    return null;
  }
}

function persistSelectedModel(model: string): void {
  try {
    localStorage.setItem(SELECTED_MODEL_KEY, model);
  } catch {
    /* private mode / quota — selection just won't persist this session */
  }
}

/** The thinking level for on-device models, kept apart from the cloud effort
 *  level so switching between a cloud and a local model changes neither.
 *  Medium is the default on a fresh install; persisted like the context window. */
const LOCAL_THINKING_KEY = 'whisper.localThinkingLevel';
const LOCAL_THINKING_DEFAULT = 'medium';

function readLocalThinkingLevel(): string {
  try {
    const v = localStorage.getItem(LOCAL_THINKING_KEY);
    return v && LOCAL_THINKING_LEVELS.includes(v) ? v : LOCAL_THINKING_DEFAULT;
  } catch {
    return LOCAL_THINKING_DEFAULT;
  }
}

function persistLocalThinkingLevel(v: string): void {
  try {
    localStorage.setItem(LOCAL_THINKING_KEY, v);
  } catch {
    /* private mode / quota — keep the in-memory value anyway */
  }
}

/** The level a run on the selected model uses: the local thinking level for
 *  an on-device model, the cloud effort level otherwise. Every surface that
 *  sends a level (a turn, a workflow launch) reads it here, on a session's
 *  resolved settings (stores/sessionModelSettings). */
export function activeEffortLevel(s: {
  models: ModelEntry[];
  selectedModel: string;
  effortLevel: string;
  localThinkingLevel: string;
}): string {
  const model = s.models.find((m) => m.key === s.selectedModel);
  return model?.is_local ? s.localThinkingLevel : s.effortLevel;
}

/** Whether a model can run workflow orchestration: the server says so on its
 *  row (supports_ultracode), and an on-device model never can. */
export function modelCanOrchestrate(model: ModelEntry | undefined): boolean {
  return !!model && !model.is_local && model.supports_ultracode === true;
}

/** Whether Ultracode is on for a run on the selected model (of a session's
 *  resolved settings, see stores/sessionModelSettings): the stored switch
 *  AND a model that can orchestrate. The stored switch is never changed by a
 *  model choice, so it comes back on a capable model. The gate is here, at
 *  read time, because loadConfig and loadModels race at startup: a value
 *  clamped in the store could be written over by the later load. Every
 *  surface that sends or shows the switch (a turn, the composer, the status
 *  strip) reads it here. */
export function activeUltracode(s: {
  models: ModelEntry[];
  selectedModel: string;
  ultracode: boolean;
}): boolean {
  if (!s.ultracode) return false;
  return modelCanOrchestrate(s.models.find((m) => m.key === s.selectedModel));
}

export type { ModelEntry } from '@/types/settings';

/** Shape returned by GET /api/skills */
interface SkillEntry {
  name: string;
  description?: string;
  enabled: boolean;
  isFolder?: boolean;
  hasScripts?: boolean;
  trusted?: boolean;
  /** False: the skill's file sets `user-invocable: false` (no `/name`). */
  userInvocable?: boolean;
  /** False: the skill's file sets `disable-model-invocation: true`. */
  modelInvocable?: boolean;
}

export interface SettingsState {
  config: AppConfig;

  /* Models */
  models: ModelEntry[];
  /** The LATEST PICK of the model: the last one the user chose in any
   *  session. It seeds a new session and stands in for a session that has not
   *  stored a model yet; a session's own choice is Session.modelSettings, read
   *  through stores/sessionModelSettings. '' when nothing is selectable
   *  (Local mode with no on-device model). */
  selectedModel: string;
  /** Local mode with no on-device chat model installed (GET /api/models): the
   *  picker shows the install hint and the composer refuses to send. */
  needsLocalModel: boolean;
  /** Which on-device model is actually RESIDENT in server memory right now, or
   *  null if none. Distinct from selectedModel: in local/hybrid mode a local
   *  model can be the selection without being loaded (we no longer eager-load at
   *  startup — the user loads one when they start a session). Drives the
   *  "select a model to start" cue and lets re-selecting an unloaded model still
   *  trigger the load. In-memory only (reset on reload); the backend's
   *  load_sync is idempotent so a redundant load after reload is a cheap no-op. */
  loadedLocalModel: string | null;

  /** Whether the AWS account's Bedrock data-retention mode is currently
   *  provider_data_share. Models flagged requires_data_retention (Fable 5.2, Opus 5.6)
   *  only work when this is on; the picker gates selection behind a consent
   *  screen that flips it via PUT /api/data-retention. */
  dataRetentionEnabled: boolean;

  /* Skills */
  skills: SkillEntry[];

  /* Effort & brief: the latest picks, like selectedModel. */
  /** The latest cloud effort level (the config key `effort_level`). */
  effortLevel: string;
  /** The latest Ultracode switch (the config key `ultracode`): workflow
   *  orchestration at whatever thinking level is selected. This is the
   *  stored choice; read activeUltracode for what a run uses. */
  ultracode: boolean;
  /** The latest thinking level for on-device models (none | low | medium |
   *  high | max). */
  localThinkingLevel: string;
  /** The memory switch of the composer (the config key `memory`): on puts
   *  the memory instructions and the memory indexes in the prompt. */
  memoryOn: boolean;
  /** Local-model context window (tokens). Drives the chat-input slider; changing
   *  it reloads the on-device model at the new size. Persisted to localStorage. */
  localContextWindow: number;

  /* Actions */
  loadConfig: () => Promise<void>;
  loadModels: () => Promise<void>;
  loadDataRetention: () => Promise<void>;
  setDataRetentionEnabled: (on: boolean) => void;
  loadSkills: () => Promise<void>;
  updateConfig: (partial: Partial<AppConfig>) => void;
  /** These four set the LATEST PICK only. UI code changes a session's
   *  settings through stores/sessionModelSettings, which also calls them. */
  setSelectedModel: (model: string) => void;
  setLoadedLocalModel: (model: string | null) => void;
  setEffortLevel: (level: string) => void;
  setUltracode: (on: boolean) => void;
  setLocalThinkingLevel: (level: string) => void;
  /** Switch the permission mode: the server write first, then the store, so
   *  the UI never shows a mode the server does not enforce. Rejects on
   *  failure with the store unchanged. */
  setPermissionMode: (mode: string) => Promise<void>;
  setMemoryOn: (on: boolean) => void;
  /** Set the model mode (cloud | hybrid | local), persisting to config. */
  setModelMode: (mode: AppConfig['modelMode']) => void;
  /** Set a hybrid-mode per-capability backend override, persisting to config. */
  setBackend: (capability: BackendCapability, backend: string) => void;
  setLocalContextWindow: (size: number) => void;
  /** Dismiss the first-run model-mode notice, persisting to config so it
   *  never re-shows on later launches (any install, any origin). */
  markModeNoticeSeen: () => void;
}

const defaultConfig: AppConfig = {
  chatModels: {},
  effortLevel: DEFAULT_EFFORT,
  permissionMode: 'default',
  transcriptionBackend: 'streaming',
  speakerEmbedder: 'redimnet',
  translateMode: 'off',
  translateTarget: 'en',
  modelMode: 'cloud',
  backends: {},
  // Default TRUE pre-load: the first-run notice may only appear after the
  // server config explicitly reports it unseen, never as a pre-fetch flash.
  modeNoticeSeen: true,
};

/** Decide which chat model is active after loading the model list, in priority
 *  order: (1) the user's persisted choice if it's still a valid model (this is
 *  what survives a hard refresh), (2) an on-device model if one is offered (on
 *  local builds the UI defaults to Gemma, while the configured backend default
 *  stays a cloud model so headless / model-less requests in Cloud or Hybrid mode
 *  never load the local weights), (3) the backend default, which is '' when the
 *  active mode can run nothing. Pure + exported for unit testing. */
export function pickActiveModel(
  models: ModelEntry[],
  backendDefault: string,
  persisted: string | null,
): string {
  if (persisted && models.some((m) => m.key === persisted)) return persisted;
  return models.find((m) => m.is_local)?.key ?? backendDefault;
}

/** Why there is no chat model to use, worded for the picker's empty state and
 *  the send refusal alike. */
export function noChatModelHint(needsLocalModel: boolean): string {
  return needsLocalModel
    ? 'Local mode needs an on-device chat model. Install one from Settings > Models > Discover.'
    : 'No chat model is available. Pick or enable one in Settings > Models.';
}

/** The reason a message cannot be sent with the current selection, or null
 *  when it can. Refused: Local mode with no on-device model, or a selection the
 *  loaded list does not offer. An empty list the server has not explained (not
 *  loaded yet, or the fetch failed) is not refused here: the server decides,
 *  and it refuses a turn with no runnable model with a visible error. Pure +
 *  exported for unit testing. */
export function chatModelBlockReason(
  s: Pick<SettingsState, 'models' | 'selectedModel' | 'needsLocalModel'>,
): string | null {
  if (s.models.some((m) => m.key === s.selectedModel)) return null;
  if (s.needsLocalModel || s.models.length > 0) return noChatModelHint(s.needsLocalModel);
  return null;
}

export const useSettingsStore = create<SettingsState>()((set, _get) => ({
  config: { ...defaultConfig },
  models: [],
  // Hydrate from the persisted choice so there's no flash of the wrong model
  // before loadModels resolves; loadModels then validates it against the list.
  // No hardcoded stand-in: with nothing persisted the selection is empty until
  // the list says what the active mode can run.
  selectedModel: readSelectedModel() ?? '',
  needsLocalModel: false,
  // Nothing is resident until the user loads a model (lazy in local mode).
  loadedLocalModel: null,
  dataRetentionEnabled: false,
  skills: [],
  effortLevel: DEFAULT_EFFORT,
  // Off until the config says on (matches config.example.json `ultracode`).
  ultracode: false,
  localThinkingLevel: readLocalThinkingLevel(),
  // Memory defaults ON (matches config.example.json `memory`).
  memoryOn: true,
  localContextWindow: readLocalContextWindow(),

  loadConfig: async () => {
    try {
      const data = await get<Record<string, unknown>>('/api/config', { schema: AppConfigResponseSchema });
      const parsed = AppConfigResponseSchema.safeParse(data);
      const d = parsed.success ? parsed.data : data as Record<string, unknown>;
      const config: AppConfig = {
        chatModels: (d.chat_models as Record<string, string>) ?? {},
        effortLevel: normalizeEffort(d.effort_level as string | undefined),
        permissionMode: String(d.permission_mode ?? 'default'),
        transcriptionBackend: String(d.transcription_backend ?? 'streaming'),
        speakerEmbedder: String(d.speaker_embedder ?? 'redimnet'),
        // The dropdown's translators. Any other stored value runs none (the
        // server's resolve_translator returns None for it), so it reads as off.
        translateMode: ['off', 'canary', 'apple'].includes(String(d.translate_mode))
          ? String(d.translate_mode)
          : 'off',
        translateTarget: String(d.translate_target ?? 'en'),
        modelMode: ((d.model_mode as AppConfig['modelMode']) ?? 'cloud'),
        backends: ((d.backends as AppConfig['backends']) ?? {}),
        modeNoticeSeen: Boolean(d.mode_notice_seen ?? false),
      };
      set({
        config,
        effortLevel: normalizeEffort(config.effortLevel),
        // Read by name: this function maps keys by hand, so a key that is not
        // read here is off after every launch whatever the config holds.
        ultracode: d.ultracode === true,
        memoryOn: d.memory !== false,
      });

      // The permission mode the server enforces lives in permissions.json.
      const perms = await get<{ mode?: string }>('/api/permissions', { schema: PermissionsResponseSchema });
      set((state) => ({ config: { ...state.config, permissionMode: perms.mode ?? 'default' } }));

    } catch (err) {
      console.warn('Failed to load config:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: `Failed to load config: ${toError(err).message}`,
        duration: 4000,
      });
    }
  },

  loadModels: async () => {
    try {
      const data = await get<ModelsResponse>('/api/models', { schema: ModelsResponseSchema });
      const models = data.models ?? [];
      const def = data.default ?? '';
      const needsLocalModel = !!data.needs_local_model;
      set((state) => {
        // Called again after any catalog change (config-editor save, the
        // Settings visibility toggles) so the composer picker updates live. On
        // such a REFRESH (a list is already loaded) a still-offered selection
        // stays put — even one the user never explicitly picked, which
        // localStorage doesn't know about; only a selection that vanished
        // (removed/disabled/mode-hidden) falls back, exactly like initial
        // selection does. The first load keeps the historical pick order:
        // persisted choice, then an on-device model, then the backend default.
        // Only the latest pick moves here: a session's stored choice is never
        // rewritten, it is resolved against the new list at read time.
        const isRefresh = state.models.length > 0;
        const chosen =
          isRefresh && models.some((m) => m.key === state.selectedModel)
            ? state.selectedModel
            : pickActiveModel(models, def, readSelectedModel());
        return {
          models,
          needsLocalModel,
          selectedModel: chosen,
          // Reconcile the level to whatever the chosen model supports.
          ...reconcileLevels(
            models.find((m) => m.key === chosen),
            state.effortLevel,
            state.localThinkingLevel,
          ),
        };
      });
    } catch (err) {
      console.warn('Failed to load models:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Failed to load model list',
        duration: 4000,
      });
    }
  },

  loadDataRetention: async () => {
    try {
      const data = await get<{ mode: string; enabled: boolean }>(
        '/api/data-retention', { schema: DataRetentionResponseSchema });
      set({ dataRetentionEnabled: !!data.enabled });
    } catch (err) {
      // Read-only probe. If the identity lacks GetAccountDataRetention or the
      // call fails, assume off — the consent flow surfaces a real error on the
      // subsequent enable attempt.
      console.warn('Failed to load data-retention state:', err);
      set({ dataRetentionEnabled: false });
    }
  },

  setDataRetentionEnabled: (on) => {
    set({ dataRetentionEnabled: on });
  },

  loadSkills: async () => {
    try {
      const data = await get<{ skills: SkillEntry[] }>('/api/skills', { schema: SkillsResponseSchema });
      set({ skills: Array.isArray(data.skills) ? data.skills : [] });
    } catch (err) {
      console.warn('Failed to load skills:', err);
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Failed to load skills',
        duration: 4000,
      });
    }
  },

  updateConfig: (partial) => {
    set((state) => ({
      config: { ...state.config, ...partial },
    }));
  },

  setSelectedModel: (model) => {
    // Reconcile the level to what the new model supports: keep it if valid,
    // otherwise clamp to the nearest lower level (Extra → High on a
    // standard-tier model). An on-device model reconciles its own thinking
    // level, never the cloud effort. Effort-less models (Haiku) leave the stored
    // levels untouched so they restore when switching back. The Ultracode
    // switch is not touched here: activeUltracode gates it at read time.
    const { models, effortLevel, localThinkingLevel } = _get();
    persistSelectedModel(model); // survive page refresh / hard refresh
    set({
      selectedModel: model,
      ...reconcileLevels(
        models.find((m) => m.key === model),
        effortLevel,
        localThinkingLevel,
      ),
    });
  },

  setLoadedLocalModel: (model) => {
    set({ loadedLocalModel: model });
  },

  setEffortLevel: (level) => {
    set({ effortLevel: level });
    // Saved as the config's effort_level, which every launch loads (loadConfig),
    // so the pick survives a restart and an update.
    void put('/api/config', { effort_level: level }).catch((err: unknown) => {
      console.warn('Could not save the effort level:', err);
    });
  },

  setUltracode: (on) => {
    // Optimistic like the memory switch: flip at once, save the config key,
    // and roll back if the write fails so the switch never shows a state
    // that the next launch would not load.
    const prev = useSettingsStore.getState().ultracode;
    set({ ultracode: on });
    void put('/api/config', { ultracode: on }).catch(() => {
      set({ ultracode: prev });
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Could not update Ultracode',
        duration: 3000,
      });
    });
  },

  setLocalThinkingLevel: (level) => {
    persistLocalThinkingLevel(level);
    set({ localThinkingLevel: level });
  },


  setPermissionMode: async (mode) => {
    await putPermissionMode(mode);
    set((state) => ({ config: { ...state.config, permissionMode: mode } }));
  },

  setMemoryOn: (on) => {
    // Optimistic: flip the toolbar immediately, then save the setting. Roll
    // back the switch if the write fails so the UI never lies about state.
    const prev = useSettingsStore.getState().memoryOn;
    set({ memoryOn: on });
    void put('/api/config', { memory: on }).catch(() => {
      set({ memoryOn: prev });
      useUIStore.getState().addToast({
        type: 'error',
        message: 'Could not update memory',
        duration: 3000,
      });
    });
  },

  setModelMode: (mode) => {
    // Optimistic: flip the mode immediately, persist via PUT /api/config, roll
    // back + toast on failure so the UI never lies about the active mode.
    // Once the mode is SAVED (the backend filters on the persisted value), the
    // composer picker and the data-retention state follow it live: Local offers
    // only on-device models, and a switch to Cloud or Hybrid re-reads retention
    // (Local mode never probes AWS).
    const prev = useSettingsStore.getState().config.modelMode;
    set((s) => ({ config: { ...s.config, modelMode: mode } }));
    void put('/api/config', { model_mode: mode })
      .then(() => {
        // A mode switch changes what is visible and usable: the chat model
        // list and the data-retention gate.
        const s = useSettingsStore.getState();
        void s.loadModels();
        void s.loadDataRetention();
      })
      .catch(() => {
        set((s) => ({ config: { ...s.config, modelMode: prev } }));
        useUIStore.getState().addToast({ type: 'error', message: 'Could not update model mode', duration: 3000 });
      });
  },

  markModeNoticeSeen: () => {
    set((s) => ({ config: { ...s.config, modeNoticeSeen: true } }));
    // Best effort: on failure the notice shows once more next launch rather
    // than surfacing an error for a purely informational dialog.
    void put('/api/config', { mode_notice_seen: true }).catch(() => {});
  },

  setBackend: (capability, backend) => {
    const prev = useSettingsStore.getState().config.backends;
    const next = { ...prev, [capability]: backend };
    set((s) => ({ config: { ...s.config, backends: next } }));
    void put('/api/config', { backends: next }).catch(() => {
      set((s) => ({ config: { ...s.config, backends: prev } }));
      useUIStore.getState().addToast({ type: 'error', message: 'Could not update backend', duration: 3000 });
    });
  },

  setLocalContextWindow: (size) => {
    const v = Math.max(LOCAL_CTX_MIN, Math.min(Math.round(size), LOCAL_CTX_MAX));
    try {
      localStorage.setItem(LOCAL_CTX_KEY, String(v));
    } catch {
      /* private mode / quota — keep the in-memory value anyway */
    }
    set({ localContextWindow: v });
  },
}));

// The picker follows the connected workspace: /api/models is workspace-aware (a
// project's .whisper/settings.json can define or hide chat models), so connecting
// or disconnecting one re-reads the list. loadModels keeps a still-offered
// selection, so this never moves a valid pick.
useUIStore.subscribe((state, prev) => {
  if (state.wsPath !== prev.wsPath) void useSettingsStore.getState().loadModels();
});
