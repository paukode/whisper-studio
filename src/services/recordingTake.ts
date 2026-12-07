/**
 * One recording take: the store it writes into, the mapping from the
 * server's wire chunk ids to store ids, and how its transcript lines land.
 * The recording controller owns the take's lifetime; these are the parts
 * that only read and change the take itself.
 */
import { useUIStore } from '@/stores/uiStore';
import type { TranscriptionState } from '@/stores/transcriptionStore';
import type { StoreApi } from 'zustand/vanilla';

/** One recording take, bound at start(). Every socket the take opens (a
 *  watchdog reconnect included) writes into this store, and a result that
 *  lands late (an Apple translation) still reaches it: nothing is routed by
 *  whichever session owns the mic when the frame arrives. The session is
 *  also mirrored in recordingStore.recordingSessionId for the UI. */
export interface Take {
  sessionId: string;
  /** Names this recording (one press of Record) for the server. Every
   *  watchdog reconnect repeats it, so the server hands a dropped socket's
   *  in-flight sentence to a reconnect of this take only, never to the next
   *  take. */
  takeId: string;
  store: StoreApi<TranscriptionState>;
  /** Added to every wire chunk_id. The server numbers a session's chunks on
   *  across reconnects, but from 0 again after an explicit stop or a restart
   *  of its process, so without it a later take's (or a restarted server's)
   *  translations and speaker corrections would land on older segments. */
  chunkBase: number;
  /** One past the highest store-level chunk id this store has used. */
  nextId: number;
  /** Set once the take's first transcript opened its own segment. Speaker
   *  labels restart with the server's numbering, so a new "Speaker 1" must
   *  not grow the previous take's last "Speaker 1" segment. */
  opened: boolean;
  /** Audio bytes that sockets of this take sent and closed without the
   *  server confirming. Stop warns about them before the take saves. */
  unconfirmedBytes: number;
}

/** The store-level id of a wire chunk id of take `t`. */
export function storeChunkId(t: Take, wireId: number): number {
  const id = wireId + t.chunkBase;
  if (id >= t.nextId) t.nextId = id + 1;
  return id;
}

/** Called with the first wire chunk id a socket reports. A server that kept
 *  counting numbers it at or past what this store has used, and the base
 *  stays. A lower id means its counter restarted (an explicit stop, or the
 *  backend restarted under a watchdog reconnect): the base moves so that
 *  numbering starts on fresh store ids, and since its speaker labels
 *  restarted too, its first line opens a new segment. */
export function followNumbering(t: Take, wireId: number): void {
  if (wireId + t.chunkBase >= t.nextId) return;
  t.chunkBase = t.nextId - wireId;
  t.opened = false;
}

/** Per socket, the chunk ids it announced as translating on the server whose
 *  line has not arrived. A socket that goes away owing them never delivers
 *  them (the server cancels its decodes), so their markers are dropped rather
 *  than left spinning, and the user is told the lines are missing. Apple
 *  translations run here and are not owed. */
export const owedTranslations = new WeakMap<WebSocket, Set<number>>();

export function abandonOwed(t: Take, sock: WebSocket): void {
  const owed = owedTranslations.get(sock);
  if (!owed || owed.size === 0) return;
  const lost = owed.size;
  t.store.getState().abandonPendingTranslations([...owed]);
  owed.clear();
  useUIStore.getState().addToast({
    type: 'warning',
    message:
      `${lost === 1 ? 'A translation' : `${lost} translations`} did not arrive before the ` +
      'connection to the transcription server closed, so the transcript is missing ' +
      `${lost === 1 ? 'that line' : 'those lines'}.`,
    duration: 8000,
    key: 'recording-translations-lost',
    source: 'recording',
  });
}

export function onTranscriptResult(
  t: Take,
  text: string,
  speaker: string,
  chunkId?: number,
  translating?: boolean,
  overlap?: boolean,
): void {
  if (!text) return;
  const store = t.store.getState();
  const segs = store.segments;
  const lastSeg = segs.length > 0 ? segs[segs.length - 1] : null;
  const grow = t.opened && lastSeg !== null && lastSeg.speaker === speaker;
  t.opened = true;
  if (lastSeg && grow) {
    // Same speaker still talking: grow the existing segment. The chunk id
    // is recorded so diarization corrections can split this merge later.
    store.appendSegmentText(lastSeg.id, text, chunkId, translating);
  } else {
    const now = Date.now();
    store.addSegment({
      id: crypto.randomUUID(),
      text,
      speaker,
      chunks: chunkId !== undefined ? [{ id: chunkId, start: 0, at: now }] : undefined,
      pendingTranslations: translating && chunkId !== undefined ? [chunkId] : undefined,
      // This turn started at a handover with no clean silence, so its first
      // words may belong to either speaker. Only meaningful on the segment
      // that opens at the boundary, which is exactly where it is set.
      overlap: overlap === true ? true : undefined,
      timestamp: now,
      edited: false,
      receivedAt: now,
      freshIndex: 0,
    });
  }
}
