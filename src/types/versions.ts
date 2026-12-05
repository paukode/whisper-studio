/**
 * Message versions (server/infrastructure/session_versions.py): the earlier
 * versions of a user message, kept when the user edits, regenerates or
 * deletes it, and the file changes undone or restored with them.
 */
import type { ChatMessage } from './chat';

/** One version switcher: the place of this head among the versions of its
 *  fork point. `pos` is 1-based. */
export interface ForkInfo {
  pos: number;
  count: number;
  /** Every version head of the fork point, oldest first. */
  siblings: string[];
}

/** Per head row id, its fork. Only forks whose parent row is in the active
 *  path are listed. */
export type ForksIndex = Record<string, ForkInfo>;

/** A versions operation. `edit` also covers Regenerate; `delete_reply`
 *  removes the reply after the last user message. */
export type VersionOp = 'edit' | 'delete' | 'delete_reply' | 'switch';

/** A change the operation cannot undo or restore. */
export interface BlockedChange {
  label: string;
  path?: string;
  reason: string;
}

/** POST /api/sessions/{id}/versions/preview. It changes nothing. */
export interface VersionsPreview {
  undo: unknown[];
  redo: unknown[];
  blocked: BlockedChange[];
}

/** What an operation did to the files. */
export interface VersionsReport {
  undone: string[];
  redone: string[];
  skipped: BlockedChange[];
}

/** The answer of every versions operation. */
export interface VersionsOpResult {
  chat_history: ChatMessage[];
  forks: ForksIndex;
  history_rev: number;
  report: VersionsReport;
}

/** The body of a versions operation. */
export interface VersionsOpBody {
  row_id: string;
  /** edit: the id of the user row the new version starts with. */
  new_head_id?: string;
  /** switch: the version to make active. */
  to_head?: string;
}
