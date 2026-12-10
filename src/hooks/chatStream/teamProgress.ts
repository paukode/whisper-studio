/**
 * Agent-row progress folding for the chat stream.
 *
 * Pure helpers: they translate the server's team_progress SSE side-effects
 * (one card per blocking Agent call, keyed by its card id, ``team_id`` in
 * the frame) into a teamReports map. The map-level fold
 * (foldTeamProgressIntoMap) runs against the turn-local live report in the
 * chat store while the assistant message does not exist yet. No React here.
 */
import { agentStatusOf } from '@/utils/agentOutcome';
import type {
  TeamAgentReport,
  TeamProgressEvent,
  TeamReportData,
  ToolUseEvent,
} from '@/types/chat';

/** Stable key under which an agent's progress is filed within a team report.
 *  Prefer agent_name (stable across the whole run, known from team_started).
 *  Fall back to agent_id (only known after the agent's `started` event). */
function _agentKey(ev: TeamProgressEvent): string | null {
  return (ev.agent_name ?? ev.agent_id) || null;
}

function _phaseToStatus(phase: TeamProgressEvent['phase']): TeamAgentReport['status'] {
  return agentStatusOf(phase) ?? 'pending';
}

export function foldTeamProgressIntoMap(
  prior: Record<string, TeamReportData> | undefined,
  ev: TeamProgressEvent,
): Record<string, TeamReportData> | null {
  const teamId = ev.team_id ?? '';
  if (!teamId && ev.phase !== 'team_started') return null;

  const teamReports: Record<string, TeamReportData> = { ...(prior ?? {}) };

  // team_started: create the scaffold.
  if (ev.phase === 'team_started') {
    const tid = ev.team_id ?? '';
    if (!tid) return null;
    const agents: Record<string, TeamAgentReport> = {};
    const agentOrder: string[] = [];
    for (const a of ev.agents ?? []) {
      const key = a.name;
      agents[key] = {
        name: a.name,
        task: a.task,
        agent_type: a.agent_type,
        role: a.role ?? 'team',
        status: 'pending',
      };
      agentOrder.push(key);
    }
    teamReports[tid] = {
      team_id: tid,
      team_name: ev.team_name ?? '',
      description: ev.description,
      status: 'running',
      started_at: Date.now(),
      agents,
      agentOrder,
    };
    return teamReports;
  }

  const existing = teamReports[teamId];
  if (!existing) {
    // event arrived before (or without) a team_started — synthesize a minimal
    // scaffold so we don't lose the data.
    teamReports[teamId] = {
      team_id: teamId,
      team_name: ev.team_name ?? '',
      description: ev.description,
      status: 'running',
      started_at: Date.now(),
      agents: {},
      agentOrder: [],
    };
  }

  // team_completed: just flip the status, keep agents untouched.
  if (ev.phase === 'team_completed') {
    const tr = teamReports[teamId];
    teamReports[teamId] = { ...tr, status: 'completed', completed_at: Date.now() };
    return teamReports;
  }

  // Per-agent event. Find (or create) the agent row.
  const tr = teamReports[teamId];
  const key = _agentKey(ev);
  if (!key) return null;
  const agents = { ...tr.agents };
  const agentOrder = [...tr.agentOrder];
  let agent = agents[key];
  if (!agent) {
    agent = {
      name: ev.agent_name ?? ev.agent_id ?? key,
      task: ev.task ?? '',
      agent_type: ev.agent_type ?? 'general',
      role: 'team',
      status: 'pending',
    };
    agents[key] = agent;
    agentOrder.push(key);
  }

  const merged: TeamAgentReport = {
    ...agent,
    agent_id: ev.agent_id ?? agent.agent_id,
    agent_type: ev.agent_type ?? agent.agent_type,
    model: ev.model ?? agent.model,
    // A spawned child announces its parent on every event; latch it so the
    // card can badge the row even if a later event omits the field.
    parent_agent_id: ev.parent_agent_id ?? agent.parent_agent_id,
    // The started event carries the (full) task for rows that were not
    // pre-announced by team_started — spawned children in particular.
    task: agent.task || (ev.task ?? ''),
    status: _phaseToStatus(ev.phase),
    turns_used: ev.turns_used ?? agent.turns_used,
    stop_reason: ev.stop_reason ?? agent.stop_reason,
  };
  agents[key] = merged;
  teamReports[teamId] = { ...tr, agents, agentOrder };
  return teamReports;
}

/** Mirror of the backend `_spawn_label` (server/agent_tools/spawn.py): first
 *  line of the agent's name (else its task), capped at 60 chars with an
 *  ellipsis. Used to match an Agent tool to its card while the tool is still
 *  running (before its result JSON carries the card_id). */
export function spawnLabel(task: string, maxLen = 60): string {
  const first = (task ?? '').trim().split('\n')[0]?.trim() || 'agent';
  return first.length <= maxLen ? first : first.slice(0, maxLen - 1).trimEnd() + '…';
}

/** The cards of an agent-tool group's blocking Agent calls, in tool order:
 *  the exact card_id from the tool's result JSON, else a match on the spawn
 *  label (the agent's name, else its task) while the tool is still running.
 *  Shared by ChatMessage (committed) and StreamingMessage (live). */
export function findMatchingTeamReports(
  tools: ToolUseEvent[],
  teamReports: Record<string, TeamReportData> | undefined,
): TeamReportData[] {
  if (!teamReports || Object.keys(teamReports).length === 0) return [];
  const matched: TeamReportData[] = [];
  const seen = new Set<string>();
  const add = (r: TeamReportData | undefined) => {
    if (r && !seen.has(r.team_id)) {
      seen.add(r.team_id);
      matched.push(r);
    }
  };
  for (const t of tools) {
    if (t.toolName !== 'Agent') continue;
    // Background agents have no card here; they show in the header's task list.
    if (t.input?.background as boolean | undefined) continue;
    if (typeof t.result === 'string' && t.result.length > 0) {
      try {
        const parsed = JSON.parse(t.result) as { card_id?: string };
        if (parsed.card_id && teamReports[parsed.card_id]) {
          add(teamReports[parsed.card_id]);
          continue;
        }
      } catch {
        // not parseable yet — fall through to name match
      }
    }
    const name = spawnLabel(
      ((t.input?.name as string | undefined) || (t.input?.task as string | undefined)) ?? '',
    );
    if (!name) continue;
    add(Object.values(teamReports).find((r) => r.team_name === name && !seen.has(r.team_id)));
  }
  return matched;
}
