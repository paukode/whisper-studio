import { describe, expect, it } from 'vitest';
import {
  arrangeSessions,
  folderGroupKey,
  folderKey,
  keysAbove,
  sectionKey,
  sessionTime,
  type PaneEntry,
  type PaneSection,
  type SortableSession,
  type SortPrefs,
} from './sessionSort';

// Fixed reference "now": Wednesday 2026-06-17, 15:00 local time.
const NOW = new Date(2026, 5, 17, 15, 0, 0);
const daysAgo = (n: number, hour = 9) => new Date(2026, 5, 17 - n, hour, 30, 0).toISOString();

interface Row extends SortableSession {
  chatCount: number;
}

/** A session made ``created`` days ago whose last message was ``last`` days
 *  ago (null: no message). */
function row(
  id: string,
  { title = id, folder = '', created = 10, last = null as number | null, pinned = false, archived = false } = {},
): Row {
  return {
    id,
    title,
    date: daysAgo(0, 14),
    workspacePath: folder,
    pinned,
    archived,
    createdAt: daysAgo(created),
    lastMessageAt: last === null ? '' : daysAgo(last),
    chatCount: last === null ? 0 : 2,
  };
}

const prefs = (over: Partial<SortPrefs> = {}): SortPrefs => ({
  key: 'lastMessage', direction: 'desc', groupByDate: false, ...over,
});

function arrange(rows: Row[], p: Partial<SortPrefs> = {}, pinnedFolders: string[] = [], hidden: string[] = []) {
  return arrangeSessions(rows, {
    hidden: new Set(hidden),
    pinnedFolders: new Set(pinnedFolders),
    prefs: prefs(p),
    now: NOW,
  });
}

/** A section's entries as ids: a session by id, a folder as "dir:<name>". */
const names = (section: PaneSection<Row>) =>
  section.entries.map((e: PaneEntry<Row>) => (e.kind === 'session' ? e.session.id : `dir:${e.folder.name}`));
const flat = (sections: PaneSection<Row>[]) => sections.flatMap(names);
const folderOf = (sections: PaneSection<Row>[], name: string) => {
  for (const s of sections) {
    for (const e of s.entries) if (e.kind === 'folder' && e.folder.name === name) return e.folder;
  }
  throw new Error(`no folder ${name}`);
};
const folderRows = (sections: PaneSection<Row>[], name: string) =>
  folderOf(sections, name).groups.map((g) => [g.label, g.rows.map((r) => r.id)]);

describe('sessionTime', () => {
  it('uses the last message, or when the session was made when it has none', () => {
    const quiet = row('q', { created: 3 });
    expect(sessionTime(quiet, 'lastMessage')).toBe(new Date(daysAgo(3)).getTime());
    const talked = row('t', { created: 9, last: 1 });
    expect(sessionTime(talked, 'lastMessage')).toBe(new Date(daysAgo(1)).getTime());
    expect(sessionTime(talked, 'created')).toBe(new Date(daysAgo(9)).getTime());
  });
});

describe('arrangeSessions order', () => {
  const rows = [
    row('banana', { created: 1, last: 5 }),
    row('apple', { created: 9, last: 0 }),
    row('cherry', { created: 4 }), // no message: Last message sorts it by Created (4 days)
  ];

  it('Last message, Newest first and Oldest first', () => {
    expect(flat(arrange(rows))).toEqual(['apple', 'cherry', 'banana']);
    expect(flat(arrange(rows, { direction: 'asc' }))).toEqual(['banana', 'cherry', 'apple']);
  });

  it('Created, Newest first and Oldest first', () => {
    expect(flat(arrange(rows, { key: 'created' }))).toEqual(['banana', 'cherry', 'apple']);
    expect(flat(arrange(rows, { key: 'created', direction: 'asc' }))).toEqual(['apple', 'cherry', 'banana']);
  });

  it('Name, A to Z and Z to A, by the title as the row shows it', () => {
    const titled = [...rows, row('d', { title: '# Date plan' })];
    expect(flat(arrange(titled, { key: 'name', direction: 'asc' }))).toEqual(['apple', 'banana', 'cherry', 'd']);
    expect(flat(arrange(titled, { key: 'name', direction: 'desc' }))).toEqual(['d', 'cherry', 'banana', 'apple']);
  });

  it('mixes folders with sessions that have no folder in one list', () => {
    const mixed = [
      row('loose-new', { last: 0 }),
      row('loose-old', { last: 20 }),
      row('in-a', { folder: '/p/alpha', last: 3 }),
      row('in-b', { folder: '/p/beta', last: 30 }),
    ];
    const sections = arrange(mixed);
    expect(sections).toHaveLength(1);
    expect(flat(sections)).toEqual(['loose-new', 'dir:alpha', 'loose-old', 'dir:beta']);
    expect(flat(arrange(mixed, { key: 'name', direction: 'asc' }))).toEqual(['dir:alpha', 'dir:beta', 'loose-new', 'loose-old']);
  });

  it("gives a folder the newest of its dates for Newest first and the oldest for Oldest first", () => {
    const mixed = [
      row('x1', { folder: '/p/x', last: 1, created: 2 }),
      row('x2', { folder: '/p/x', last: 8, created: 9 }),
      row('loose', { last: 4, created: 5 }),
    ];
    // Newest first: x is 1 day (its newest), before loose at 4.
    expect(flat(arrange(mixed))).toEqual(['dir:x', 'loose']);
    // Oldest first: x is 8 days (its oldest), before loose at 4.
    expect(flat(arrange(mixed, { direction: 'asc' }))).toEqual(['dir:x', 'loose']);
    expect(flat(arrange(mixed, { key: 'created', direction: 'asc' }))).toEqual(['dir:x', 'loose']);
    const later = [row('x1', { folder: '/p/x', last: 6 }), row('x2', { folder: '/p/x', last: 2 }), row('loose', { last: 4 })];
    expect(flat(arrange(later, { direction: 'asc' }))).toEqual(['dir:x', 'loose']);
    expect(flat(arrange(later, { direction: 'desc' }))).toEqual(['dir:x', 'loose']);
    const between = [row('x1', { folder: '/p/x', last: 6 }), row('x2', { folder: '/p/x', last: 2 }), row('loose', { last: 1 })];
    expect(flat(arrange(between, { direction: 'desc' }))).toEqual(['loose', 'dir:x']);
    expect(flat(arrange(between, { direction: 'asc' }))).toEqual(['dir:x', 'loose']);
  });

  it('sorts the sessions inside a folder by the same sort', () => {
    const inside = [
      row('b', { folder: '/p/x', last: 2, created: 3 }),
      row('a', { folder: '/p/x', last: 5, created: 1 }),
      row('c', { folder: '/p/x', last: 0, created: 7 }),
    ];
    expect(folderRows(arrange(inside), 'x')).toEqual([[null, ['c', 'b', 'a']]]);
    expect(folderRows(arrange(inside, { key: 'created' }), 'x')).toEqual([[null, ['a', 'b', 'c']]]);
    expect(folderRows(arrange(inside, { key: 'name', direction: 'desc' }), 'x')).toEqual([[null, ['c', 'b', 'a']]]);
  });

  it('leaves out the folders removed from the list', () => {
    const sections = arrange([row('a', { folder: '/p/x' }), row('b')], {}, [], ['/p/x']);
    expect(flat(sections)).toEqual(['b']);
  });
});

describe('arrangeSessions pins and archive', () => {
  const rows = [
    row('loose', { last: 0 }),
    row('pinned-old', { last: 40, pinned: true }),
    row('in-pinned', { folder: '/p/pinned', last: 50 }),
    row('in-plain', { folder: '/p/plain', last: 1 }),
    row('pin-in-plain', { folder: '/p/plain', last: 30, pinned: true }),
    row('gone', { last: 0, archived: true }),
  ];

  it('puts pinned sessions and pinned folders first, sorted among themselves', () => {
    const sections = arrange(rows, {}, ['/p/pinned']);
    expect(sections.map(names)).toEqual([
      ['pinned-old', 'dir:pinned'],
      ['loose', 'dir:plain'],
      ['gone'],
    ]);
    expect(sections.every((s) => s.label === null)).toBe(true);
    expect(folderOf(sections, 'pinned').pinned).toBe(true);
    expect(folderOf(sections, 'plain').pinned).toBe(false);
  });

  it('puts a pinned session at the top of its folder, and the folder stays where its own pin puts it', () => {
    const sections = arrange(rows, {}, ['/p/pinned']);
    expect(folderRows(sections, 'plain')).toEqual([[null, ['pin-in-plain', 'in-plain']]]);
    expect(names(sections[1])).toContain('dir:plain');
  });

  it('keeps archived sessions last: in their own group in a folder, at the end of the list', () => {
    const sections = arrange([...rows, row('old-in-plain', { folder: '/p/plain', last: 0, archived: true })]);
    expect(folderRows(sections, 'plain')).toEqual([
      [null, ['pin-in-plain', 'in-plain']],
      ['Archived', ['old-in-plain']],
    ]);
    expect(folderOf(sections, 'plain').count).toBe(2);
    expect(names(sections[sections.length - 1])).toEqual(['gone']);
  });
});

describe('arrangeSessions folder key with archived sessions', () => {
  const rows = [
    row('live', { folder: '/p/x', last: 9 }),
    row('old-archived', { folder: '/p/x', last: 1, archived: true }),
    row('loose', { last: 5 }),
  ];

  it('counts every session of the folder, archived ones too', () => {
    expect(flat(arrange(rows))).toEqual(['dir:x', 'loose']);
    expect(flat(arrange(rows, { direction: 'asc' }))).toEqual(['dir:x', 'loose']);
    const grouped = arrange(rows, { groupByDate: true });
    expect(grouped.map((s) => [s.label, names(s)])).toEqual([
      ['Yesterday', ['dir:x']],
      ['Last week', ['loose']],
    ]);
  });
});

describe('arrangeSessions group by date', () => {
  const rows = [
    row('today', { last: 0, created: 40 }),
    row('yesterday', { last: 1, created: 2 }),
    row('older', { last: 60, created: 0 }),
    row('in-x', { folder: '/p/x', last: 1, created: 20 }),
  ];

  it('off: no date groups anywhere', () => {
    const sections = arrange(rows);
    expect(sections.map((s) => s.label)).toEqual([null]);
    expect(folderOf(sections, 'x').groups.map((g) => g.label)).toEqual([null]);
  });

  it('on: date groups by Last message at the top level and inside folders', () => {
    const sections = arrange([...rows, row('pin', { last: 3, pinned: true })], { groupByDate: true });
    expect(sections.map((s) => [s.label, names(s)])).toEqual([
      ['Pinned', ['pin']],
      ['Today', ['today']],
      // Same time: the name decides.
      ['Yesterday', ['dir:x', 'yesterday']],
      ['Older', ['older']],
    ]);
    expect(folderRows(sections, 'x')).toEqual([['Yesterday', ['in-x']]]);
  });

  it('on: Created groups by when the session was made, oldest group first for Oldest first', () => {
    const sections = arrange(rows, { key: 'created', direction: 'asc', groupByDate: true });
    expect(sections.map((s) => [s.label, names(s)])).toEqual([
      ['Older', ['today']],
      ['Last month', ['dir:x']],
      ['Last week', ['yesterday']],
      ['Today', ['older']],
    ]);
  });

  it('on with Name: groups by Last message, A to Z (or Z to A) inside each group', () => {
    const named = [
      row('b-today', { last: 0 }),
      row('a-today', { last: 0, created: 1 }),
      row('c-week', { last: 4 }),
    ];
    const az = arrange(named, { key: 'name', direction: 'asc', groupByDate: true });
    expect(az.map((s) => [s.label, names(s)])).toEqual([
      ['Today', ['a-today', 'b-today']],
      ['Last week', ['c-week']],
    ]);
    const za = arrange(named, { key: 'name', direction: 'desc', groupByDate: true });
    expect(za.map((s) => [s.label, names(s)])).toEqual([
      ['Today', ['b-today', 'a-today']],
      ['Last week', ['c-week']],
    ]);
  });

  it('on: a folder keeps Pinned, its date groups and Archived', () => {
    const inside = [
      row('p', { folder: '/p/x', last: 9, pinned: true }),
      row('t', { folder: '/p/x', last: 0 }),
      row('a', { folder: '/p/x', last: 0, archived: true }),
    ];
    expect(folderRows(arrange(inside, { groupByDate: true }), 'x')).toEqual([
      ['Pinned', ['p']],
      ['Today', ['t']],
      ['Archived', ['a']],
    ]);
  });
});

describe('keysAbove', () => {
  it('names the headers that can hide a session', () => {
    const rows = [row('loose', { last: 0 }), row('in-x', { folder: '/p/x', last: 0, archived: true })];
    const grouped = arrange(rows, { groupByDate: true });
    expect(keysAbove(grouped, 'loose')).toEqual([{ key: sectionKey('Today'), collapsedByDefault: false }]);
    expect(keysAbove(grouped, 'in-x')).toEqual([
      { key: sectionKey('Today'), collapsedByDefault: false },
      { key: folderKey('/p/x'), collapsedByDefault: false },
      { key: folderGroupKey('/p/x', 'Archived'), collapsedByDefault: true },
    ]);
    expect(keysAbove(arrange(rows), 'loose')).toEqual([]);
    expect(keysAbove(arrange(rows), 'missing')).toEqual([]);
  });
});
