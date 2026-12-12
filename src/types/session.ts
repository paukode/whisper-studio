import type { ChatMessage } from './chat';
import type { ForksIndex } from './versions';

export interface Session {
  id: string;
  title: string;
  customTitle: boolean;
  generatedTitle: boolean;
  createdAt: string;           // ISO 8601
  updatedAt: string;           // ISO 8601
  segments: TranscriptSegment[];
  chatHistory: ChatMessage[];
  speakerNames: Record<string, string>;
  /** The folder the session belongs to ('' for none). The first save makes
   *  the session's home there; later saves cannot move it. */
  workspacePath?: string;
  /** The version count of the chat history (server history_rev). Every save
   *  sends it: the server ignores the chat history of a save whose count is
   *  older than the stored one, so a save sent before a versions operation
   *  cannot bring back the rows that operation removed. */
  historyRev?: number;
  /** GET only: the version switchers of the active path. */
  forks?: ForksIndex;
  /** The session's own model choices (meta key `modelSettings`). A missing
   *  key is unset: the session shows the latest pick for it until its next
   *  turn or picker change stores one (stores/sessionModelSettings). */
  modelSettings?: ModelSettings;
}

/** One session's model, levels and Ultracode switch. Every key is optional;
 *  a stored key is never rewritten by a model-list load, only by a picker
 *  change in that session. */
export interface ModelSettings {
  /** The chat model key (non-empty). */
  model?: string;
  /** The cloud effort level. */
  effortLevel?: string;
  /** The on-device thinking level: none, low, medium, high or max. */
  localThinkingLevel?: string;
  /** The Ultracode switch as set; a model that cannot orchestrate gates it
   *  at read time. */
  ultracode?: boolean;
}

export interface TranscriptSegment {
  id: string;
  speaker: string;             // Original speaker key (e.g., "SPEAKER_00")
  text: string;
  timestamp: number;
  edited: boolean;             // True if user manually edited text
  // Transient, live-only fields driving the word-by-word reveal animation.
  // Both are optional and never persisted: segments loaded from history have
  // them undefined, so historic transcripts render instantly without animating.
  receivedAt?: number;         // epoch-ms when the latest text arrived
  freshIndex?: number;         // char offset where the freshly-arrived tail begins
  // Live-only: which backend chunk_ids built this segment, where each
  // chunk's text starts within it, and when it arrived (epoch-ms). Lets a
  // `speaker_update` (diarization re-clustering correction) relabel or split
  // a merged segment retroactively, and gives each split-off part the time
  // its own first words arrived. Meaningless for historic segments:
  // chunk_ids are scoped to one live recording. `edited` marks a chunk whose
  // text a manual edit replaced: the chunks of an edit form one span at the
  // start of the segment (start 0), and no label may cut inside it.
  chunks?: { id: number; start: number; at?: number; edited?: true }[];
  // Translation companion lines, one per source chunk, kept in chunk order
  // (chunk ids are monotonic). `target` is the translation's language code
  // (absent = 'en', the historical default). Persisted with the segment so
  // historic transcripts keep their translations.
  translations?: { chunkId: number; text: string; target?: string }[];
  // Live-only: chunk ids whose English translation is still decoding —
  // drives the "Translating…" placeholder. Stripped on load from history.
  pendingTranslations?: number[];
  // This turn began at a speaker handover with no clean silence between
  // the two voices, so its opening words could belong to either speaker.
  // The transcript marks it instead of implying the cut is exact.
  overlap?: boolean;
}
