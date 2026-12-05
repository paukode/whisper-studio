import { describe, expect, it } from 'vitest';
import {
  findMatchingTeamReports,
  foldTeamProgressIntoMap,
  spawnLabel,
} from './teamProgress';
import type { TeamProgressEvent, ToolUseEvent } from '@/types/chat';

describe('foldTeamProgressIntoMap', () => {
  it('builds the scaffold from team_started and tracks per-agent status', () => {
    const scaffold = foldTeamProgressIntoMap(undefined, {
      phase: 'team_started', team_id: 't1', team_name: 'audit',
      agents: [
        { name: 'a', task: 'ta', agent_type: 'explore', role: 'team' },
        { name: 'b', task: 'tb', agent_type: 'verify', role: 'team' },
      ],
    } as TeamProgressEvent)!;
    expect(scaffold.t1.status).toBe('running');
    expect(scaffold.t1.started_at).toBeTypeOf('number');
    expect(scaffold.t1.agentOrder).toEqual(['a', 'b']);
    expect(scaffold.t1.agents.a.status).toBe('pending');

    const running = foldTeamProgressIntoMap(scaffold, {
      phase: 'tool_call', team_id: 't1', agent_name: 'a', tool_name: 'Grep',
    } as TeamProgressEvent)!;
    expect(running.t1.agents.a.status).toBe('running');
    expect(running.t1.agents.b.status).toBe('pending');
    // Pure: the prior map is untouched.
    expect(scaffold.t1.agents.a.status).toBe('pending');
  });

  it('ignores team-less events and synthesizes a scaffold for early events', () => {
    expect(foldTeamProgressIntoMap(undefined, {
      phase: 'tool_call', agent_name: 'x',
    } as TeamProgressEvent)).toBeNull();

    const early = foldTeamProgressIntoMap(undefined, {
      phase: 'started', team_id: 't2', agent_id: 'abc123', task: 'full task text',
    } as TeamProgressEvent)!;
    expect(early.t2.agents.abc123.task).toBe('full task text');
  });

  it('maps the stopped phase onto the stopped status', () => {
    const out = foldTeamProgressIntoMap(undefined, {
      phase: 'stopped', team_id: 't3', agent_name: 'a',
    } as TeamProgressEvent)!;
    expect(out.t3.agents.a.status).toBe('stopped');
  });

  it('latches parent_agent_id so child rows stay badged', () => {
    let map = foldTeamProgressIntoMap(undefined, {
      phase: 'started', team_id: 't4', agent_id: 'child1', parent_agent_id: 'dad',
    } as TeamProgressEvent)!;
    map = foldTeamProgressIntoMap(map, {
      phase: 'turn_start', team_id: 't4', agent_id: 'child1', turn: 1,
    } as TeamProgressEvent)!;
    expect(map.t4.agents.child1.parent_agent_id).toBe('dad');
  });

  it('flips team status and stamps completed_at on team_completed', () => {
    let map = foldTeamProgressIntoMap(undefined, {
      phase: 'team_started', team_id: 't5', team_name: 'x', agents: [],
    } as TeamProgressEvent)!;
    map = foldTeamProgressIntoMap(map, {
      phase: 'team_completed', team_id: 't5',
    } as TeamProgressEvent)!;
    expect(map.t5.status).toBe('completed');
    expect(map.t5.completed_at).toBeTypeOf('number');
  });

  it('keeps the row to its state: events are not retained (the agent pane holds the record)', () => {
    let map = foldTeamProgressIntoMap(undefined, {
      phase: 'started', team_id: 't6', agent_id: 'a1',
    } as TeamProgressEvent)!;
    for (let i = 0; i < 450; i++) {
      map = foldTeamProgressIntoMap(map, {
        phase: 'turn_start', team_id: 't6', agent_id: 'a1', turn: i,
      } as TeamProgressEvent)!;
    }
    map = foldTeamProgressIntoMap(map, {
      phase: 'stopped', team_id: 't6', agent_id: 'a1', turns_used: 450, stop_reason: 'deadline',
    } as TeamProgressEvent)!;
    expect(map.t6.agents.a1).toEqual({
      name: 'a1', task: '', agent_type: 'general', role: 'team',
      agent_id: 'a1', status: 'stopped', turns_used: 450, stop_reason: 'deadline',
    });
  });
});

describe('findMatchingTeamReports (one card per blocking Agent)', () => {
  const spawnReport = (id: string, name: string) => ({
    team_id: id, team_name: name, status: 'running' as const,
    agents: {}, agentOrder: [],
  });

  it('matches a finished Agent by the card_id in its result JSON', () => {
    const tools: ToolUseEvent[] = [{
      toolId: '1', toolName: 'Agent', status: 'complete',
      input: { task: 'audit the code' },
      result: JSON.stringify({ card_id: 's1', status: 'completed' }),
    }];
    const out = findMatchingTeamReports(tools, { s1: spawnReport('s1', 'audit the code') });
    expect(out.map((r) => r.team_id)).toEqual(['s1']);
  });

  it('matches a RUNNING Agent by the spawn label derived from its task', () => {
    const task = 'Catalog the docs\nsecond line ignored';
    const tools: ToolUseEvent[] = [{
      toolId: '1', toolName: 'Agent', status: 'running', input: { task },
    }];
    const out = findMatchingTeamReports(tools, { s2: spawnReport('s2', 'Catalog the docs') });
    expect(out.map((r) => r.team_id)).toEqual(['s2']);
  });

  it('matches label with the 60-char ellipsis truncation', () => {
    const task = 'x'.repeat(100);
    const label = spawnLabel(task);
    expect(label.endsWith('…')).toBe(true);
    const tools: ToolUseEvent[] = [{
      toolId: '1', toolName: 'Agent', status: 'running', input: { task },
    }];
    const out = findMatchingTeamReports(tools, { s3: spawnReport('s3', label) });
    expect(out.map((r) => r.team_id)).toEqual(['s3']);
  });

  it('returns one report per spawn in a multi-spawn group, in tool order', () => {
    const tools: ToolUseEvent[] = [
      { toolId: '1', toolName: 'Agent', status: 'complete', input: { task: 'a' }, result: JSON.stringify({ card_id: 'sa' }) },
      { toolId: '2', toolName: 'Agent', status: 'complete', input: { task: 'b' }, result: JSON.stringify({ card_id: 'sb' }) },
    ];
    const reports = { sb: spawnReport('sb', 'b'), sa: spawnReport('sa', 'a') };
    expect(findMatchingTeamReports(tools, reports).map((r) => r.team_id)).toEqual(['sa', 'sb']);
  });

  it('skips background agents (the header task list shows them, no card)', () => {
    const tools: ToolUseEvent[] = [{
      toolId: '1', toolName: 'Agent', status: 'complete',
      input: { task: 'bg work', background: true },
    }];
    expect(findMatchingTeamReports(tools, { s4: spawnReport('s4', 'bg work') })).toEqual([]);
  });

  it('matches a RUNNING Agent by its name before its task', () => {
    const tools: ToolUseEvent[] = [{
      toolId: '1', toolName: 'Agent', status: 'running',
      input: { name: 'license scout', task: 'Look for a LICENSE file' },
    }];
    const out = findMatchingTeamReports(tools, { s5: spawnReport('s5', 'license scout') });
    expect(out.map((r) => r.team_id)).toEqual(['s5']);
  });

  it('same-name reports map to distinct spawns instead of duplicating', () => {
    const tools: ToolUseEvent[] = [
      { toolId: '1', toolName: 'Agent', status: 'running', input: { task: 'same' } },
      { toolId: '2', toolName: 'Agent', status: 'running', input: { task: 'same' } },
    ];
    const reports = { p1: spawnReport('p1', 'same'), p2: spawnReport('p2', 'same') };
    const out = findMatchingTeamReports(tools, reports);
    expect(new Set(out.map((r) => r.team_id)).size).toBe(2);
  });
});
