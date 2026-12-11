import { get, post, readErrorBody } from './client';
import type { FileTreeEntry } from '@/types/workspace';

interface ListDirResponse {
  entries: FileTreeEntry[];
}

/** Response from GET /api/workspace/file (non-raw) for binary files */
export interface BinaryFileInfo {
  path: string;
  binary: true;
  type: 'image' | 'pdf' | 'spreadsheet' | 'word' | 'presentation' | 'binary';
  size: number;
}

/** Response from GET /api/workspace/file (non-raw) for text files */
interface TextFileInfo {
  path: string;
  content: string;
  size: number;
}

export async function listDir(path: string): Promise<FileTreeEntry[]> {
  const data = await get<ListDirResponse>(`/api/workspace/list-dir?path=${encodeURIComponent(path)}`);
  return Array.isArray(data?.entries) ? data.entries : [];
}

/** The query of a request for a file of the workspace `root`. The server
 *  serves it only while `root` is the connected folder, and answers 409 with
 *  no data otherwise (server/workspace/routes/expected_root.py). */
const fileQuery = (path: string, root: string): string =>
  `path=${encodeURIComponent(path)}&root=${encodeURIComponent(root)}`;

/** A file of the workspace `root`: its text, or {binary:true, type} for a
 *  binary file. Rejects (ApiError 409) when `root` is not connected. */
export function readWorkspaceFile(path: string, root: string): Promise<TextFileInfo | BinaryFileInfo> {
  return get<TextFileInfo | BinaryFileInfo>(`/api/workspace/file?${fileQuery(path, root)}`);
}

/** The raw bytes URL of a file of the workspace `root`, for img/iframe/embed
 *  src attributes and the Office viewers. */
export function rawFileUrl(path: string, root: string): string {
  return `/api/workspace/file?${fileQuery(path, root)}&raw=true`;
}

/** Files (and folders with `folders`) of the workspace `root` whose names
 *  match `query`. Rejects (ApiError 409) when `root` is not connected. */
export async function searchWorkspaceFiles(
  query: string,
  root: string,
  opts: { limit: number; folders?: boolean },
): Promise<Array<{ path: string; folder?: boolean }>> {
  const params = new URLSearchParams({ q: query, root, limit: String(opts.limit) });
  if (opts.folders) params.set('folders', 'true');
  const data = await get<{ results: Array<{ path: string; folder?: boolean }> }>(
    `/api/workspace/search-files?${params.toString()}`,
  );
  return data.results ?? [];
}

/** Raw URL for a chat 'source' file. Unlike rawFileUrl (workspace-relative),
 *  this also takes an absolute path inside the connected workspace or a
 *  session's scratch folder, so a chat file link streams from either. */
export function sourceFileRawUrl(path: string): string {
  return `/api/workspace/source-file?path=${encodeURIComponent(path)}&raw=true`;
}

/** One edit the assistant made, kept under its tool call's id for the diff
 *  dialog (server/workspace/edits.py). `original` and `modified` are the
 *  file before and after the call; both are null and `stored` is false for
 *  a text over the size cap or a dotenv or credential file. `added` and
 *  `removed` are the counts the activity row shows (an estimate when
 *  `approximate`); `at` is when the edit ran, in ISO 8601. */
export interface EditRecord {
  path: string;
  /** The absolute path the call wrote, which the dialog's header shows.
   *  A record kept before the field was added has none. */
  full_path?: string;
  original: string | null;
  modified: string | null;
  added: number | null;
  removed: number | null;
  approximate: boolean;
  /** The write made the file. An existing empty file that was written has
   *  an empty original too, and was modified. */
  created: boolean;
  at: string;
  stored: boolean;
  /** The app still keeps the undo copy of this write: it was applied and
   *  not undone. The copy stays in the session folder until the session is
   *  deleted. */
  undoable?: boolean;
}

/** The stored edit of one tool call, which the session `sessionId` made.
 *  The server reads `undoable` from that session's rewind store. Rejects
 *  with the server's detail (an ApiError with status 404) when nothing is
 *  kept for that id. */
export function getEdit(toolUseId: string, sessionId: string): Promise<EditRecord> {
  const query = new URLSearchParams({ session_id: sessionId });
  return get<EditRecord>(`/api/workspace/edits/${encodeURIComponent(toolUseId)}?${query.toString()}`);
}

export interface UndoResult {
  path: string;
  restored: true;
  /** The write had created the file, so undo removed it. */
  removed: boolean;
}

/** Undo the one write of this tool call, which the session `sessionId`
 *  recorded. The server refuses (409) when the file changed after that write,
 *  and changes nothing then. */
export function undoEdit(toolUseId: string, sessionId: string): Promise<UndoResult> {
  return post<UndoResult>('/api/workspace/undo', { tool_use_id: toolUseId, session_id: sessionId });
}

/** Open a file in its macOS default app (Word or Pages for a .docx), as
 *  a Finder double-click would. A workspace-relative or absolute path. */
export function openInDefaultApp(path: string): Promise<void> {
  return post<void>('/api/workspace/open-with', { path });
}

/** Write text to a file of the workspace `root`. The server refuses (409)
 *  and writes nothing when `root` is not connected. */
export function writeFile(path: string, content: string, root: string): Promise<void> {
  return post<void>('/api/workspace/write', { path, content, root });
}

export function deleteFile(path: string): Promise<void> {
  return post<void>('/api/workspace/delete', { path });
}

/** Rename a file/dir in place. `newName` is a basename only (the backend
 *  renames within the same directory and rejects path separators). */
export function renameFile(oldPath: string, newName: string): Promise<void> {
  return post<void>('/api/workspace/rename', { path: oldPath, new_name: newName });
}

/** The raw bytes of a file of the workspace `root` as a browser File, named
 *  after its path. */
export async function fetchWorkspaceFile(path: string, root: string, signal?: AbortSignal): Promise<File> {
  const resp = await fetch(rawFileUrl(path, root), { signal });
  if (!resp.ok) throw new Error(`Could not read ${path}: ${await readErrorBody(resp)}`);
  const blob = await resp.blob();
  const name = path.split('/').pop() || path;
  return new File([blob], name, { type: blob.type || 'application/octet-stream' });
}

/** Attach a workspace folder: the server stores the folder's listing as a
 *  document attachment and returns it, like an uploaded file. */
export async function attachWorkspaceFolder(
  path: string,
  signal?: AbortSignal,
): Promise<{ id: string; filename: string }> {
  const response = await fetch('/api/workspace/attach-folder', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path }),
    signal,
  });
  if (!response.ok) throw new Error(await readErrorBody(response));
  return (await response.json()) as { id: string; filename: string };
}

/** Upload a workspace file as a chat attachment (no composer chip). Rejects
 *  with the server's reason, for example a size limit. The server reads a
 *  document into text before it answers, so a large PDF holds the request
 *  (and one of the browser's 6 connections to the app) for minutes: abort it
 *  with `signal` when nothing waits for it any more. `root` is the workspace
 *  the path belongs to. */
export async function uploadWorkspaceFile(
  path: string,
  root: string,
  signal?: AbortSignal,
): Promise<{ id: string; filename: string }> {
  const formData = new FormData();
  formData.append('files', await fetchWorkspaceFile(path, root, signal));
  const response = await fetch('/api/upload', { method: 'POST', body: formData, signal });
  if (!response.ok) throw new Error(await readErrorBody(response));
  const data = (await response.json()) as { attachments: Array<{ id: string; filename: string }> };
  const att = data.attachments[0];
  if (!att) throw new Error('The upload returned no attachment.');
  return att;
}
