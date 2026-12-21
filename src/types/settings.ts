
export type ModelMode = 'cloud' | 'hybrid' | 'local';
/** The capabilities a hybrid-mode user picks a backend for: `summary_llm` is
 *  the one-shot writer that condenses a long transcript before a summary
 *  (server/infrastructure/oneshot.py resolve_map_engine). */
export type BackendCapability = 'summary_llm';

export interface AppConfig {
  chatModels: Record<string, string>;
  effortLevel: string;
  permissionMode: string;
  /** Live ASR engine: 'whisper' (utterance) or 'streaming' (Parakeet). */
  transcriptionBackend: string;
  /** Speaker encoder diarization runs on: 'redimnet' (ReDimNet2) or 'ecapa'. */
  speakerEmbedder: string;
  /** Translate dropdown: 'off' | 'canary' | 'apple'. */
  translateMode: string;
  /** Target language for translation lines (ISO 639-1, default 'en'). */
  translateTarget: string;

  /** Where models run: cloud (Bedrock) | hybrid | local (on-device). */
  modelMode: ModelMode;
  /** Per-capability backend overrides, consulted only in hybrid mode. */
  backends: Partial<Record<BackendCapability, string>>;
  /** First-run model-mode notice dismissed. Config-backed (not localStorage)
   *  so it survives the Mac app's per-launch localhost origin changes. */
  modeNoticeSeen: boolean;
}

/** Per-model metadata as returned by GET /api/models. */
export interface ModelEntry {
  key: string;
  name: string;
  requires_data_retention?: boolean;
  /** On-device model: runs via the local runtime, not Bedrock. */
  is_local?: boolean;
  /** Who runs it: Claude on Bedrock, OpenAI on Bedrock, or on this Mac.
   *  Groups the composer's model menu. */
  provider?: 'anthropic' | 'openai' | 'local';
  /** Serving engine for a local model: 'gguf' (llama-server, the context slider
   *  is live via --ctx-size) or 'mlx' (the window is the model's own, so the
   *  slider is cosmetic and shown read-only). Absent for cloud models. */
  engine?: 'gguf' | 'mlx';
  /** The local model's own maximum context window (tokens), read from its
   *  weights: the context slider's ceiling. Absent when not readable (not
   *  downloaded yet) or for cloud models. */
  max_ctx?: number;
  /** Whether this local model has a toggleable thinking/reasoning mode. */
  supports_thinking?: boolean;
  /** Whether this local model can use tools (local agentic loop). */
  supports_tools?: boolean;
  /** Effort levels this model exposes (empty means no effort, e.g. Haiku). */
  effort_levels?: string[];
  default_effort?: string;
  /** The model can run workflow orchestration (the server's can_orchestrate).
   *  Gates the Ultracode switch; never read the stored switch without it
   *  (settingsStore.activeUltracode). */
  supports_ultracode?: boolean;
}

/** Shape returned by GET /api/models. */
export interface ModelsResponse {
  /** Only the models the active mode can run; may be empty. */
  models: ModelEntry[];
  /** The mode's default model, or '' when nothing is runnable. */
  default: string;
  /** Local mode with no on-device chat model installed: the composer shows an
   *  install hint (Settings > Models > Discover) and refuses to send. */
  needs_local_model: boolean;
}
