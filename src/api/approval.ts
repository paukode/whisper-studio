import { get, post } from './client';

/**
 * What actually happened when an approved action ran.
 *
 * THE definition — the approval card and the continuation leg
 * (sendApprovalContinuation, which turns this into the model's tool_result)
 * both import it from here. A second, narrower copy used to live in sseStream;
 * the two only ever type-checked because they were structurally compatible, and
 * `ws_folder_opened` was invisible to everything that used the narrow one.
 */
export interface ApprovalOutcome {
  ok: boolean;
  /** What the model reads: outside content keeps its frame lines. */
  output?: string;
  error?: string;
  /** What the person reads (the row, the toast): `output` and `error`
   *  without the frame lines of outside content. The server sets them; an
   *  outcome made in the client (a failed request) has no frame to remove. */
  shown_output?: string | null;
  shown_error?: string | null;
  /**
   * Set when the approved action connected a new workspace (e.g.
   * OpenFolder). The frontend switches the active workspace to this path.
   */
  ws_folder_opened?: string | null;
  /** The user's Stop ended the action before it finished (an approved shell
   *  command; git and other actions are left to finish). */
  stopped?: boolean;
  /** A file write's diff stats (server/approval/executors.py _do_write), the
   *  same numbers the inline path puts in its skill_result meta; null for
   *  every other action. */
  stats?: ApprovalStats | null;
  /** A finished command's exit status (Bash, AwsCli), the one
   *  the inline path's skill_result frame carries; null for every other
   *  action, and for a command that went to the background or was stopped. */
  exit_code?: number | null;
  /** What only the model reads after `output`: the project's formatter and
   *  linter after a code file write (server/code_tools/after_write.py). The
   *  continuation appends it to the tool_result; the activity row never
   *  shows it. */
  model_note?: string | null;
}

/** What a write changed: lines added and removed against the file before it
 *  (null when that file could not be read), and the lines and bytes of the
 *  file on disk after it. `approximate` says the exact diff was over its
 *  bounds and the counts are an estimate; `stored` says the edit was kept
 *  for the diff dialog (GET /api/workspace/edits/{id}). */
export interface ApprovalStats {
  added?: number | null;
  removed?: number | null;
  lines?: number | null;
  bytes?: number | null;
  approximate?: boolean;
  stored?: boolean;
}

/**
 * Run the action of the approval card the user said Yes to. The server
 * keeps every card it showed (server/approval/cards.py) and runs the action,
 * payload and sandbox scope it recorded for `card_id`, at most once; a card
 * it no longer knows, or one already answered, comes back as a failed
 * outcome saying so.
 */
export function executeApproval(cardId: string): Promise<ApprovalOutcome> {
  return post<ApprovalOutcome>('/api/approval/execute', { card_id: cardId });
}

/** A background agent's approval card as the server sends it
 *  (server/approval/agent_asks.py): the fields of a chat's approval_request,
 *  plus the chat it asks in and the agent that waits on it. */
export interface AgentApprovalWire {
  card_id: string;
  tool_use_id: string;
  action: string;
  tool?: string;
  category: string;
  preview: 'diff' | 'command' | 'text';
  summary: string;
  payload: Record<string, unknown>;
  risk_hint?: 'low' | 'medium' | 'high' | null;
  explanation?: string | Record<string, unknown> | null;
  always_asks?: boolean;
  session_id: string;
  agent_id: string;
  agent_name: string;
}

/** The agent cards still waiting, for a window that opened after they went
 *  out. */
export function fetchAgentApprovals(): Promise<{ cards: AgentApprovalWire[] }> {
  return get<{ cards: AgentApprovalWire[] }>('/api/approval/agent-cards');
}

/** Answer a background agent's card. The agent runs the action on Yes and
 *  gets a denial on No; `error` says why the answer could not be delivered
 *  (the agent stopped, or the card was already answered). */
export function answerAgentApproval(
  cardId: string,
  approved: boolean,
): Promise<{ ok: boolean; error?: string | null }> {
  return post('/api/approval/agent-answer', { card_id: cardId, approved });
}
