import { z } from 'zod';

/** GET /api/config */
export const AppConfigResponseSchema = z.object({
  chat_models: z.record(z.string(), z.string()).optional().default({}),
  effort_level: z.string().optional().default('medium'),
  // The Ultracode switch (workflow orchestration), saved next to the level.
  ultracode: z.boolean().optional().default(false),
  permission_mode: z.string().optional().default('default'),
  transcription_backend: z.enum(['whisper', 'streaming']).optional().default('streaming'),
  // Where models run: cloud (Bedrock) | hybrid (per-capability) | local (on-device).
  model_mode: z.enum(['cloud', 'hybrid', 'local']).optional().default('cloud'),
  // Per-capability backend overrides, consulted only in hybrid mode.
  backends: z.record(z.string(), z.string()).optional().default({}),
  // First-run model-mode notice dismissed (config-backed; see AppConfig).
  mode_notice_seen: z.boolean().optional().default(false),
}).passthrough();

/** GET /api/models */
export const ModelsResponseSchema = z.object({
  models: z.array(z.object({
    key: z.string(),
    name: z.string(),
    // Models flagged requires_data_retention (Fable 5.2, Opus 5.6) require account-wide Bedrock data retention.
    requires_data_retention: z.boolean().optional().default(false),
    // On-device model — runs via the local runtime, not Bedrock.
    is_local: z.boolean().optional().default(false),
    // Who runs it (groups the composer's model menu).
    provider: z.enum(['anthropic', 'openai', 'local']).optional(),
    // Serving engine for a local model: gguf (slider is live) or mlx (the window
    // is the model's own, slider read-only). null for cloud models.
    engine: z.enum(['gguf', 'mlx']).nullish(),
    // The local model's own maximum context (tokens): the slider's ceiling.
    // null when not readable or for cloud models.
    max_ctx: z.number().nullish(),
    // Whether this local model has a toggleable thinking/reasoning mode.
    supports_thinking: z.boolean().optional().default(false),
    // Whether this local model can use tools (local agentic loop).
    supports_tools: z.boolean().optional().default(false),
    // Per-model effort catalogue (empty ⇒ no effort, e.g. Haiku).
    effort_levels: z.array(z.string()).optional().default([]),
    default_effort: z.string().optional().default('medium'),
    // The model can run workflow orchestration. This row is a plain z.object,
    // so the key must stay declared: dropped, the default false would switch
    // Ultracode off on every model with no error.
    supports_ultracode: z.boolean().optional().default(false),
  })).optional().default([]),
  // '' when the active mode can run nothing (never a hardcoded cloud stand-in).
  default: z.string().optional().default(''),
  // Local mode with no on-device chat model installed.
  needs_local_model: z.boolean().optional().default(false),
});

/** GET / PUT /api/data-retention */
export const DataRetentionResponseSchema = z.object({
  mode: z.string().optional().default(''),
  enabled: z.boolean().optional().default(false),
}).passthrough();

/** GET /api/permissions */
export const PermissionsResponseSchema = z.object({
  mode: z.string().optional().default('default'),
}).passthrough();

/** GET /api/mcp/servers: the one MCP server list (src/stores/mcpStore.ts).
 *  The backend coerces every field to these types, so the shape is exact. */
export const MCPServersResponseSchema = z.object({
  servers: z.record(z.string(), z.object({
    command: z.string(),
    args: z.array(z.string()),
    env: z.record(z.string(), z.string()),
    enabled: z.boolean(),
    status: z.enum(['connecting', 'connected', 'error', 'stopped']),
    tools: z.array(z.string()),
    error: z.string().nullable(),
    url: z.string(),
    bearer_token_env_var: z.string(),
    approval_mode: z.string(),
    tool_overrides: z.record(z.string(), z.string()),
    enabled_tools: z.array(z.string()),
    disabled_tools: z.array(z.string()),
    prompts: z.array(z.object({
      name: z.string(),
      command: z.string(),
      description: z.string(),
      arguments: z.array(z.object({
        name: z.string(),
        description: z.string(),
        required: z.boolean(),
      })),
    })),
    resources: z.array(z.object({
      uri: z.string(),
      mention: z.string(),
      name: z.string(),
      description: z.string(),
    })),
  })),
  revision: z.number(),
  config_error: z.string().nullable(),
  pending_elicitations: z.array(z.object({
    elicitation_id: z.string(),
    server: z.string(),
    session_id: z.string().nullable().optional(),
    mode: z.string(),
    message: z.string(),
    requested_schema: z.record(z.string(), z.unknown()).nullable().optional(),
    url: z.string().nullable().optional(),
  })),
});

/** GET /api/skills */
export const SkillsResponseSchema = z.object({
  skills: z.array(z.object({
    name: z.string(),
    description: z.string().optional(),
    enabled: z.boolean(),
    isFolder: z.boolean().optional(),
    hasScripts: z.boolean().optional(),
    trusted: z.boolean().optional(),
    userInvocable: z.boolean().optional(),
    modelInvocable: z.boolean().optional(),
  })).optional().default([]),
});
