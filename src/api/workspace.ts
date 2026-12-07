import { get, post, put, readErrorBody } from './client';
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

/** Query file metadata without fetching content. Binary files return {binary:true, type}. */
export function queryFile(path: string): Promise<TextFileInfo | BinaryFileInfo> {
  return get<TextFileInfo | BinaryFileInfo>(`/api/workspace/file?path=${encodeURIComponent(path)}`);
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
 *  this resolves the absolute paths grounded-index citations use against the
 *  indexed folders, so cited files outside the connected workspace stream too. */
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

// ── Workspace semantic index (GraphRAG) ──────────────────────────────────────

export interface IndexStatus {
  path?: string;
  indexed: boolean;
  building: boolean;
  progress?: { done: number; total: number; current: string | null } | null;
  error?: string | null;
  files?: number;
  chunks?: number;
  nodes?: number;
  last_indexed_at?: string | null;
}

/** An engine value for the index's LLM passes: 'haiku' (cloud), any on-device
 *  model key from the config ('local_gemma', 'local_qwen35_9b', ...), the
 *  'local' alias (follow the installed on-device model), or the pass-specific sentinels
 *  'none' / 'gliner2'. The catalog comes from GET /api/workspace/index/engines. */
export type IndexEngine = string;

export interface IndexEngineOption {
  key: string;
  label: string;
  local: boolean;
  downloaded: boolean;
}

/** The catalog plus the model mode it was filtered for: cloud/hybrid list Haiku
 *  and every on-device model, local lists only downloaded on-device models (and
 *  is empty until the user installs one). */
export interface IndexEngineCatalog {
  engines: IndexEngineOption[];
  mode?: 'cloud' | 'hybrid' | 'local';
}

export function indexEngines(): Promise<IndexEngineCatalog> {
  return get<IndexEngineCatalog>('/api/workspace/index/engines');
}

/** Per-workspace index settings (each indexed folder has its own). */
export interface IndexSettings {
  schedule: {
    enabled: boolean;
    hour: number;
    frequency: 'daily' | 'every_n_days' | 'weekly';
    interval_days: number;
    weekday: 'mon' | 'tue' | 'wed' | 'thu' | 'fri' | 'sat' | 'sun';
  };
  typed_relations: { enabled: boolean; engine: IndexEngine };
  /** LLM-written one-liners for graph entities; runs at the end of the next
   *  index refresh. Engine set excludes gliner2 (it is an extractor, not a
   *  text generator). */
  entity_descriptions: { enabled: boolean; engine: IndexEngine };
  chunk_context: { mode: 'off' | 'filename' | 'llm'; engine: IndexEngine };
  /** On-device NER model: gliner_large (default, best multilingual) or GLiNER2
   *  (English-strong). The entity label set (business vs code) is auto-picked
   *  per file on the backend. */
  ner_model: 'gliner' | 'gliner2';
  refresh_when_closed: boolean;
}
export type IndexSettingsPatch = {
  schedule?: Partial<IndexSettings['schedule']>;
  typed_relations?: Partial<IndexSettings['typed_relations']>;
  entity_descriptions?: Partial<IndexSettings['entity_descriptions']>;
  chunk_context?: Partial<IndexSettings['chunk_context']>;
  ner_model?: IndexSettings['ner_model'];
  refresh_when_closed?: boolean;
};

export function indexStatus(path: string): Promise<IndexStatus> {
  return get<IndexStatus>(`/api/workspace/index/status?path=${encodeURIComponent(path)}`);
}

export function buildIndex(path: string): Promise<{ started: boolean; reason?: string }> {
  return post('/api/workspace/index/build', { path });
}

export function removeIndex(path: string): Promise<{ removed: boolean }> {
  return post('/api/workspace/index/remove', { path });
}

export function cancelIndex(path: string): Promise<{ cancelling: boolean }> {
  return post('/api/workspace/index/cancel', { path });
}

export interface IndexInfo {
  path: string;
  name: string;
  files: number;
  chunks: number;
  last_indexed_at: string | null;
}

export function listIndexes(): Promise<{ indexes: IndexInfo[] }> {
  return get<{ indexes: IndexInfo[] }>('/api/workspace/index/list');
}

/* ── Index explorer (words-first views over the index) ───────────────────── */

export interface ExploreEntityRow {
  name: string;
  label: string;
  salience: number;
  files: number;
  mentions: number;
  description: string;
}
export interface ExploreGroup { key: string; title: string; entities: ExploreEntityRow[]; }
export interface ExploreEntities { groups: ExploreGroup[]; total: number; hidden: number; root: string; }

export interface ExploreCard {
  id: number;
  names: string[];
  files: number;
  top_files: { path: string; name: string }[];
}
export interface ExploreOverview {
  files: number;
  passages: number;
  entities: number;
  last_indexed_at?: string | null;
  cards: ExploreCard[];
  stands_out: { name: string; label: string; files: number }[];
  most_connected: { path: string; name: string; links: number }[];
  truncated?: boolean;
  root: string;
}

export interface ExploreFactCite {
  path: string;
  name?: string;
  start_line?: number | null;
  end_line?: number | null;
  evidence?: string | null;
}
export interface ExploreFact {
  predicate: string;
  other: string;
  direction: 'out' | 'in';
  score: number;
  sources: number;
  files: number;
  cite: ExploreFactCite | null;
}
export interface ExploreEntityPage {
  found: boolean;
  name?: string;
  label?: string;
  description?: string;
  facts?: ExploreFact[];
  mentioned_in?: { path: string; name: string; passages: number }[];
  related?: { name: string; label: string; shared: number }[];
  truncated?: boolean;
  root?: string;
}

export interface ExploreFileFact {
  source: string;
  target: string;
  predicate: string;
  strength: number;
  start_line?: number | null;
  end_line?: number | null;
  evidence?: string | null;
}
export interface ExploreFilePage {
  found: boolean;
  path?: string;
  name?: string;
  passages?: number;
  entities?: { name: string; label: string; mentions: number }[];
  neighbors?: { path: string; name: string; shared: number; entities: string[] }[];
  facts?: ExploreFileFact[];
  /** True connection count; `neighbors` lists only the strongest 30 of them. */
  neighbors_total?: number;
  neighbors_truncated?: boolean;
  root?: string;
}

export function getExploreOverview(path: string): Promise<ExploreOverview> {
  return get<ExploreOverview>(
    `/api/workspace/index/explore/overview?path=${encodeURIComponent(path)}`,
  );
}

export function getExploreEntities(path: string, q = '', includeLow = false): Promise<ExploreEntities> {
  return get<ExploreEntities>(
    `/api/workspace/index/explore/entities?path=${encodeURIComponent(path)}&q=${encodeURIComponent(q)}${includeLow ? '&include_low=true' : ''}`,
  );
}

export function getExploreEntity(path: string, name: string, label = ''): Promise<ExploreEntityPage> {
  return get<ExploreEntityPage>(
    `/api/workspace/index/explore/entity?path=${encodeURIComponent(path)}&name=${encodeURIComponent(name)}&label=${encodeURIComponent(label)}`,
  );
}

export function getExploreFile(path: string, file: string): Promise<ExploreFilePage> {
  return get<ExploreFilePage>(
    `/api/workspace/index/explore/file?path=${encodeURIComponent(path)}&file=${encodeURIComponent(file)}`,
  );
}

/** This folder's own index settings (schedule, typed relations, background). */
export function getIndexSettings(path: string): Promise<IndexSettings> {
  return get<IndexSettings>(`/api/workspace/index/settings?path=${encodeURIComponent(path)}`);
}

/** Update one folder's settings; the backend re-applies its scheduled job and
 *  syncs the background helper. Returns the full updated settings. */
export function updateIndexSettings(path: string, patch: IndexSettingsPatch): Promise<IndexSettings> {
  return put<IndexSettings>('/api/workspace/index/settings', { path, ...patch });
}

/** Remove one folder from the recent list (no-op server-side if it's indexed). */
export function removeRecentWorkspace(path: string): Promise<{ recent: string[] }> {
  return post<{ recent: string[] }>('/api/workspace/recent/remove', { path });
}

/** Drop every not-indexed recent, keeping indexed folders. */
export function clearUnindexedRecents(): Promise<{ recent: string[] }> {
  return post<{ recent: string[] }>('/api/workspace/recent/clear-unindexed', {});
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
