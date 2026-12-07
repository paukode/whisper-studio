/**
 * How a workspace file opens in an editor tab: the viewer for its extension.
 * The reads themselves are in src/stores/workspaceTabReads.ts, bound to the
 * root and the tab opening they are for.
 */
import type { EditorTab } from '@/types/workspace';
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
export function textViewerFor(path: string): EditorTab['viewerType'] {
  const ext = getExtension(path);
  if (CSV_EXTS.has(ext)) return 'csv';
  if (NOTEBOOK_EXTS.has(ext)) return 'notebook';
  if (MARKDOWN_EXTS.has(ext)) return 'markdown';
  return undefined;
}
