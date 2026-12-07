import { create } from 'zustand';
import type { FileTreeEntry, EditorTab } from '@/types/workspace';
import { dialogConfirm, useUIStore } from './uiStore';
import { listDir } from '@/api/workspace';
import { workspaceFilePath } from '@/services/workspaceFiles';

/** The connected root a new tab belongs to (undefined with none). */
const currentRoot = (): string | undefined => useUIStore.getState().wsPath || undefined;

/** The tab shows a file of the connected root. A tab kept from another root
 *  holds a different file that happens to share the relative path. */
export const inConnectedRoot = (tab: EditorTab): boolean => tab.root === currentRoot();

const baseName = (path: string) => path.split('/').pop() || path;

/** The dirty state of a tab that holds `content` over the saved `original`.
 *  A clean tab has no diff to show, so it leaves the diff view. */
const dirtyAgainst = (content: string, original: string): Pick<EditorTab, 'isDirty' | 'diffMode'> =>
  content === original ? { isDirty: false, diffMode: false } : { isDirty: true };

let lastInstanceId = 0;
/** A new EditorTab.instanceId: one per opening of a tab. */
const newInstanceId = (): number => ++lastInstanceId;

/**
 * The opens of a file that are still wanted, per path. An open reads the file
 * before its tab exists, so its answer can come back after the user closed
 * the tab, opened the path again, or connected another folder. beginOpen
 * starts one; openIsCurrent says whether its answer may still open the tab.
 * A newer open of the path and a close of its tab both end it.
 */
export interface OpenTicket {
  path: string;
  root: string;
  epoch: number;
  seq: number;
}

const openSeq = new Map<string, number>();

const endOpens = (path: string): void => {
  openSeq.set(path, (openSeq.get(path) ?? 0) + 1);
};

export function beginOpen(path: string, root: string): OpenTicket {
  path = workspaceFilePath(path);
  endOpens(path);
  return { path, root, epoch: useUIStore.getState().wsEpoch, seq: openSeq.get(path)! };
}

export function openIsCurrent(ticket: OpenTicket): boolean {
  const ui = useUIStore.getState();
  return openSeq.get(ticket.path) === ticket.seq && ui.wsEpoch === ticket.epoch && ui.wsPath === ticket.root;
}

/**
 * Saves. Each save writes the text the tab held when it was asked for, to the
 * tab's own root. Saves to one file run one after another (saveQueues), so
 * the last save asked for is the last one on disk: an older write can never
 * land after a newer one. A tab takes a save's text as its saved text only
 * when no later save of the same opening is still running (saveRuns). Until
 * then the tab stays as it was, so a late answer can never mark text clean
 * that the next save is about to replace on disk.
 */
const saveKey = (root: string, path: string) => `${root}\u0000${path}`;
const saveQueues = new Map<string, { settled: Promise<void>; reread?: () => void }>();

/** A GET started during a write can see either side of it. Read after the
 *  last queued save instead, coalescing notices for the same file. */
export function readAfterSaves(root: string, path: string, read: () => void): void {
  const queue = saveQueues.get(saveKey(root, path));
  if (queue) queue.reread = read;
  else read();
}

const saveRuns = new Map<number, { pending: number; written?: string }>();

const latestReread = new Map<number, symbol>();

/** The returned function finishes this read and says whether its answer can
 *  be used. A newer read, edit or acknowledged save invalidates the token,
 *  even if the tab is clean and holds the same text again. */
export function beginReread(instanceId: number): () => boolean {
  const token = Symbol();
  latestReread.set(instanceId, token);
  return () => {
    if (latestReread.get(instanceId) !== token) return false;
    latestReread.delete(instanceId);
    return !saveRuns.has(instanceId);
  };
}

async function writeTabText(path: string, content: string, root: string): Promise<void> {
  const res = await fetch('/api/workspace/write', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path, content, root }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({ error: 'Save failed' }));
    throw new Error(err.error ?? 'Save failed');
  }
}

/** Run `write` after every earlier save of the same file has settled. */
function inSaveOrder(root: string, path: string, write: () => Promise<void>): Promise<void> {
  const key = saveKey(root, path);
  // With nothing ahead of it, the write starts at once.
  const ahead = saveQueues.get(key);
  const run = ahead ? ahead.settled.then(write) : write();
  const settled = run.then(
    () => undefined,
    () => undefined,
  );
  const queue = { settled, reread: ahead?.reread };
  saveQueues.set(key, queue);
  void settled.then(() => {
    if (saveQueues.get(key) !== queue) return;
    saveQueues.delete(key);
    queue.reread?.();
  });
  return run;
}

export interface WorkspaceState {
  fileTree: FileTreeEntry[];
  editorTabs: EditorTab[];
  activeTabPath: string | null;
  // Actions
  setFileTree: (entries: FileTreeEntry[]) => void;
  /**
   * Merge a fresh (one-level) root listing into the existing tree, preserving
   * the lazily-loaded `children` of directories that still exist. Used by the
   * workspace-refresh flow so an AI write / approval / rename does not clobber
   * expanded folders (which would then render open-but-empty). See `mergeTree`.
   */
  mergeFileTree: (entries: FileTreeEntry[]) => void;
  /**
   * Re-list the root and every folder whose children are loaded, or only
   * those among them that `changed` names (workspace-relative, '' for the
   * root; the backend's workspace_changed event). Fresh listings merge in,
   * so deeper loaded subtrees survive and a folder that vanished disappears
   * with its subtree. Each folder keeps only its newest listing when calls
   * overlap.
   */
  reloadDirs: (changed: string[] | null) => Promise<void>;
  openTab: (path: string, content: string, language: string, viewerType?: EditorTab['viewerType']) => void;
  openDiffTab: (leftPath: string, leftContent: string, rightPath: string, rightContent: string, language: string) => void;
  closeTab: (path: string) => void;
  /**
   * User-initiated close: if the tab has unsaved edits, prompt to discard
   * before closing; otherwise close immediately. Kept separate from the pure
   * `closeTab` action so programmatic mass-close (session switch, workspace
   * connect) can stay prompt-free — wiring the confirm into `closeTab` itself
   * would fire one prompt per tab during those loops. A tree action supplies
   * its connection epoch to close only the file in that workspace.
   */
  confirmCloseTab: (path: string, workspaceEpoch?: number) => Promise<void>;
  /**
   * On a workspace disconnect: close every tab with no unsaved edits. Dirty
   * tabs are kept (closing them would throw the edits away without asking);
   * each remembers its root, and saveTab refuses it until that root is
   * connected again.
   */
  closeCleanTabs: () => void;
  setActiveTab: (path: string) => void;
  markDirty: (path: string, content: string) => void;
  /** Show what an inline write left on disk in the tab, dirty against what
   *  the tab held before, and remember it as applied (EditorTab.appliedContent). */
  applyWrite: (path: string, content: string) => void;
  /** Save the tab's text to its root. Rejects with the reason when the save
   *  fails; see saveQueues for how overlapping saves are ordered. */
  saveTab: (path: string) => Promise<void>;
  /** The file on disk now holds `content`: the tab shows it, clean. A caller
   *  that read the file first checks the tab is still the opening it read
   *  for (EditorTab.instanceId). */
  refreshTabContent: (path: string, content: string) => void;
  setViewerType: (path: string, viewerType: EditorTab['viewerType']) => void;
  /** Switch a dirty tab between its editor and the diff of the saved text
   *  against the edited text (EditorTab.diffMode), and make it the active
   *  tab so the switch shows at once. The edits stay in the tab. */
  toggleDiffMode: (path: string) => void;
}

/** The listing path of the workspace root. */
const ROOT_DIR = '.';

/** A tree path as the backend's workspace_changed event names it. Listing
 *  the root ('.') prefixes every child path with "./" and the watcher does
 *  not, so without this no folder or tab below the root ever matched. */
export function eventPath(path: string): string {
  return path === ROOT_DIR ? '' : workspaceFilePath(path);
}

/** The newest reload request per folder, so a slower earlier listing of the
 *  same folder cannot overwrite a later one. */
const reloadSeq = new Map<string, number>();

export const useWorkspaceStore = create<WorkspaceState>()((set, get) => ({
  fileTree: [],
  editorTabs: [],
  activeTabPath: null,

  setFileTree: (entries: FileTreeEntry[]) => {
    set({ fileTree: sortFileTree(entries) });
  },

  mergeFileTree: (entries: FileTreeEntry[]) => {
    set((state) => ({ fileTree: sortFileTree(mergeTree(state.fileTree, entries)) }));
  },

  reloadDirs: async (changed: string[] | null) => {
    const named = changed === null ? null : new Set(changed);
    const targets = [ROOT_DIR, ...loadedDirs(get().fileTree)].filter(
      (dir) => named === null || named.has(eventPath(dir)),
    );
    await Promise.all(
      targets.map(async (dir) => {
        const seq = (reloadSeq.get(dir) ?? 0) + 1;
        reloadSeq.set(dir, seq);
        let entries: FileTreeEntry[];
        try {
          entries = await listDir(dir);
        } catch {
          return; // the folder is gone, or the API is away; its parent's listing tells
        }
        if (reloadSeq.get(dir) !== seq) return; // a newer listing of this folder won
        set((state) => ({
          fileTree: sortFileTree(
            dir === ROOT_DIR
              ? mergeTree(state.fileTree, entries)
              : mergeAt(state.fileTree, dir, entries),
          ),
        }));
      }),
    );
  },

  openTab: (path: string, content: string, language: string, viewerType?: EditorTab['viewerType']) => {
    path = workspaceFilePath(path);
    let { editorTabs } = get();
    const existing = editorTabs.find((tab) => tab.path === path);
    if (existing && inConnectedRoot(existing)) {
      set({ activeTabPath: path });
      return;
    }
    if (existing?.isDirty) {
      // Tabs are keyed by path, so the kept tab and this file cannot both be
      // open. Its edits are not thrown away to make room.
      useUIStore.getState().addToast({
        type: 'warning',
        message:
          `${baseName(path)} is open with unsaved edits from ${existing.root ?? 'no workspace'}. ` +
          'Reconnect that folder to save or discard them, then open this one.',
        duration: 6000,
      });
      set({ activeTabPath: path });
      return;
    }
    if (existing) {
      // A clean tab left from another root: this workspace's file replaces it.
      editorTabs = editorTabs.filter((tab) => tab !== existing);
    }
    const newTab: EditorTab = {
      path,
      instanceId: newInstanceId(),
      language,
      content,
      originalContent: content,
      isDirty: false,
      viewerType,
      root: currentRoot(),
    };
    set({
      editorTabs: [...editorTabs, newTab],
      activeTabPath: path,
    });
  },

  openDiffTab: (leftPath: string, leftContent: string, rightPath: string, rightContent: string, language: string) => {
    // Synthetic tab key: it is never a real file path, so every file
    // operation (read/save/reload) short-circuits on viewerType === 'diff'.
    leftPath = workspaceFilePath(leftPath);
    rightPath = workspaceFilePath(rightPath);
    const key = `${leftPath} ↔ ${rightPath}`;
    const { editorTabs } = get();
    if (editorTabs.some((tab) => tab.path === key)) {
      set({ activeTabPath: key });
      return;
    }
    const newTab: EditorTab = {
      path: key,
      instanceId: newInstanceId(),
      language,
      content: leftContent,
      originalContent: leftContent,
      isDirty: false,
      viewerType: 'diff',
      comparePath: rightPath,
      compareContent: rightContent,
      root: currentRoot(),
    };
    set({
      editorTabs: [...editorTabs, newTab],
      activeTabPath: key,
    });
  },

  closeTab: (path: string) => {
    path = workspaceFilePath(path);
    // An open of this path still reading the file must not bring it back.
    endOpens(path);
    const { editorTabs, activeTabPath } = get();
    const index = editorTabs.findIndex((tab) => tab.path === path);
    if (index === -1) return;

    const filtered = editorTabs.filter((tab) => tab.path !== path);
    let nextActiveTab = activeTabPath;

    if (activeTabPath === path) {
      if (filtered.length === 0) {
        nextActiveTab = null;
      } else if (index < filtered.length) {
        // Activate the tab that took the closed tab's position
        nextActiveTab = filtered[index].path;
      } else {
        // Closed the last tab — activate the new last tab
        nextActiveTab = filtered[filtered.length - 1].path;
      }
    }

    set({
      editorTabs: filtered,
      activeTabPath: nextActiveTab,
    });
  },

  confirmCloseTab: async (path: string, workspaceEpoch?: number) => {
    const sameWorkspace = () => workspaceEpoch === undefined || useUIStore.getState().wsEpoch === workspaceEpoch;
    if (!sameWorkspace()) return;
    path = workspaceFilePath(path);
    const { editorTabs, closeTab } = get();
    const tab = editorTabs.find((t) => t.path === path);
    if (workspaceEpoch !== undefined && tab && !inConnectedRoot(tab)) {
      endOpens(path); // cancel the current root's pending open, not the other root's tab
      return;
    }
    if (tab?.isDirty) {
      const basename = path.split('/').pop() || path;
      const ok = await dialogConfirm({
        title: 'Discard unsaved changes?',
        message: `${basename} has unsaved changes. Close without saving?`,
        danger: true,
        confirmText: 'Discard',
      });
      if (ok !== true || !sameWorkspace()) return;
      // The prompt was for this opening, not a replacement at the same path.
      if (!get().editorTabs.some((t) => t.instanceId === tab.instanceId)) return;
    }
    closeTab(path);
  },

  closeCleanTabs: () => {
    const { editorTabs, activeTabPath } = get();
    const kept = editorTabs.filter((tab) => tab.isDirty);
    if (kept.length === editorTabs.length) return;
    set({
      editorTabs: kept,
      activeTabPath: kept.some((tab) => tab.path === activeTabPath)
        ? activeTabPath
        : (kept[kept.length - 1]?.path ?? null),
    });
  },

  setActiveTab: (path: string) => {
    path = workspaceFilePath(path);
    const { editorTabs } = get();
    const exists = editorTabs.some((tab) => tab.path === path);
    if (exists) {
      set({ activeTabPath: path });
    }
  },

  markDirty: (path: string, content: string) => {
    path = workspaceFilePath(path);
    set((state) => ({
      editorTabs: state.editorTabs.map((tab) => {
        if (tab.path !== path) return tab;
        latestReread.delete(tab.instanceId);
        return { ...tab, content, isDirty: true };
      }),
    }));
  },

  applyWrite: (path: string, content: string) => {
    path = workspaceFilePath(path);
    set((state) => ({
      editorTabs: state.editorTabs.map((tab) =>
        tab.path === path
          ? { ...tab, content, appliedContent: content, ...dirtyAgainst(content, tab.originalContent) }
          : tab,
      ),
    }));
  },

  saveTab: async (path: string) => {
    path = workspaceFilePath(path);
    const tab = get().editorTabs.find((t) => t.path === path);
    if (!tab) return;
    const connected = useUIStore.getState().wsPath;
    const name = path.split('/').pop() || path;
    if (!tab.root) {
      throw new Error(`${name} was not opened in a workspace; nothing was written.`);
    }
    if (tab.root !== connected) {
      throw new Error(
        `${name} belongs to ${tab.root}, which is not the connected workspace. ` +
          'Reconnect that folder to save it; nothing was written.',
      );
    }
    const { instanceId, root } = tab;
    // The text this request writes. The answer acknowledges this snapshot
    // only: what the user types while the request is in flight is not on disk.
    const submitted = tab.content;
    const runs = saveRuns.get(instanceId) ?? { pending: 0 };
    runs.pending += 1;
    saveRuns.set(instanceId, runs);
    try {
      await inSaveOrder(root, path, () => writeTabText(path, submitted, root));
      runs.written = submitted;
    } finally {
      runs.pending -= 1;
      if (runs.pending === 0) {
        saveRuns.delete(instanceId);
        const written = runs.written;
        if (written !== undefined) {
          latestReread.delete(instanceId);
          set((state) => ({
            editorTabs: state.editorTabs.map((t) =>
              // The opening that sent the saves: one of the same path opened
              // since is a different tab, whatever its root.
              t.instanceId === instanceId
                ? { ...t, originalContent: written, ...dirtyAgainst(t.content, written) }
                : t,
            ),
          }));
        }
      }
    }
  },

  refreshTabContent: (path: string, content: string) => {
    path = workspaceFilePath(path);
    set((state) => ({
      editorTabs: state.editorTabs.map((tab) =>
        tab.path === path
          ? { ...tab, content, originalContent: content, isDirty: false, diffMode: false }
          : tab,
      ),
    }));
  },

  setViewerType: (path: string, viewerType: EditorTab['viewerType']) => {
    path = workspaceFilePath(path);
    set((state) => ({
      editorTabs: state.editorTabs.map((tab) =>
        tab.path === path ? { ...tab, viewerType } : tab,
      ),
    }));
  },

  toggleDiffMode: (path: string) => {
    path = workspaceFilePath(path);
    set((state) => {
      if (!state.editorTabs.some((tab) => tab.path === path)) return state;
      return {
        activeTabPath: path,
        editorTabs: state.editorTabs.map((tab) =>
          tab.path === path ? { ...tab, diffMode: !tab.diffMode } : tab,
        ),
      };
    });
  },
}));

/**
 * Merge a fresh directory listing into an existing tree, preserving the
 * lazily-loaded `children` of directories that still exist (matched by path).
 *
 * The workspace API's `listDir` returns only one level, so a fresh directory
 * node carries NO `children`. Replacing the tree with such a listing would drop
 * every subtree the user expanded, leaving those folders rendered open-but-empty
 * (their `expanded` flag lives locally in FileTreeNode, not in the tree). This
 * merge keeps each surviving directory's previously loaded subtree instead.
 *
 * Rules (pure, order-independent — the caller re-sorts):
 *  - directory that still exists: keep the previous node (its loaded children
 *    and object identity survive); if the fresh node itself carries children
 *    (a deeper listing), recurse into them.
 *  - file that still exists: keep the previous node (identity preserved).
 *  - path that changed type (file<->directory): take the fresh node verbatim,
 *    so no stale children carry over.
 *  - new path: added as-is (directories start without children, lazy-loaded).
 *  - path absent from the fresh listing: dropped (not mapped).
 */
export function mergeTree(
  oldNodes: FileTreeEntry[],
  freshNodes: FileTreeEntry[],
): FileTreeEntry[] {
  const oldByPath = new Map(oldNodes.map((n) => [n.path, n]));
  return freshNodes.map((fresh) => {
    const prev = oldByPath.get(fresh.path);
    if (!prev || prev.type !== fresh.type) return fresh;
    if (fresh.type === 'directory' && fresh.children) {
      // Fresh node carries a deeper listing — merge it into prev's children.
      return { ...prev, children: mergeTree(prev.children ?? [], fresh.children) };
    }
    // Directory with no fresh children (one-level listing) or unchanged file:
    // keep the previous node so its subtree and identity are preserved.
    return prev;
  });
}

/** The folders whose children are loaded (expanded at some point), by path,
 *  parents before their children. The root is not a node and is not listed. */
export function loadedDirs(tree: FileTreeEntry[]): string[] {
  const out: string[] = [];
  const walk = (nodes: FileTreeEntry[]) => {
    for (const node of nodes) {
      if (node.type === 'directory' && node.children) {
        out.push(node.path);
        walk(node.children);
      }
    }
  };
  walk(tree);
  return out;
}

/** The tree with the folder at `dirPath` given the fresh listing `entries`,
 *  merged (see `mergeTree`) so loaded subtrees under it survive. Unchanged
 *  when no such folder is in the tree any more. */
function mergeAt(
  tree: FileTreeEntry[],
  dirPath: string,
  entries: FileTreeEntry[],
): FileTreeEntry[] {
  return tree.map((node) => {
    if (node.type !== 'directory') return node;
    if (node.path === dirPath) return { ...node, children: mergeTree(node.children ?? [], entries) };
    if (node.children && dirPath.startsWith(node.path + '/')) {
      return { ...node, children: mergeAt(node.children, dirPath, entries) };
    }
    return node;
  });
}

/** Sort entries: directories first, then alphabetically by name (case-insensitive). Recursive. */
function sortFileTree(entries: FileTreeEntry[]): FileTreeEntry[] {
  return [...entries]
    .sort((a, b) => {
      if (a.type !== b.type) return a.type === 'directory' ? -1 : 1;
      return a.name.localeCompare(b.name, undefined, { sensitivity: 'base' });
    })
    .map((entry) =>
      entry.children ? { ...entry, children: sortFileTree(entry.children) } : entry,
    );
}
