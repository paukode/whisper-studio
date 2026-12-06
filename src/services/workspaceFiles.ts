/**
 * Reads of workspace files for the editor tabs: open a file, and re-read the
 * open tabs after the files changed on disk.
 *
 * A read names only a workspace-relative path, and the server resolves it in
 * the folder that is connected when the request reaches it. The answer
 * therefore belongs to the workspace generation the read started in
 * (uiStore.wsEpoch, which each connect and disconnect moves on). An answer
 * that comes back in a later generation is dropped: the same relative path is
 * a different file there, and a tab that showed it under the new root would
 * let a save write one folder's text into the other folder's file.
 */
import { queryFile, type BinaryFileInfo } from '@/api/workspace';
import { useUIStore } from '@/stores/uiStore';
import { eventPath, inConnectedRoot, useWorkspaceStore } from '@/stores/workspaceStore';
import type { EditorTab } from '@/types/workspace';
import { getLangForPath } from '@/utils/languageDetection';

/** Extensions handled as CSV/TSV table view */
export const CSV_EXTS = new Set(['.csv', '.tsv']);

/** Extensions handled as notebook */
const NOTEBOOK_EXTS = new Set(['.ipynb']);

/** Extensions handled as markdown preview */
export const MARKDOWN_EXTS = new Set(['.md', '.mdx']);

export function getExtension(path: string): string {
  const name = (path.split('/').pop() ?? '').toLowerCase();
  const dotIdx = name.lastIndexOf('.');
  return dotIdx === -1 ? '' : name.slice(dotIdx);
}

/** The viewer a text file opens in (undefined: the Monaco editor). */
function textViewerFor(path: string): EditorTab['viewerType'] {
  const ext = getExtension(path);
  if (CSV_EXTS.has(ext)) return 'csv';
  if (NOTEBOOK_EXTS.has(ext)) return 'notebook';
  if (MARKDOWN_EXTS.has(ext)) return 'markdown';
  return undefined;
}

const workspaceGeneration = (): number => useUIStore.getState().wsEpoch;

/**
 * Open a workspace file in an editor tab:
 * 1. Query backend for file metadata (binary detection)
 * 2. Route to appropriate viewer based on type
 */
export async function openWorkspaceFile(path: string): Promise<void> {
  const { openTab } = useWorkspaceStore.getState();
  // Check if already open. A tab of the same path kept from another root
  // is a different file: openTab replaces it, or keeps it when it holds
  // unsaved edits and says why.
  const existing = useWorkspaceStore.getState().editorTabs.find((t) => t.path === path);
  if (existing && (inConnectedRoot(existing) || existing.isDirty)) {
    openTab(path, existing.content, existing.language);
    return;
  }

  const generation = workspaceGeneration();
  try {
    const data = await queryFile(path);
    // The workspace changed while the read was in flight: this answer is not
    // a file of the folder connected now.
    if (workspaceGeneration() !== generation) return;

    // Binary file: route by type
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
          // Generic binary: show info message
          openTab(path, `(Binary file, ${info.size} bytes)`, 'plaintext', 'binary');
          return;
      }
    }

    // Text file: a special viewer, else the Monaco editor
    const content = 'content' in data ? (data.content as string) : '';
    openTab(path, content, getLangForPath(path), textViewerFor(path));
  } catch {
    if (workspaceGeneration() !== generation) return;
    useUIStore.getState().addToast({ type: 'error', message: `Failed to open ${path.split('/').pop()}` });
  }
}

/** The tab viewers that hold no text of the file (they fetch their own
 *  bytes), and the synthetic comparison tab. */
const NO_TEXT_VIEWERS = new Set<EditorTab['viewerType']>(['image', 'pdf', 'binary', 'diff']);

/**
 * Re-read the open tabs after workspace files changed (AI writes, approvals,
 * the watcher). `files` names the files whose content changed
 * (workspace-relative, as the watcher names them); null re-reads every tab
 * (the header button, an AI write). A tab with unsaved edits is left alone.
 */
export function refreshOpenTabs(files: string[] | null | undefined): void {
  const named = files == null ? null : new Set(files);
  const generation = workspaceGeneration();
  for (const tab of useWorkspaceStore.getState().editorTabs) {
    if (named && !named.has(eventPath(tab.path))) continue;
    if (tab.isDirty) continue; // Don't overwrite user edits
    // A tab kept from another root is not this workspace's file of that path.
    if (!inConnectedRoot(tab)) continue;
    if (NO_TEXT_VIEWERS.has(tab.viewerType)) continue;
    queryFile(tab.path)
      .then((data) => {
        if (!('content' in data) || typeof data.content !== 'string') return;
        // The answer is for the workspace the read started in, and for the
        // tab that asked: a tab of this path opened since under another root
        // is a different file.
        if (workspaceGeneration() !== generation) return;
        const store = useWorkspaceStore.getState();
        const current = store.editorTabs.find((t) => t.path === tab.path);
        if (!current || current.root !== tab.root || current.isDirty) return;
        // Only update if content actually changed
        if (current.originalContent !== data.content) {
          store.refreshTabContent(tab.path, data.content);
        }
      })
      .catch(() => {
        /* file may have been deleted */
      });
  }
}
