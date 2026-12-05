import { describe, it, expect } from 'vitest';
import { computeTaskCheckpoints, resolveTaskCheckpoints } from './TaskCard';
import { taskProgress, type SessionTask } from '@/stores/taskStore';
import type { ToolUseEvent } from '@/types/chat';

type Item = [content: string, status: string];

let seq = 0;
/** One Tasks call: the whole list. */
const write = (items: Item[], result = 'Task list saved.'): ToolUseEvent => ({
  toolId: `tasks-${seq++}`,
  toolName: 'Tasks',
  input: { items: items.map(([content, status]) => ({ content, status })) },
  result,
  status: 'complete',
});
const msg = (toolUse: ToolUseEvent[]) => ({ toolUse });

describe('computeTaskCheckpoints', () => {
  it('shows a row when the list changes and skips unchanged turns', () => {
    const messages = [
      msg([]), // 0: user, no tools
      msg([write([['A', 'completed'], ['B', 'pending'], ['C', 'pending']])]), // 1: 1/3 -> checkpoint
      msg([write([['A', 'completed'], ['B', 'pending'], ['C', 'pending']])]), // 2: still 1/3 -> none
      msg([write([['A', 'completed'], ['B', 'completed'], ['C', 'completed']])]), // 3: 3/3 -> checkpoint
    ];

    const cps = computeTaskCheckpoints(messages);
    expect([...cps.keys()].sort((x, y) => x - y)).toEqual([1, 3]);
    expect(taskProgress(cps.get(1)!)).toMatchObject({ done: 1, total: 3 });
    expect(taskProgress(cps.get(3)!)).toMatchObject({ done: 3, total: 3 });
  });

  it('takes the newest call of a message as the list', () => {
    const cps = computeTaskCheckpoints([
      msg([write([['A', 'in_progress'], ['B', 'pending']]), write([['A', 'completed'], ['B', 'in_progress']])]),
    ]);
    expect(cps.get(0)!.map((t) => [t.id, t.subject, t.status])).toEqual([
      ['1', 'A', 'completed'],
      ['2', 'B', 'in_progress'],
    ]);
  });

  it('ignores a call the tracker refused', () => {
    const cps = computeTaskCheckpoints([
      msg([write([['A', 'in_progress'], ['B', 'pending']])]),
      msg([write([['A', 'in_progress'], ['B', 'in_progress']], 'Error: At most one item can be in_progress.')]),
    ]);
    expect([...cps.keys()]).toEqual([0]);
  });

  it('returns an empty map when no message has task tools', () => {
    const cps = computeTaskCheckpoints([msg([]), msg([{ toolId: 'r', toolName: 'Read', input: {}, status: 'complete' }])]);
    expect(cps.size).toBe(0);
  });

  it('never emits a checkpoint for a cleared list', () => {
    const cps = computeTaskCheckpoints([
      msg([write([['A', 'pending']])]), // 0: 0/1 -> checkpoint
      msg([write([])]), // 1: empty -> no checkpoint
    ]);
    expect([...cps.keys()]).toEqual([0]);
  });
});

describe('resolveTaskCheckpoints — current row is single-sourced from the store', () => {
  const t = (id: string, status: string): SessionTask => ({ id, subject: id.toUpperCase(), status });
  const s = (...tasks: SessionTask[]) => tasks;

  // The committed tool calls only recorded item A completing (the later lists
  // never landed in a committed message's toolUse), so the DERIVED checkpoint
  // stays at 1/4 while the authoritative task store advances to 4/4.
  const frozenMessages = [
    msg([]), // 0: user
    msg([write([['A', 'completed'], ['B', 'pending'], ['C', 'pending'], ['D', 'pending']])]), // 1: derived cumulative freezes at 1/4
    msg([{ toolId: 'r', toolName: 'Read', input: {}, status: 'complete' }]), // 2: final report, no task tools
  ];

  it('derived checkpoint alone is stale (the bug): shows 1/4 not the real 4/4', () => {
    const cps = computeTaskCheckpoints(frozenMessages);
    expect([...cps.keys()]).toEqual([1]);
    expect(taskProgress(cps.get(1)!)).toMatchObject({ done: 1, total: 4 });
  });

  it('binds the most-recent row to the store so the chip matches the panel (4/4)', () => {
    const store = s(t('t1', 'completed'), t('t2', 'completed'), t('t3', 'completed'), t('t4', 'completed'));
    const { checkpoints, liveIdx } = resolveTaskCheckpoints(frozenMessages, store, false);
    expect(liveIdx).toBe(1);
    // The current inline chip now reads the SAME array the Tasks panel reads.
    expect(checkpoints.get(1)).toBe(store);
    const chip = taskProgress(checkpoints.get(1)!);
    const panel = taskProgress(store); // TasksPanel reads exactly this
    expect(chip).toEqual(panel);
    expect(chip).toMatchObject({ done: 4, total: 4, active: false });
  });

  it('tracks the store as it advances 1/4 -> 2/4 -> 3/4 -> 4/4', () => {
    const stages: Array<[SessionTask[], number]> = [
      [s(t('t1', 'completed'), t('t2', 'in_progress'), t('t3', 'pending'), t('t4', 'pending')), 1],
      [s(t('t1', 'completed'), t('t2', 'completed'), t('t3', 'in_progress'), t('t4', 'pending')), 2],
      [s(t('t1', 'completed'), t('t2', 'completed'), t('t3', 'completed'), t('t4', 'in_progress')), 3],
      [s(t('t1', 'completed'), t('t2', 'completed'), t('t3', 'completed'), t('t4', 'completed')), 4],
    ];
    for (const [store, expectedDone] of stages) {
      const { checkpoints } = resolveTaskCheckpoints(frozenMessages, store, false);
      expect(taskProgress(checkpoints.get(1)!).done).toBe(expectedDone);
    }
    // Final stage: all done, nothing in progress -> the chip resolves complete.
    const final = resolveTaskCheckpoints(frozenMessages, stages[3][0], false);
    expect(taskProgress(final.checkpoints.get(1)!)).toMatchObject({ done: 4, total: 4, active: false });
  });

  it('preserves earlier historical checkpoints while binding only the last', () => {
    const messages = [
      msg([write([['A', 'completed'], ['B', 'pending'], ['C', 'pending'], ['D', 'pending']])]), // 0: 1/4 -> historical checkpoint
      msg([write([['A', 'completed'], ['B', 'in_progress'], ['C', 'pending'], ['D', 'pending']])]), // 1: 1/4 + active -> new checkpoint
    ];
    const store = s(t('t1', 'completed'), t('t2', 'completed'), t('t3', 'completed'), t('t4', 'completed'));
    const { checkpoints, liveIdx } = resolveTaskCheckpoints(messages, store, false);
    expect(liveIdx).toBe(1);
    // Earlier checkpoint keeps its point-in-time snapshot (1/4)...
    expect(taskProgress(checkpoints.get(0)!)).toMatchObject({ done: 1, total: 4 });
    // ...and only the last one is bound to the authoritative store (4/4).
    expect(checkpoints.get(1)).toBe(store);
  });

  it('stays historical while streaming (live row is the StreamingMessage row)', () => {
    const store = s(t('t1', 'completed'), t('t2', 'completed'), t('t3', 'completed'), t('t4', 'completed'));
    const { checkpoints, liveIdx } = resolveTaskCheckpoints(frozenMessages, store, true);
    expect(liveIdx).toBe(-1);
    // Not bound to the store while streaming -> derived value retained.
    expect(checkpoints.get(1)).not.toBe(store);
    expect(taskProgress(checkpoints.get(1)!)).toMatchObject({ done: 1, total: 4 });
  });

  it('suppresses all rows when the store is authoritatively empty', () => {
    const { checkpoints, liveIdx } = resolveTaskCheckpoints(frozenMessages, [], false);
    expect(checkpoints.size).toBe(0);
    expect(liveIdx).toBe(-1);
  });

  it('uses derived checkpoints as-is when the store is not yet hydrated', () => {
    const { checkpoints, liveIdx } = resolveTaskCheckpoints(frozenMessages, undefined, false);
    expect(liveIdx).toBe(-1);
    expect(taskProgress(checkpoints.get(1)!)).toMatchObject({ done: 1, total: 4 });
  });
});
