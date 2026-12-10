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

/** One relative file name for the tree (./notes.txt), search and watcher
 *  (notes.txt). Only remove redundant POSIX separators and dot components.
 *  A backslash is a filename character, and `..` can cross a symlink. Keep
 *  absolute paths absolute and a final slash or dot directory-only. */
export function workspaceFilePath(path: string): string {
  if (!path.includes('/') || path.startsWith('/')) return path;
  return path.split('/')
    .filter((part, i, parts) => i === parts.length - 1 || (part !== '' && part !== '.'))
    .join('/');
}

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
