import { describe, it, expect } from 'vitest';
import { placeTaskCards, writtenIntro, writtenList } from './TaskCard';
import { turnEntries } from './turnEntries';
import { taskProgress, type SessionTask } from '@/stores/taskStore';
import type { ChatMessage, ToolUseEvent } from '@/types/chat';

type Item = [content: string, status: string];

let seq = 0;
/** One Tasks call: the whole list. */
const write = (items: Item[], result: string | undefined = 'Task list saved.', intro?: string): ToolUseEvent => ({
  toolId: `tasks-${seq++}`,
  toolName: 'Tasks',
  input: { ...(intro !== undefined ? { intro } : {}), items: items.map(([content, status]) => ({ content, status })) },
  result,
  status: 'complete',
});
const read = (): ToolUseEvent => ({ toolId: `read-${seq++}`, toolName: 'ws_read_file', input: {}, result: 'ok', status: 'complete' });
const user = (content: string): ChatMessage => ({ role: 'user', content, timestamp: `u-${seq++}` });
const reply = (content: string, toolUse: ToolUseEvent[] = []): ChatMessage => ({
  role: 'assistant', content, timestamp: `a-${seq++}`, toolUse,
});
const pairs = (tasks: SessionTask[] | null | undefined) => tasks?.map((t) => [t.subject, t.status]);

describe('writtenList', () => {
  it('takes the newest call as the list', () => {
    expect(pairs(writtenList([
      write([['A', 'in_progress'], ['B', 'pending']]),
      write([['A', 'completed'], ['B', 'in_progress']]),
    ]))).toEqual([['A', 'completed'], ['B', 'in_progress']]);
  });

  it('skips a refused call and a call that never ran', () => {
    const before = write([['A', 'in_progress'], ['B', 'pending']]);
    expect(pairs(writtenList([
      before,
      write([['A', 'in_progress'], ['B', 'in_progress']], 'Error: At most one item can be in_progress.'),
      write([['A', 'completed'], ['B', 'completed']], 'Not run'),
    ]))).toEqual(pairs(writtenList([before])));
  });

  it('counts a call that is still running', () => {
    expect(pairs(writtenList([write([['A', 'in_progress']], undefined)]))).toEqual([['A', 'in_progress']]);
  });

  it('keeps the last list when the model clears it', () => {
    const done = writtenList([write([['A', 'completed'], ['B', 'completed']]), write([])]);
    expect(taskProgress(done!)).toMatchObject({ done: 2, total: 2 });
  });

  it('is null when no call wrote a list', () => {
    expect(writtenList([read()])).toBeNull();
    expect(writtenList([write([])])).toBeNull();
  });
});

describe('writtenIntro', () => {
  it('keeps the newest intro when a later call only changes statuses', () => {
    expect(writtenIntro([
      write([['A', 'in_progress']], undefined, 'Old plan.'),
      write([['A', 'in_progress']], undefined, '  I will fix it.  '),
      write([['A', 'completed']]),
    ])).toBe('I will fix it.');
  });

  it('skips a refused call and a blank intro, and is null with none', () => {
    expect(writtenIntro([
      write([['A', 'in_progress']], undefined, 'Kept.'),
      write([['A', 'in_progress'], ['B', 'in_progress']], 'Error: At most one item can be in_progress.', 'Refused.'),
      write([['A', 'completed']], undefined, '   '),
    ])).toBe('Kept.');
    expect(writtenIntro([write([['A', 'pending']])])).toBeNull();
  });
});

describe('placeTaskCards', () => {
  it('gives each card the intro its own section wrote', () => {
    const messages = [
      user('first'),
      reply('One.', [write([['A', 'in_progress']], undefined, 'First plan.')]),
      user('second'),
      reply('Two.', [write([['B', 'in_progress']])]),
    ];
    const { pinned, open } = placeTaskCards(turnEntries(messages));
    expect([...pinned.values()].map((c) => c.intro)).toEqual(['First plan.']);
    expect(open?.intro).toBeNull();
  });

  it('pins a closed section card right above the user message that closed it', () => {
    const messages = [
      user('plan it'),
      reply('Planning.', [write([['A', 'in_progress'], ['B', 'pending']])]),
      reply('Half way.', [read(), write([['A', 'completed'], ['B', 'in_progress']])]),
      user('thanks'),
      reply('You are welcome.'),
    ];
    const entries = turnEntries(messages);
    const { pinned, open } = placeTaskCards(entries);
    // The card follows the last entry of the section: the entry just before
    // the user message "thanks".
    const userAt = entries.findIndex((e) => e.kind === 'message' && e.message.content === 'thanks');
    expect([...pinned.keys()]).toEqual([userAt - 1]);
    // It shows the list as the section left it.
    expect(pairs(pinned.get(userAt - 1)?.tasks)).toEqual([['A', 'completed'], ['B', 'in_progress']]);
    // The open section wrote no list: no live card.
    expect(open).toBeNull();
  });

  it('gives the open section its last list, and every closed section its own card', () => {
    const messages = [
      user('first'),
      reply('One.', [write([['A', 'in_progress']])]),
      user('second'),
      reply('Two.', [write([['A', 'completed'], ['B', 'in_progress']])]),
      user('third'),
      reply('Three.', [write([['A', 'completed'], ['B', 'completed']])]),
    ];
    const { pinned, open } = placeTaskCards(turnEntries(messages));
    expect([...pinned.values()].map((c) => taskProgress(c.tasks).done)).toEqual([0, 1]);
    expect(taskProgress(open!.tasks)).toMatchObject({ done: 2, total: 2 });
  });

  it('a section with no Tasks call adds no card', () => {
    const messages = [
      user('plan it'),
      reply('Planning.', [write([['A', 'completed']])]),
      user('unrelated question'),
      reply('An answer.', [read()]),
      user('another one'),
      reply('Another answer.'),
    ];
    const { pinned, open } = placeTaskCards(turnEntries(messages));
    expect(pinned.size).toBe(1);
    expect(open).toBeNull();
  });

  it('a row that is not a user message does not close the section', () => {
    const report: ChatMessage = { role: 'agent_report', content: 'report', timestamp: `r-${seq++}` };
    const messages = [
      user('plan it'),
      reply('Planning.', [write([['A', 'in_progress']])]),
      report,
      reply('Done.', [write([['A', 'completed']])]),
    ];
    const { pinned, open } = placeTaskCards(turnEntries(messages));
    expect(pinned.size).toBe(0);
    expect(pairs(open?.tasks)).toEqual([['A', 'completed']]);
  });

  it('keeps a section card when the model cleared the list at the end', () => {
    const messages = [
      user('plan it'),
      reply('All done.', [write([['A', 'completed']]), write([])]),
      user('next'),
    ];
    const entries = turnEntries(messages);
    const { pinned } = placeTaskCards(entries);
    expect(pairs(pinned.get(entries.length - 2)?.tasks)).toEqual([['A', 'completed']]);
  });
});
