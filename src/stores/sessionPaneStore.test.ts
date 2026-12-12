import { beforeEach, describe, expect, it } from 'vitest';
import { DEFAULT_DIRECTIONS, sortPrefsOf, useSessionPaneStore } from './sessionPaneStore';

const KEY = 'whisper-session-pane';

function reset() {
  localStorage.clear();
  useSessionPaneStore.setState({
    sortKey: 'lastMessage',
    directions: { ...DEFAULT_DIRECTIONS },
    groupByDate: false,
    pinnedFolders: [],
  });
}

/** What a restart reads back: the store rebuilt from localStorage. */
async function restart() {
  const saved = localStorage.getItem(KEY);
  useSessionPaneStore.setState({
    sortKey: 'lastMessage',
    directions: { ...DEFAULT_DIRECTIONS },
    groupByDate: false,
    pinnedFolders: [],
  });
  if (saved !== null) localStorage.setItem(KEY, saved);
  await useSessionPaneStore.persist.rehydrate();
  return useSessionPaneStore.getState();
}

describe('sessionPaneStore', () => {
  beforeEach(reset);

  it('defaults to Last message, Newest first, no date groups', () => {
    expect(sortPrefsOf(useSessionPaneStore.getState())).toEqual({
      key: 'lastMessage', direction: 'desc', groupByDate: false,
    });
    expect(DEFAULT_DIRECTIONS).toEqual({ lastMessage: 'desc', created: 'desc', name: 'asc' });
  });

  it('remembers a direction for each sort key', () => {
    const s = useSessionPaneStore.getState();
    s.setDirection('lastMessage', 'asc');
    s.setSortKey('name');
    expect(sortPrefsOf(useSessionPaneStore.getState()).direction).toBe('asc');
    useSessionPaneStore.getState().setDirection('name', 'desc');
    useSessionPaneStore.getState().setSortKey('lastMessage');
    expect(sortPrefsOf(useSessionPaneStore.getState()).direction).toBe('asc');
    useSessionPaneStore.getState().setSortKey('name');
    expect(sortPrefsOf(useSessionPaneStore.getState()).direction).toBe('desc');
  });

  it('keeps the sort, the directions, Group by date and the folder pins across a restart', async () => {
    const s = useSessionPaneStore.getState();
    s.setSortKey('created');
    s.setDirection('created', 'asc');
    s.setDirection('name', 'desc');
    s.setGroupByDate(true);
    s.setFolderPinned('/p/alpha', true);
    s.setFolderPinned('/p/beta', true);
    s.setFolderPinned('/p/alpha', false);

    const back = await restart();
    expect(back.sortKey).toBe('created');
    expect(back.directions).toEqual({ lastMessage: 'desc', created: 'asc', name: 'desc' });
    expect(back.groupByDate).toBe(true);
    expect(back.pinnedFolders).toEqual(['/p/beta']);
  });

  it('pins a folder once', () => {
    useSessionPaneStore.getState().setFolderPinned('/p/a', true);
    useSessionPaneStore.getState().setFolderPinned('/p/a', true);
    expect(useSessionPaneStore.getState().pinnedFolders).toEqual(['/p/a']);
  });

  it('ignores stored values it does not know', async () => {
    localStorage.setItem(KEY, JSON.stringify({
      state: { sortKey: 'size', directions: { name: 'up', created: 'asc' }, groupByDate: 'yes', pinnedFolders: ['/p/a', 3, ''] },
      version: 0,
    }));
    await useSessionPaneStore.persist.rehydrate();
    const s = useSessionPaneStore.getState();
    expect(s.sortKey).toBe('lastMessage');
    expect(s.directions).toEqual({ lastMessage: 'desc', created: 'asc', name: 'asc' });
    expect(s.groupByDate).toBe(false);
    expect(s.pinnedFolders).toEqual(['/p/a']);
  });
});
