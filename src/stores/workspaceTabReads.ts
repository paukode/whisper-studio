/**
 * Reads of workspace files for the editor tabs: open a file in a tab, and
 * re-read open tabs after their files changed on disk.
 *
 * Each read names the root it is for, and the server answers only while that
 * root is connected (409 with no data otherwise). So the bytes of one folder
 * never reach a tab of another, even when a connect lands while the read is
 * in flight. On top of that, each answer is bound to what asked for it:
 *  - an open, to its OpenTicket: a close of the tab, a newer open of the path
 *    or a workspace change ends it, and its answer opens nothing;
 *  - a re-read, to the tab opening (EditorTab.instanceId) and to the newest
 *    re-read of that opening: a tab closed and opened again at the same path,
 *    or an older re-read answering late, is left alone.
 */
import { readWorkspaceFile, type BinaryFileInfo } from '@/api/workspace';
import { CSV_EXTS, MARKDOWN_EXTS, getExtension } from '@/services/workspaceFiles';
import type { EditorTab } from '@/types/workspace';
import { getLangForPath } from '@/utils/languageDetection';
import { useUIStore } from './uiStore';
import { beginOpen, eventPath, inConnectedRoot, openIsCurrent, useWorkspaceStore } from './workspaceStore';

/** The viewer a text file opens in (undefined: the Monaco editor). */
function textViewerFor(path: string): EditorTab['viewerType'] {
  const ext = getExtension(path);
  if (CSV_EXTS.has(ext)) return 'csv';
  if (ext === '.ipynb') return 'notebook';
  if (MARKDOWN_EXTS.has(ext)) return 'markdown';
  return undefined;
}

/** Open a workspace file in an editor tab, in the viewer its type needs. */
export async function openFileTab(path: string): Promise<void> {
  const { openTab, editorTabs } = useWorkspaceStore.getState();
  // Already open. A tab of the same path kept from another root is a
  // different file: openTab replaces it, or keeps it when it holds unsaved
  // edits and says why.
  const existing = editorTabs.find((t) => t.path === path);
  if (existing && (inConnectedRoot(existing) || existing.isDirty)) {
    openTab(path, existing.content, existing.language);
    return;
  }
  const root = useUIStore.getState().wsPath;
  if (!root) return;

  const ticket = beginOpen(path, root);
  let data;
  try {
    data = await readWorkspaceFile(path, root);
  } catch {
    if (!openIsCurrent(ticket)) return;
    useUIStore.getState().addToast({ type: 'error', message: `Failed to open ${path.split('/').pop()}` });
    return;
  }
  if (!openIsCurrent(ticket)) return;

  if ('binary' in data && data.binary) {
    const info = data as BinaryFileInfo;
    switch (info.type) {
      case 'image':
      case 'pdf':
      case 'spreadsheet':
      case 'word':
        openTab(path, '', 'plaintext', info.type);
        return;
      default:
        openTab(path, `(Binary file, ${info.size} bytes)`, 'plaintext', 'binary');
        return;
    }
  }
  const content = 'content' in data ? data.content : '';
  openTab(path, content, getLangForPath(path), textViewerFor(path));
}

/** The tab viewers that hold no text of the file (they fetch their own
 *  bytes), and the synthetic comparison tab. */
const NO_TEXT_VIEWERS = new Set<EditorTab['viewerType']>(['image', 'pdf', 'binary', 'diff']);

/** The newest re-read per tab opening. */
const rereadSeq = new Map<number, number>();

/**
 * Re-read open tabs after workspace files changed (AI writes, approvals, the
 * watcher). `files` names the files whose content changed (workspace-relative,
 * as the watcher names them); null re-reads every tab. `root` is the folder
 * the change notice is about (the watcher's frame names it): a notice about a
 * folder that is no longer connected re-reads nothing. A tab with unsaved
 * edits is left alone.
 */
export function rereadOpenTabs(files: string[] | null | undefined, root?: string | null): void {
  const connected = useUIStore.getState().wsPath;
  if (!connected) return;
  if (root != null && root !== connected) return;
  const named = files == null ? null : new Set(files);
  for (const tab of useWorkspaceStore.getState().editorTabs) {
    if (named && !named.has(eventPath(tab.path))) continue;
    if (tab.isDirty) continue;
    // A tab kept from another root is not this workspace's file of that path.
    if (tab.root !== connected) continue;
    if (NO_TEXT_VIEWERS.has(tab.viewerType)) continue;
    if (tab.instanceId === undefined) continue;
    void rereadTab(tab.path, tab.instanceId, connected);
  }
}

async function rereadTab(path: string, instanceId: number, root: string): Promise<void> {
  const seq = (rereadSeq.get(instanceId) ?? 0) + 1;
  rereadSeq.set(instanceId, seq);
  const newest = () => rereadSeq.get(instanceId) === seq;
  let data;
  try {
    data = await readWorkspaceFile(path, root);
  } catch {
    // The file is gone, or its folder is no longer connected.
    if (newest()) rereadSeq.delete(instanceId);
    return;
  }
  // A newer re-read of this tab answers for it.
  if (!newest()) return;
  rereadSeq.delete(instanceId);
  if (!('content' in data) || typeof data.content !== 'string') return;
  const store = useWorkspaceStore.getState();
  const current = store.editorTabs.find((t) => t.instanceId === instanceId);
  if (!current || current.isDirty || current.originalContent === data.content) return;
  store.refreshTabContent(current.path, data.content);
}
