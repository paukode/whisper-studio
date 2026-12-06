import { describe, expect, it } from 'vitest';
import {
  SessionSummarySchema,
  SessionListResponseSchema,
  AppConfigResponseSchema,
  ModelsResponseSchema,
  PermissionsResponseSchema,
  MCPServersResponseSchema,
  SkillsResponseSchema,
  SSEEventDataSchema,
} from './index';

// ── SessionSummarySchema ──

describe('SessionSummarySchema', () => {
  it('parses a valid session summary', () => {
    const input = { id: '123', title: 'Test', date: '2024-01-01', segmentCount: 3, chatCount: 5 };
    const result = SessionSummarySchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.id).toBe('123');
      expect(result.data.segmentCount).toBe(3);
    }
  });

  it('applies defaults for optional fields', () => {
    const result = SessionSummarySchema.safeParse({ id: 'abc' });
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.title).toBe('Untitled');
      expect(result.data.date).toBe('');
      expect(result.data.segmentCount).toBe(0);
      expect(result.data.chatCount).toBe(0);
    }
  });

  it('rejects missing id', () => {
    const result = SessionSummarySchema.safeParse({ title: 'No ID' });
    expect(result.success).toBe(false);
  });
});

describe('SessionListResponseSchema', () => {
  it('parses an array of session summaries', () => {
    const input = [
      { id: '1', title: 'A' },
      { id: '2', title: 'B', segmentCount: 10 },
    ];
    const result = SessionListResponseSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) expect(result.data).toHaveLength(2);
  });
});

// ── AppConfigResponseSchema ──

describe('AppConfigResponseSchema', () => {
  it('parses a full config response', () => {
    const input = {
      chat_models: { opus: 'Claude Opus' },
      effort_level: 'high',
      permission_mode: 'plan',
    };
    const result = AppConfigResponseSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.permission_mode).toBe('plan');
    }
  });

  it('applies defaults for missing fields', () => {
    const result = AppConfigResponseSchema.safeParse({});
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.effort_level).toBe('medium');
    }
  });

  it('reads the Ultracode switch as a boolean that is off when absent', () => {
    for (const on of [true, false]) {
      const result = AppConfigResponseSchema.safeParse({ effort_level: 'low', ultracode: on });
      expect(result.success && result.data.ultracode).toBe(on);
    }
    const absent = AppConfigResponseSchema.safeParse({});
    expect(absent.success && absent.data.ultracode).toBe(false);
    // The switch is a boolean, never a level name.
    expect(AppConfigResponseSchema.safeParse({ ultracode: 'max' }).success).toBe(false);
  });
});

// ── ModelsResponseSchema ──

describe('ModelsResponseSchema', () => {
  it('parses models list', () => {
    const input = { models: [{ key: 'opus', name: 'Claude Opus' }], default: 'opus' };
    const result = ModelsResponseSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.models).toHaveLength(1);
      expect(result.data.default).toBe('opus');
    }
  });

  // The row is a plain z.object: a key it does not declare is dropped. The
  // Ultracode switch is enabled by supports_ultracode, so losing the key here
  // would disable the switch on every model with no error.
  it('keeps supports_ultracode on each row, false when the server omits it', () => {
    const rows = [
      { key: 'opus', name: 'Opus', effort_levels: ['high', 'max'], supports_ultracode: true },
      { key: 'haiku', name: 'Haiku', supports_ultracode: false },
      { key: 'old', name: 'Old row' },
    ];
    const result = ModelsResponseSchema.safeParse({ models: rows, default: 'opus' });
    expect(result.success).toBe(true);
    if (!result.success) return;
    const parsed = Object.fromEntries(result.data.models.map((m) => [m.key, m.supports_ultracode]));
    expect(parsed).toEqual({ opus: true, haiku: false, old: false });
    // The levels are passed through as sent; the capability is its own field.
    expect(result.data.models[0].effort_levels).toEqual(rows[0].effort_levels);
  });
});

// ── PermissionsResponseSchema ──

describe('PermissionsResponseSchema', () => {
  it('parses permission mode', () => {
    const result = PermissionsResponseSchema.safeParse({ mode: 'plan' });
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.mode).toBe('plan');
  });

  it('defaults to "default" mode', () => {
    const result = PermissionsResponseSchema.safeParse({});
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.mode).toBe('default');
  });
});

// ── MCPServersResponseSchema ──

describe('MCPServersResponseSchema', () => {
  const server = {
    command: 'node',
    args: ['server.js'],
    env: {},
    enabled: true,
    status: 'connected',
    tools: ['mcp__myServer__ping'],
    error: null,
    url: '',
    bearer_token_env_var: '',
    approval_mode: 'auto',
    tool_overrides: {},
    enabled_tools: [],
    disabled_tools: [],
    prompts: [{
      name: 'review',
      command: 'myServer:review',
      description: 'Review a PR',
      arguments: [{ name: 'number', description: '', required: true }],
    }],
    resources: [{ uri: 'issue://1', mention: 'myServer:issue://1', name: 'Issue 1', description: '' }],
  };

  it('parses the server list with its revision and pending elicitations', () => {
    const result = MCPServersResponseSchema.safeParse({
      servers: { myServer: server },
      revision: 4,
      config_error: null,
      pending_elicitations: [],
    });
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.servers.myServer.tools).toEqual(['mcp__myServer__ping']);
      expect(result.data.servers.myServer.prompts[0].command).toBe('myServer:review');
      expect(result.data.servers.myServer.resources[0].mention).toBe('myServer:issue://1');
      expect(result.data.revision).toBe(4);
    }
  });

  it('rejects a response without the revision the live updates rely on', () => {
    const result = MCPServersResponseSchema.safeParse({
      servers: { myServer: server },
      config_error: null,
      pending_elicitations: [],
    });
    expect(result.success).toBe(false);
  });
});

// ── SkillsResponseSchema ──

describe('SkillsResponseSchema', () => {
  it('parses skills list', () => {
    const input = {
      skills: [{ name: 'test-skill', enabled: true }],
    };
    const result = SkillsResponseSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.skills).toHaveLength(1);
  });
});

// ── SSEEventDataSchema ──

describe('SSEEventDataSchema', () => {
  it('parses text streaming event', () => {
    const result = SSEEventDataSchema.safeParse({ text: 'Hello' });
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.text).toBe('Hello');
  });

  it('parses approval event', () => {
    const input = {
      approval_request: {
        card_id: 'card_1',
        tool_use_id: 'tu_1',
        action: 'file_write',
        category: 'write',
        preview: 'diff',
        summary: 'Write /test.txt',
        payload: { path: '/test.txt', content: 'data' },
      },
    };
    const result = SSEEventDataSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.approval_request?.card_id).toBe('card_1');
      expect(result.data.approval_request?.action).toBe('file_write');
      expect(result.data.approval_request?.preview).toBe('diff');
    }
  });

  it('parses usage event', () => {
    const input = { usage: { input_tokens: 100, output_tokens: 50, total_prompt: 100, total_output: 50, estimated_cost_usd: 0.01 } };
    const result = SSEEventDataSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.usage?.input_tokens).toBe(100);
  });

  it('accepts unknown future fields (passthrough)', () => {
    const result = SSEEventDataSchema.safeParse({ text: 'hi', new_field: true });
    expect(result.success).toBe(true);
  });

  it('parses ws_auto_applied event', () => {
    const input = { ws_auto_applied: { path: '/a.ts', content: 'code' } };
    const result = SSEEventDataSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.ws_auto_applied?.path).toBe('/a.ts');
  });

  // Top-level passthrough (above) does NOT extend into nested objects: a plain
  // z.object drops unknown keys. workflow_preview.model_id was being stripped
  // here, so the approval card posted no model and every approved workflow ran
  // — and was priced — on the config default instead of the session's model.
  it('keeps workflow_preview.model_id so the approved run uses the session model', () => {
    const input = {
      workflow_preview: {
        script: 'export const meta = {}',
        name: 'fix-and-verify',
        model_id: 'openai.gpt-5.6-sol',
        budget_tokens: null,
      },
    };
    const result = SSEEventDataSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.workflow_preview?.model_id).toBe('openai.gpt-5.6-sol');
    }
  });

  // Same trap, same nested object: without effort_label in the schema the card
  // posts no effort and the approved run reasons at the provider default,
  // whatever thinking level the composer shows.
  it('keeps workflow_preview.effort_label so the approved run uses the session effort', () => {
    const input = {
      workflow_preview: {
        script: 'export const meta = {}',
        name: 'repo-review',
        model_id: 'global.anthropic.claude-sonnet-5',
        effort_label: 'max',
        budget_tokens: null,
      },
    };
    const result = SSEEventDataSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.workflow_preview?.effort_label).toBe(input.workflow_preview.effort_label);
    }
  });

  // And again in turn_downgrade: a turn that asked for Ultracode on a model
  // that cannot orchestrate runs without it. If the key is not declared the
  // nested object drops it and the toast has nothing to report.
  it('keeps turn_downgrade.ultracode_dropped, and takes a frame without it', () => {
    const frame = {
      requested_model: 'sonnet5.5',
      effective_model: 'sonnet5.5',
      requested_effort: 'high',
      effective_effort: 'high',
      model_changed: false,
      effort_changed: false,
      reason: 'this model cannot run workflows',
    };
    const dropped = SSEEventDataSchema.safeParse({ turn_downgrade: { ...frame, ultracode_dropped: true } });
    expect(dropped.success).toBe(true);
    if (dropped.success) expect(dropped.data.turn_downgrade).toEqual({ ...frame, ultracode_dropped: true });

    const plain = SSEEventDataSchema.safeParse({ turn_downgrade: frame });
    expect(plain.success).toBe(true);
    if (plain.success) expect(plain.data.turn_downgrade?.ultracode_dropped).toBeUndefined();
  });

  it('validates every goal_eval verdict, not_checked included', () => {
    for (const verdict of ['achieved', 'not_achieved', 'blocked', 'not_checked']) {
      const result = SSEEventDataSchema.safeParse({
        goal_eval: { verdict, feedback: 'why', confidence: 0, attempt: 1, cap: 8 },
      });
      expect(result.success).toBe(true);
      if (result.success) expect(result.data.goal_eval?.verdict).toBe(verdict);
    }
    expect(SSEEventDataSchema.safeParse({ goal_eval: { verdict: 'maybe' } }).success).toBe(false);
  });

  // Same trap again: without workspace_path in the schema, the card shows no
  // pinned folder and the approved run falls back to whatever is connected
  // when the user clicks Approve, not the folder the preview actually showed.
  it('keeps workflow_preview.workspace_path so the approved run stays pinned', () => {
    const input = {
      workflow_preview: {
        script: 'export const meta = {}',
        name: 'repo-review',
        model_id: 'global.anthropic.claude-sonnet-5',
        workspace_path: '/Users/me/Downloads/project1',
        budget_tokens: null,
      },
    };
    const result = SSEEventDataSchema.safeParse(input);
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.workflow_preview?.workspace_path).toBe('/Users/me/Downloads/project1');
    }
  });

  // The call id, the verdict and the exit code ride at the top level of the
  // tool frames, where the passthrough would keep them anyway; they are named
  // so the type carries them.
  it('keeps tool_use_id, is_error and exit_code on the tool frames', () => {
    const start = SSEEventDataSchema.safeParse({ skill: 'Bash', input: {}, tool_use_id: 'tu_1' });
    expect(start.success).toBe(true);
    if (start.success) expect(start.data.tool_use_id).toBe('tu_1');

    const failed = SSEEventDataSchema.safeParse({
      skill_result: 'Bash',
      output: 'boom\n(exit code 2)',
      tool_use_id: 'tu_1',
      is_error: true,
      exit_code: 2,
    });
    expect(failed.success).toBe(true);
    if (failed.success) expect(failed.data).toMatchObject({ tool_use_id: 'tu_1', is_error: true, exit_code: 2 });

    // A tool with no exit code sends null; a frame a provider could not tag
    // sends an empty id.
    const read = SSEEventDataSchema.safeParse({
      skill_result: 'Read',
      output: 'const a = 1;',
      tool_use_id: '',
      is_error: false,
      exit_code: null,
    });
    expect(read.success).toBe(true);
    if (read.success) {
      expect(read.data.tool_use_id).toBe('');
      expect(read.data.exit_code).toBeNull();
    }
  });

  // meta nests in a plain z.object too: every key the server sends is named,
  // and a null (no such number for this tool) survives as a null.
  it('keeps every key of a skill_result meta, nulls included', () => {
    const meta = {
      duration_ms: 7,
      output_chars: 120,
      truncated: true,
      lines: null,
      bytes: 240,
      added: 3,
      removed: 1,
    };
    const result = SSEEventDataSchema.safeParse({
      skill_result: 'Write.replace',
      output: 'Wrote a.py',
      tool_use_id: 'tu_w',
      is_error: false,
      exit_code: null,
      meta,
    });
    expect(result.success).toBe(true);
    if (result.success) expect(result.data.meta).toEqual(meta);

    // A number of the wrong type fails the frame instead of passing as a chip.
    expect(SSEEventDataSchema.safeParse({ skill_result: 'x', meta: { duration_ms: 'slow' } }).success).toBe(false);
  });

  // skill_progress nests its id in a plain z.object, which drops every key it
  // does not name: the same trap as workflow_preview.model_id above.
  it('keeps skill_progress.tool_use_id so a streaming call is updated by id', () => {
    const result = SSEEventDataSchema.safeParse({
      skill_progress: { name: 'Artifact.create', chars: 4096, tool_use_id: 'tu_art' },
    });
    expect(result.success).toBe(true);
    if (result.success) {
      expect(result.data.skill_progress).toEqual({ name: 'Artifact.create', chars: 4096, tool_use_id: 'tu_art' });
    }
    const named = SSEEventDataSchema.safeParse({
      skill_progress: { name: 'Write.replace', chars: 4096, tool_use_id: 'tu_w', input: { path: 'a/b.html' } },
    });
    expect(named.success).toBe(true);
    if (named.success) {
      expect(named.data.skill_progress?.input).toEqual({ path: 'a/b.html' });
    }
  });
});
