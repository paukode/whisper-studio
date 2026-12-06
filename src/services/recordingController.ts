/**
 * Recording controller: the meeting-recorder engine, decoupled from the
 * viewed session.
 *
 * The recording binds to its OWNING session at start(): the websocket
 * carries that session id, every transcript/interim/speaker_update
 * lands in that session's transcription store, and stop() saves that
 * session — regardless of which session the user is currently viewing.
 * Switching sessions while recording is therefore free; the header
 * shows a jump chip back to the owner.
 *
 * One recording at a time (one microphone). Module-singleton state, no
 * React: Header renders buttons off recordingStore and calls start/stop.
 */
import { useSessionStore } from '@/stores/sessionStore';
import { useRecordingStore } from '@/stores/recordingStore';
import type { NativeSourceSelection } from '@/stores/recordingStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { ensureRecordingModels } from '@/services/recordingModels';
import { put } from '@/api/client';
import {
  isNativeAudioAvailable,
  listNativeAudioSources,
  startNativeCapture,
  stopNativeCapture,
} from '@/services/nativeAudioSource';
import { NativeAudioMixer } from '@/services/nativeAudioMixer';
import { createPcmQueue, unsentAudioToast } from '@/services/recordingPcmQueue';
import { acquireNativeMic, isNativeMicAvailable, releaseNativeMic } from '@/services/nativeMicSource';
import { isNativeTranslationAvailable, translateNative } from '@/services/nativeTranslation';
import { countActiveSessions, getTranscriptionStore } from '@/stores/sessionRuntimes';
import {
  highestSpeakerNumber,
  nextChunkId,
  type TranscriptionState,
} from '@/stores/transcriptionStore';
import type { StoreApi } from 'zustand/vanilla';
import { MAX_ACTIVE_SESSIONS } from '@/hooks/useChatStream';
import { createStartGuard, StartCancelled } from '@/utils/startGuard';

const SAMPLE_RATE = 16000;
// How much audio we buffer client-side before flushing a chunk to the server.
// Backend-dependent and the single biggest lever on perceived latency:
//   * Whisper (utterance/VAD path): 1s — the server only transcribes whole
//     utterances at pauses, so chunk size just controls VAD feed granularity.
//   * Streaming (Parakeet): 320ms — Parakeet emits a growing transcript per
//     chunk, so chunk size sets the word-by-word update cadence (~3×/s) while
//     staying comfortably faster than real time (RTF ~0.7).
const WHISPER_CHUNK_SAMPLES = SAMPLE_RATE; // 1s
const STREAMING_CHUNK_SAMPLES = Math.round(0.32 * SAMPLE_RATE); // 320ms
const chunkSamplesForBackend = (backend: string): number =>
  backend === 'streaming' ? STREAMING_CHUNK_SAMPLES : WHISPER_CHUNK_SAMPLES;
const WS_PING_INTERVAL = 15000;
const WATCHDOG_INTERVAL = 3000;

// ── Engine state (the old Header refs, now module lets) ────────────────
let ws: WebSocket | null = null;
let workletNode: AudioWorkletNode | null = null;
/** Web Audio source for the optional Chrome-tab audio, summed into the
 *  worklet alongside the mic. Held so stop() (and the track's own "ended"
 *  event) can detach it from the graph. */
let tabSourceNode: MediaStreamAudioSourceNode | null = null;
/** Captured audio not sent yet; it stays queued while the socket is down. */
const pcm = createPcmQueue();
let chunkSamples = WHISPER_CHUNK_SAMPLES;
let watchdogTimer: ReturnType<typeof setInterval> | null = null;
let pingTimer: ReturnType<typeof setInterval> | null = null;

// ── Start-up marks for the backend log ──────────────────────────────────
// The server logs each recording's start (server/recording_timeline.py), but
// only the client knows when Record was pressed, when the mic was ready and
// when its first frame arrived. Each mark is the time since the press,
// queued until a socket is open and sent as a `client_mark` message (a
// server without the timeline ignores it). Reset per take.
let markOrigin = 0;
let pendingMarks: Record<string, unknown>[] = [];
let micFrameMarked = false;
let nativeAudioMarked = false;
let audioSendMarked = false;

function mark(name: string, extra: Record<string, unknown> = {}): void {
  pendingMarks.push({
    type: 'client_mark',
    mark: name,
    ms: Math.round(performance.now() - markOrigin),
    ...extra,
  });
  sendMarks();
}

function sendMarks(): void {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  for (const m of pendingMarks) ws.send(JSON.stringify(m));
  pendingMarks = [];
}

/** A frame's level in dBFS, rounded; 'silent' when it is digital zero. */
function frameDbfs(samples: Float32Array): number | 'silent' {
  let sum = 0;
  for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
  if (sum === 0 || samples.length === 0) return 'silent';
  return Math.round(10 * Math.log10(sum / samples.length));
}

/** One recording take, bound at start(). Every socket the take opens (a
 *  watchdog reconnect included) writes into this store, and a result that
 *  lands late (an Apple translation) still reaches it: nothing is routed by
 *  whichever session owns the mic when the frame arrives. The session is
 *  also mirrored in recordingStore.recordingSessionId for the UI. */
interface Take {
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
}
let take: Take | null = null;
/** Per session, what the last finished take left: one past the highest chunk
 *  id it used, covering ids the store no longer shows (the transcript was
 *  cleared), and its chunk base. A take whose stop never reached the server
 *  leaves it counting on, and the next take keeps that base so a speaker
 *  correction for one of the earlier chunks still finds it. */
const finishedTakes = new Map<string, { nextId: number; chunkBase: number }>();

/** The store-level id of a wire chunk id of take `t`. */
function storeChunkId(t: Take, wireId: number): number {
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
function followNumbering(t: Take, wireId: number): void {
  if (wireId + t.chunkBase >= t.nextId) return;
  t.chunkBase = t.nextId - wireId;
  t.opened = false;
}

function endTake(t: Take): void {
  const prev = finishedTakes.get(t.sessionId);
  finishedTakes.set(t.sessionId, {
    nextId: Math.max(prev?.nextId ?? 0, t.nextId),
    chunkBase: t.chunkBase,
  });
  if (take === t) take = null;
}

/** How long stop() waits for the server's `session_ended`. The server sends
 *  it once the final decode, the speaker embed and the translation drain are
 *  done, which is normally well under a second; the deadline only covers a
 *  server that never answers. */
export const STOP_SETTLE_DEADLINE_MS = 10_000;
/** How long a Stop with audio still queued waits for the socket to reopen. */
export const STOP_RECONNECT_DEADLINE_MS = 5_000;
/** Per socket, the chunk ids it announced as translating on the server whose
 *  line has not arrived. A socket that goes away owing them never delivers
 *  them (the server cancels its decodes), so their markers are dropped rather
 *  than left spinning, and the user is told the lines are missing. Apple
 *  translations run here and are not owed. */
const owedTranslations = new WeakMap<WebSocket, Set<number>>();

function abandonOwed(t: Take, sock: WebSocket): void {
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

/** A stopped take whose socket has not settled yet. It keeps the recording
 *  slot until then; a start() in the meantime waits for `stopSettled`. */
let stopping: { sock: WebSocket; settle: () => void; sendStop: () => void } | null = null;
let stopSettled: Promise<void> | null = null;

/** True while the pre-recording model gate downloads weights. A second
 *  record click during the wait must not start a second gate — the
 *  banner's Cancel is the way out. */
let modelGateActive = false;
/** The start opening its audio sources. stop() cancels it, so a start that
 *  resumes after a Stop releases what its pending await brought in (the
 *  shell's mic or capture) instead of recording into a stopped take. */
const startGuard = createStartGuard();
/** The ASR engine the recording websocket is actually running server-side.
 *  Distinct from config.transcriptionBackend, which the header select flips
 *  the instant the user picks a new engine — BEFORE its weights are on disk.
 *  Tracked so a live switch can gate the new engine's download first and, on
 *  cancel, put the header select back to the engine still in use. */
let activeBackend = 'streaming';
/** True while a live engine switch is gating the new engine's download, so a
 *  second switch can't race a set_model relay past a half-finished one. */
let liveSwitchActive = false;

const engineOf = (backend: string): 'whisper' | 'parakeet' =>
  backend === 'whisper' ? 'whisper' : 'parakeet';
/** Buffers native (shell-captured) samples between mic worklet frames in
 *  mixed mode. Null in mic-only and native-only modes. */
let nativeMixer: NativeAudioMixer | null = null;
/** True while the shell's process-tap capture is live. */
let nativeCaptureRunning = false;
/** The shell's native microphone is open for this recording (Mac app). */
let nativeMicRunning = false;
/** The recorder's name on the shared native mic (dictation has its own). */
const RECORDER_MIC_OWNER = 'header-recorder';

function flushPcmBuffer(): void {
  if (pcm.samples === 0) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const pcm16 = pcm.drain();
  if (!audioSendMarked) {
    audioSendMarked = true;
    mark('first_audio_sent', { seconds: Math.round((pcm16.length / SAMPLE_RATE) * 100) / 100 });
  }
  ws.send(pcm16.buffer);
}

function onTranscriptResult(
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

// ── Native (shell) audio source ─────────────────────────────────────────

/** App pids go stale across relaunches; re-resolve the armed selection by
 *  bundle id against a fresh source list, falling back to the stored pid.
 *  System audio (-1) passes straight through. */
async function resolveNativePid(sel: NativeSourceSelection): Promise<number> {
  if (sel.pid === -1) return -1;
  try {
    const sources = await listNativeAudioSources();
    const match =
      (sel.bundleID ? sources.find((s) => s.bundleID === sel.bundleID) : undefined) ??
      // Grouped rows carry ALL of an app's audio pids — the armed pid may
      // be any of them, not just the row's representative first pid.
      sources.find((s) => s.pid === sel.pid || (s.pids?.includes(sel.pid) ?? false));
    if (match) return match.pid;
  } catch {
    // Enumeration failed — the stored pid is still worth a try.
  }
  return sel.pid;
}

/** One console line per recording when the mixer misbehaves — the mic path
 *  must stay alive regardless, so mixer failures are logged, not thrown. */
let mixerFailureLogged = false;

/** Decoded native chunk (16 kHz mono Float32). Mixed mode buffers it for the
 *  mic worklet (the mic is the clock master); native-only mode has no mic
 *  clock, so the chunks drive the chunker/websocket directly. */
function handleNativeAudio(samples: Float32Array, rms: number): void {
  if (!useRecordingStore.getState().isRecording) return;
  if (!nativeAudioMarked) {
    nativeAudioMarked = true;
    mark('first_native_audio', { dbfs: frameDbfs(samples) });
  }
  useRecordingStore.getState().setNativeLevel(rms);
  if (nativeMixer) {
    // Fail-open: a mixer fault must never take the MIC down with it. Drop
    // this native chunk and keep recording; the worklet handler below keeps
    // forwarding mic frames whether or not the mixer has data.
    try {
      nativeMixer.push(samples);
    } catch (err) {
      if (!mixerFailureLogged) {
        mixerFailureLogged = true;
        console.error('[record] native mixer push failed — dropping native audio:', err);
      }
    }
    return;
  }
  pcm.push(samples);
  if (pcm.samples >= chunkSamples) flushPcmBuffer();
}

/** Silent-capture advisory from the shell (tap running, nothing but zeros).
 *  The capture keeps going; surface an actionable warning toast (persists
 *  to the notification bell via source: 'recording'). */
function handleNativeWarning(message: string): void {
  useRecordingStore.getState().setNativeLevel(0);
  useUIStore.getState().addToast({
    type: 'warning',
    message,
    duration: 10000,
    key: 'native-silent-capture',
    source: 'recording',
  });
}

/** Mid-recording native failure (the shell already stopped the tap).
 *  Mixed mode degrades to mic-only; native-only mode has nothing left to
 *  record, so the recording stops (and saves) cleanly. */
function handleNativeError(message: string): void {
  nativeCaptureRunning = false;
  const wasMixed = nativeMixer !== null;
  nativeMixer = null;
  useRecordingStore.getState().setNativeLevel(0);
  useUIStore.getState().addToast({
    type: 'error',
    message: `Native audio capture failed: ${message}`,
    duration: 8000,
    source: 'recording',
  });
  if (!useRecordingStore.getState().isRecording) return;
  if (wasMixed) {
    const rec = useRecordingStore.getState();
    const tabLive = !!rec.tabStream
      ?.getAudioTracks()
      .some((t) => t.readyState === 'live');
    rec.setActiveSourceLabel(tabLive ? 'Mic + Tab' : 'Mic');
  } else {
    stop();
  }
}

/** The shell's microphone failed mid-recording (it has already closed).
 *  With a system audio source still running, that source carries the rest
 *  of the recording on its own clock; without one there is nothing left to
 *  record, so the recording stops (and saves) cleanly. */
function handleNativeMicError(message: string): void {
  nativeMicRunning = false;
  useUIStore.getState().addToast({
    type: 'error',
    message: `Microphone stopped: ${message}`,
    duration: 8000,
    source: 'recording',
  });
  if (!useRecordingStore.getState().isRecording) return;
  if (nativeCaptureRunning) {
    // The mixer was clocked by the mic: native chunks now feed the chunker.
    nativeMixer = null;
    useRecordingStore.getState().setActiveSourceLabel('System audio');
  } else {
    stop();
  }
}

/** One microphone frame, from the shell's native mic or the browser's
 *  worklet. The mic is the clock master: each frame pulls the same number
 *  of buffered native samples (summed + clamped); underruns mix silence,
 *  >500 ms backlogs drop their oldest samples.
 *
 *  FAIL-OPEN INVARIANT: the mic frame reaches the chunker on every path. If
 *  the mixer throws, mixing is disabled for the rest of the recording and
 *  the raw mic frame is forwarded: a broken/silent native source must never
 *  take the microphone down with it. */
function handleMicFrame(input: Float32Array): void {
  if (!useRecordingStore.getState().isRecording) return;
  if (!micFrameMarked) {
    micFrameMarked = true;
    mark('first_mic_frame', { dbfs: frameDbfs(input) });
  }
  let frame = input;
  if (nativeCaptureRunning && nativeMixer) {
    try {
      frame = nativeMixer.mixInto(input);
    } catch (err) {
      nativeMixer = null;
      frame = input;
      if (!mixerFailureLogged) {
        mixerFailureLogged = true;
        console.error('[record] native mixer failed, continuing with the microphone only:', err);
      }
    }
  }
  pcm.push(frame);
  if (pcm.samples >= chunkSamples) flushPcmBuffer();
}

function buildSourceLabel(mic: boolean, nativeName: string | null, tab: boolean): string {
  const parts: string[] = [];
  if (mic) parts.push('Mic');
  if (nativeName) parts.push(nativeName);
  if (tab) parts.push('Tab');
  return parts.join(' + ') || 'Mic';
}

function stopPing(): void {
  if (pingTimer) { clearInterval(pingTimer); pingTimer = null; }
}

function startPing(): void {
  stopPing();
  pingTimer = setInterval(() => {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: 'ping' }));
  }, WS_PING_INTERVAL);
}

function connectWS(t: Take): void {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) return;
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  // The OWNING session id rides the URL — the backend keys its speaker
  // profiles by it, and a watchdog reconnect must come back to the same
  // session even if the user is viewing a different one by then. So does
  // the engine the recording actually runs: config already names the engine
  // a live switch is still downloading, and a reconnect that followed config
  // would load it past the download gate. The take id marks a reconnect of
  // this recording rather than a new one.
  const openedOn = activeBackend;
  const wsUrl =
    `${protocol}//${window.location.host}/ws?session_id=${encodeURIComponent(t.sessionId)}` +
    `&backend=${encodeURIComponent(openedOn)}&take=${encodeURIComponent(t.takeId)}`;
  const newWs = new WebSocket(wsUrl);
  ws = newWs;
  const owed = new Set<number>();
  owedTranslations.set(newWs, owed);
  // Sticky source language for Apple translation: talk is overwhelmingly
  // mono-language, so a chunk that arrives without a language ID (Parakeet
  // never has one; low-confidence LID omits it) reuses the last identified
  // one instead of asking the OS to auto-detect. Auto-detect on a short
  // utterance is what made macOS pop its "can't determine language" /
  // download sheet mid-recording. Scoped per connection: a new recording
  // starts fresh.
  let lastLanguage = '';
  let numbered = false;
  // This socket's run on the model banner. The user can dismiss the
  // server-driven "loading into memory" banner: a native MLX load can't be
  // aborted mid-flight, so the socket stops re-showing its ramp until the
  // next load starts or this one finishes.
  const banner = useUIStore.getState().openModelBanner('recording');
  let bannerDismissed = false;
  newWs.onopen = () => {
    useRecordingStore.getState().setConnected(true);
    startPing();
    mark('socket_open');
    // Tell the server the Translate dropdown state and whether this client
    // can run Apple's on-device translator — the server resolves who
    // translates each utterance from these.
    newWs.send(
      JSON.stringify({
        type: 'set_translate',
        mode: useSettingsStore.getState().config.translateMode,
        target: useSettingsStore.getState().config.translateTarget,
        apple_available: isNativeTranslationAvailable(),
      }),
    );
    // The participant count (0, automatic, is sent too: the server keeps a
    // session's count between takes) and the highest speaker number the
    // transcript shows, which a restarted server numbers on from.
    const speakerCount = useRecordingStore.getState().speakerCount;
    const labelsUsed = highestSpeakerNumber(t.store.getState());
    newWs.send(JSON.stringify({ type: 'set_speakers', count: speakerCount, labels_used: labelsUsed }));
    // A live switch whose gate finished while this socket was connecting.
    if (engineOf(activeBackend) !== engineOf(openedOn)) {
      newWs.send(JSON.stringify({ type: 'set_model', backend: activeBackend }));
    }
    // A Stop that waited for this reconnect: its queued audio, then `stop`.
    if (stopping?.sock === newWs) stopping.sendStop();
  };
  newWs.onmessage = (event: MessageEvent) => {
    try {
      const msg: Record<string, unknown> = JSON.parse(event.data as string);
      if (msg.type === 'transcript') {
        // A finalized sentence: commit it and clear the live draft. A
        // socket's first one tells whether the server kept its numbering.
        if (typeof msg.chunk_id === 'number' && !numbered) {
          numbered = true;
          followNumbering(t, msg.chunk_id);
        }
        const chunkId = typeof msg.chunk_id === 'number' ? storeChunkId(t, msg.chunk_id) : undefined;
        const language = typeof msg.language === 'string' ? msg.language : undefined;
        onTranscriptResult(
          t,
          String(msg.text ?? ''),
          String(msg.speaker ?? 'Speaker 1'),
          chunkId,
          msg.translating === true,
          msg.overlap === true,
        );
        // The server resolved this chunk's translator; translate_via 'apple'
        // means this client runs it through the shell's on-device bridge and
        // fills the same per-chunk pending slot a model decode would. A chunk
        // without a language ID reuses the recording's last identified one
        // (sticky, see above); an empty source only reaches the shell before
        // any language was ever identified, and the shell then detects it
        // on-device rather than letting the OS prompt.
        if (language) lastLanguage = language;
        if (msg.translating === true && msg.translate_via !== 'apple' && chunkId !== undefined) {
          owed.add(chunkId);
        }
        if (msg.translate_via === 'apple' && chunkId !== undefined) {
          const target = typeof msg.translate_target === 'string' ? msg.translate_target : 'en';
          void translateNative(String(msg.text ?? ''), language ?? lastLanguage, target).then(
            (line) => {
              // Bound to this take, not to whoever records when the promise
              // settles: the first request can wait on the OS model download,
              // long after stop. The runtime autosave only watches segment
              // count and speaker names, so the late line saves itself.
              t.store.getState().applyTranslation(chunkId, line, target);
              useSessionStore.getState().debouncedSave(t.sessionId);
            },
          );
        }
        t.store.getState().setInterimText('');
      } else if (msg.type === 'translation') {
        // Translation companion line for an earlier chunk (a model decode on
        // the server). Empty text still clears that chunk's pending marker.
        if (typeof msg.chunk_id === 'number') {
          const chunkId = storeChunkId(t, msg.chunk_id);
          owed.delete(chunkId);
          t.store.getState().applyTranslation(
            chunkId,
            String(msg.text ?? ''),
            typeof msg.target === 'string' ? msg.target : 'en',
          );
        }
      } else if (msg.type === 'session_ended') {
        // The server's answer to stop: every final and translation it had
        // for this take has been sent.
        if (stopping?.sock === newWs) stopping.settle();
      } else if (msg.type === 'speaker_update') {
        // Diarization re-clustered and corrected some earlier labels.
        const updates = (Array.isArray(msg.updates) ? msg.updates : []) as {
          chunk_id: number;
          speaker: string;
        }[];
        t.store.getState().applySpeakerUpdates(
          updates
            .filter((u) => typeof u?.chunk_id === 'number')
            .map((u) => ({ chunk_id: storeChunkId(t, u.chunk_id), speaker: u.speaker })),
        );
      } else if (msg.type === 'speaker_error') {
        // Speaker labelling failed on the server: the sentences keep their
        // provisional labels, and the user is told why.
        useUIStore.getState().addToast({
          type: 'error',
          message: `Speaker labels stopped: ${String(msg.message ?? 'unknown error')}`,
          duration: 10000,
          key: 'recording-speaker-error',
          source: 'recording',
        });
      } else if (msg.type === 'speaker_named') {
        // The voiceprint gallery recognised somebody who has been recorded
        // before: apply their stored name the same way a manual rename does.
        const names = (msg.names ?? {}) as Record<string, string>;
        for (const [label, name] of Object.entries(names)) {
          if (label && name) t.store.getState().renameSpeaker(label, name);
        }
      } else if (msg.type === 'transcript_split') {
        // The server labels each sentence after sending it; this one held
        // a speaker handover, so it is replaced by one chunk per turn.
        const parts = (Array.isArray(msg.parts) ? msg.parts : []) as {
          chunk_id: number;
          text: string;
          speaker: string;
        }[];
        if (typeof msg.chunk_id === 'number') {
          t.store.getState().splitChunk(
            storeChunkId(t, msg.chunk_id),
            parts
              .filter((p) => typeof p?.chunk_id === 'number' && typeof p.text === 'string')
              .map((p) => ({
                chunk_id: storeChunkId(t, p.chunk_id),
                text: p.text,
                speaker: String(p.speaker ?? 'Speaker 1'),
              })),
          );
        }
      } else if (msg.type === 'interim') {
        // Parakeet's growing word-by-word draft of the utterance in progress.
        t.store.getState().setInterimText(String(msg.text ?? ''));
      } else if (msg.type === 'model_loading') {
        // Local mode (or after a live switch's download): the selected engine
        // is loading into memory. Drive the banner; 'ready' auto-hides.
        const stage = String(msg.stage ?? 'loading') as 'start' | 'loading' | 'ready';
        // A fresh load re-arms the banner even if the last one was dismissed.
        if (stage === 'start') bannerDismissed = false;
        // Once dismissed, let the (uncancelable) native load finish silently
        // rather than letting the ramp re-open the banner on every tick.
        if (bannerDismissed && stage !== 'ready') return;
        banner.show({
          label: String(msg.label ?? 'Model'),
          progress: typeof msg.progress === 'number' ? msg.progress : 0,
          stage,
          // A native model load (MLX from_pretrained / first decode) can't be
          // interrupted mid-flight, so Cancel here only hides the banner: the
          // load finishes in the background and transcripts start once it's
          // done. The long, genuinely-cancelable part — the multi-GB download —
          // is gated BEFORE this on the record-start / live-switch path.
          onCancel:
            stage === 'ready'
              ? undefined
              : () => {
                  bannerDismissed = true;
                  banner.clear();
                },
        });
        if (stage === 'ready') bannerDismissed = false;
      } else if (msg.type === 'model_unloaded') {
        // The outgoing engine was freed on switch: clear its stale banner
        // (only the recording's own, never another flow's download).
        bannerDismissed = false;
        banner.clear();
      }
    } catch { /* ignore */ }
  };
  newWs.onclose = () => {
    abandonOwed(t, newWs);
    // An old socket closing late must not mark a newer one disconnected.
    if (ws === newWs) {
      ws = null;
      useRecordingStore.getState().setConnected(false);
      stopPing();
    }
    if (stopping?.sock === newWs) stopping.settle();
  };
  newWs.onerror = () => { newWs.close(); };
}

function stopWatchdog(): void {
  if (watchdogTimer) { clearInterval(watchdogTimer); watchdogTimer = null; }
}

function startWatchdog(): void {
  stopWatchdog();
  watchdogTimer = setInterval(() => {
    if (!useRecordingStore.getState().isRecording || !take) return;
    if (!ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING) connectWS(take);
  }, WATCHDOG_INTERVAL);
}

async function start(sessionId: string): Promise<void> {
  const pressedAt = performance.now();
  // A stopped take keeps the slot until the server has sent its last final
  // (normally well under a second): start right after it, not never.
  if (stopSettled) await stopSettled;
  const rec = useRecordingStore.getState();
  if (rec.recordingSessionId) return; // one mic, one recording
  if (modelGateActive) return; // already downloading the models for a start

  // The 3-active-sessions ceiling counts recording as an activity.
  if (countActiveSessions(sessionId) >= MAX_ACTIVE_SESSIONS) {
    useUIStore.getState().addToast({
      type: 'error',
      message: `${MAX_ACTIVE_SESSIONS} sessions are already active. Stop one before starting a recording.`,
      duration: 5000,
      key: 'parallel-cap',
      source: 'recording',
    });
    return;
  }

  // The speech models this session needs (active ASR engine + speaker
  // encoder) must be on disk BEFORE the mic and websocket open — otherwise
  // the websocket blocks silently while the server downloads gigabytes.
  // Installed: one cheap status GET and we fall straight through. Missing:
  // the gate downloads with a progress banner and resolves 'ready' so the
  // recording continues without a second click; on cancel or error nothing
  // was started yet, so the record button is simply idle again. The
  // server-side lazy download stays as the fallback.
  modelGateActive = true;
  try {
    if ((await ensureRecordingModels()) !== 'ready') return;
  } finally {
    modelGateActive = false;
  }
  // The wait can be minutes long — make sure nothing else grabbed the mic.
  if (useRecordingStore.getState().recordingSessionId) return;

  // This start goes ahead: its marks count from the press of Record, and
  // from here a Stop can land while it awaits its sources.
  const attempt = startGuard.begin();
  markOrigin = pressedAt;
  pendingMarks = [];
  micFrameMarked = false;
  nativeAudioMarked = false;
  audioSendMarked = false;
  mark('models_ready');

  const transcript = getTranscriptionStore(sessionId);
  const prev = finishedTakes.get(sessionId);
  const nextId = Math.max(nextChunkId(transcript.getState()), prev?.nextId ?? 0);
  // Start on the previous take's numbering; the socket's first transcript
  // moves the base on if the server restarted it (see followNumbering).
  const t: Take = {
    sessionId,
    takeId: crypto.randomUUID(),
    store: transcript,
    chunkBase: prev?.chunkBase ?? nextId,
    nextId,
    opened: false,
  };
  take = t;
  rec.setRecordingSession(sessionId);

  pcm.clear();
  // Size chunks for whichever backend is active at start; a live engine
  // switch updates this via the whisper-set-model event. The gate above
  // already ensured this engine's weights are on disk, so it's the engine
  // the server will actually run — record it for live-switch bookkeeping.
  activeBackend = useSettingsStore.getState().config.transcriptionBackend;
  chunkSamples = chunkSamplesForBackend(activeBackend);

  useUIStore.getState().showTranscript();
  rec.setRecording(true);
  connectWS(t);

  try {
    // ── Source plan ──────────────────────────────────────────────────
    // Three modes: mic only (default), mic + native source (mixed), or
    // native source only. The native source is the shell's Core Audio
    // process tap (system audio or one app); the mic can only be off
    // when a native source stands in for it.
    const armed = useRecordingStore.getState();
    const nativeSel = armed.nativeSource;
    const nativeWanted = !!nativeSel && isNativeAudioAvailable();
    const micWanted = armed.micEnabled || !nativeWanted;

    // Inside the Mac app the shell opens the microphone directly (voice
    // processing off), in well under a second and at full level from the
    // first buffer; see nativeMicSource.ts. It opens FIRST so that in mixed
    // mode the mic clock is running before system audio arrives, and the
    // mixer never builds a start-up backlog it would have to drop.
    if (micWanted && isNativeMicAvailable()) {
      const device = await attempt.hold(
        acquireNativeMic(RECORDER_MIC_OWNER, {
          onAudio: (samples) => handleMicFrame(samples),
          onError: handleNativeMicError,
          onStopped: () => {
            nativeMicRunning = false;
          },
        }),
        () => void releaseNativeMic(RECORDER_MIC_OWNER),
      );
      nativeMicRunning = true;
      mark('mic_ready', { device, source: 'native mic' });
    }

    // System or app audio next: its failure modes (TCC denial, app quit)
    // degrade a mixed recording to the mic. A browser opens its mic after
    // this, so there the samples buffer in the mixer until the worklet
    // starts pulling them.
    let nativeName: string | null = null;
    if (nativeWanted && nativeSel) {
      try {
        const pid = await attempt.hold(resolveNativePid(nativeSel));
        nativeMixer = micWanted ? new NativeAudioMixer() : null;
        mixerFailureLogged = false;
        await attempt.hold(
          startNativeCapture(
            pid,
            {
              onAudio: handleNativeAudio,
              onError: handleNativeError,
              onWarning: handleNativeWarning,
              onStopped: () => {
                nativeCaptureRunning = false;
                useRecordingStore.getState().setNativeLevel(0);
              },
            },
            // App captures re-resolve by bundle id in the shell too (the pid
            // may be stale, and one app can span several audio processes).
            pid >= 0 ? nativeSel.bundleID : undefined,
          ),
          () => void stopNativeCapture(),
        );
        nativeCaptureRunning = true;
        nativeName = nativeSel.name;
        mark('native_started', { source: nativeSel.name });
      } catch (err) {
        if (err instanceof StartCancelled) throw err;
        nativeMixer = null;
        mark('native_failed', { error: err instanceof Error ? err.message : String(err) });
        // Native-only: no other source can carry the recording.
        if (!micWanted) throw err;
        // Mixed: degrade to mic-only and say so — the message from the
        // shell is actionable (System Settings path on TCC denial).
        const detail = err instanceof Error ? err.message : String(err);
        useUIStore.getState().addToast({
          type: 'error',
          message: `Native audio source unavailable — recording with microphone only. ${detail}`,
          duration: 8000,
          source: 'recording',
        });
      }
    }

    let tabMixed = false;
    if (micWanted && !nativeMicRunning) {
      // Refcounted acquisition — if the chat-input mic is already running,
      // this returns the same MediaStream + AudioContext so both pipelines
      // tap one device instead of fighting for it. Nothing to release after
      // a Stop: stop() let go of the owner, and the store stops a stream
      // that lands with no owner.
      const { stream: micStream, context } = await attempt.hold(rec.acquireMic('header-recorder'));
      mark('mic_ready', { device: micStream.getAudioTracks()[0]?.label ?? '', source: 'webkit mic' });

      // Vite BASE_URL so the worklet resolves in dev ('/') and prod
      // ('/static/dist/') — hardcoding '/pcm-processor.js' hits the SPA
      // fallback in prod and gets index.html back.
      await attempt.hold(context.audioWorklet.addModule(`${import.meta.env.BASE_URL}pcm-processor.js`));
      // Explicit mono: any stereo source (e.g. tab audio) is downmixed
      // (L+R) into channel 0 rather than having its right channel dropped,
      // since the worklet only forwards channel 0.
      workletNode = new AudioWorkletNode(context, 'pcm-processor', {
        channelCount: 1,
        channelCountMode: 'explicit',
        channelInterpretation: 'speakers',
      });

      workletNode.port.onmessage = (e: MessageEvent<Float32Array>) => handleMicFrame(e.data);

      // Mic source — if the user set up an OS-level aggregate device
      // (BlackHole + mic), this stream already mixes system audio in.
      context.createMediaStreamSource(micStream).connect(workletNode);

      // Optional Chrome-tab audio, armed from the source picker before
      // recording. Summed into the SAME worklet input as the mic, so the
      // websocket / VAD / ASR pipeline downstream is unchanged (one mono
      // stream) and speaker diarization separates the voices. The user's
      // headphones keep the tab audio from looping back through the mic.
      const tabStream = useRecordingStore.getState().tabStream;
      const tabTrack = tabStream?.getAudioTracks()[0] ?? null;
      if (tabStream && tabTrack && tabTrack.readyState === 'live') {
        tabSourceNode = context.createMediaStreamSource(tabStream);
        tabSourceNode.connect(workletNode);
        tabMixed = true;
        // "Stop sharing" ends the track — detach the dead source so it
        // doesn't linger in the graph for the rest of the recording.
        tabTrack.addEventListener('ended', () => {
          if (tabSourceNode) {
            tabSourceNode.disconnect();
            tabSourceNode = null;
          }
        });
      }

      workletNode.connect(context.destination);
      mark('worklet_ready');
    }
    // Native-only mode: no getUserMedia, no AudioContext, no worklet — the
    // shell's chunks feed the chunker directly (see handleNativeAudio), so
    // recording needs no microphone permission at all.

    useRecordingStore
      .getState()
      .setActiveSourceLabel(buildSourceLabel(micWanted, nativeName, tabMixed));

    startWatchdog();
  } catch (err) {
    // Stopped while opening a source: stop() already released this start's
    // sources and freed the slot, and a later start may own them by now.
    if (err instanceof StartCancelled) return;
    // Audio setup failed — getUserMedia denied, device gone, autoplay
    // policy, worklet load failure. Tear everything down so the next
    // click starts clean, and tell the user what actually happened.
    const detail = err instanceof Error ? err.message : String(err);
    console.error('[record] audio setup failed:', err);
    mark('start_failed', { error: detail });
    const errName = err instanceof DOMException ? err.name : '';
    const message =
      errName === 'NotAllowedError'
        ? 'Microphone access is blocked. Click the mic/lock icon in your ' +
          'browser address bar and allow the microphone for this site, then ' +
          'try again. (Embedded previews cannot access the microphone. ' +
          'open the app in your regular browser.)'
        : errName === 'NotFoundError'
          ? 'No microphone found. Connect or select an input device in your system sound settings.'
          : `Recording failed to start: ${detail}`;
    useUIStore.getState().addToast({ type: 'error', message, duration: 8000, source: 'recording' });
    releaseSources();
    freeSlot(t, ws);
  }
}

/** Let go of everything that keeps audio flowing: the socket's timers and
 *  every source (the worklet, the tab source, the shell's capture and
 *  microphone, the shared mic owner, the tab stream). The first step of
 *  stop() and of a start that failed. */
function releaseSources(): void {
  stopWatchdog();
  stopPing();
  // Detach our own worklet node — the only genuinely per-consumer piece.
  // The MediaStream/AudioContext are shared with dictation; releaseMic
  // only tears the device down when the LAST consumer lets go.
  if (workletNode) {
    workletNode.port.onmessage = null;
    workletNode.disconnect();
    workletNode = null;
  }
  if (tabSourceNode) {
    tabSourceNode.disconnect();
    tabSourceNode = null;
  }
  // Native capture: tell the shell to drain and destroy the tap. Chunks
  // that race in before onStopped are dropped by handleNativeAudio's
  // isRecording check.
  if (nativeCaptureRunning) {
    nativeCaptureRunning = false;
    void stopNativeCapture();
  }
  // The shell's mic: its last partial chunk races the stop like the
  // native chunks above and is dropped the same way.
  if (nativeMicRunning) {
    nativeMicRunning = false;
    void releaseNativeMic(RECORDER_MIC_OWNER);
  }
  nativeMixer = null;
  const rec = useRecordingStore.getState();
  rec.setNativeLevel(0);
  rec.setActiveSourceLabel(null);
  void rec.releaseMic('header-recorder');
  // The tab stream belongs to this recording only (not shared like the
  // mic), so tear it down here — the next recording re-arms it.
  rec.releaseTabAudio();
}

/** Give the recording slot back: close the take's socket, finish the take,
 *  and show no recording. The last step of stop() and of a failed start. */
function freeSlot(t: Take | null, sock: WebSocket | null): void {
  if (sock) {
    try { sock.close(); } catch { /* ignore */ }
  }
  if (ws === sock) ws = null;
  const rec = useRecordingStore.getState();
  rec.setConnected(false);
  rec.setRecording(false);
  rec.setRecordingSession(null);
  if (t) endTake(t);
}

function stop(): void {
  // A Stop also cancels a start still opening its sources (see start()).
  startGuard.cancel();
  if (stopping) return; // already stopped, waiting for the server's last final
  const owner = take;
  useRecordingStore.getState().setRecording(false);

  if (pcm.samples > 0) flushPcmBuffer();
  releaseSources();
  // Audio still queued was captured while the socket was down: reconnect
  // (for a bounded time) so it reaches the server before `stop` does.
  const unsent = owner !== null && pcm.samples > 0;
  if (unsent) connectWS(owner);

  // Settle the transcript before closing the socket. On stop the server
  // decodes the in-flight utterance (Whisper takes hundreds of ms
  // for a long tail, plus the speaker embed), drains queued translations,
  // then answers `session_ended` and closes. Quiet on the socket proves
  // nothing while that runs, so the take waits for the answer itself (or
  // the socket closing, or the deadline) before it commits and saves.
  const sock = ws;
  let resolveSettled = () => {};
  const finishUp = () => {
    if (owner) {
      const tStore = owner.store.getState();
      const draft = (tStore.interimText || '').trim();
      // A final replaces the draft and a backend withdraws a draft whose
      // utterance closed without one (an empty interim), so a draft still
      // showing here is words whose final was lost: the server never
      // answered, the socket closed first, or its final decode failed even
      // though it still sent session_ended. Keep the draft and flag it.
      if (draft) {
        const lastSeg = tStore.segments[tStore.segments.length - 1];
        const now = Date.now();
        tStore.addSegment({
          id: crypto.randomUUID(),
          text: draft,
          speaker: lastSeg?.speaker ?? 'Speaker 1',
          timestamp: now,
          edited: false,
        });
        useUIStore.getState().addToast({
          type: 'warning',
          message:
            'The transcription server did not finish the last sentence, so its ' +
            'live draft was saved instead. Check it for mistakes.',
          duration: 8000,
          source: 'recording',
        });
      }
      tStore.setInterimText('');
      if (sock) abandonOwed(owner, sock);
    }
    // Audio the reconnect could not deliver: say how much speech is missing.
    if (pcm.samples > 0) useUIStore.getState().addToast(unsentAudioToast(pcm.samples / SAMPLE_RATE));
    pcm.clear();

    freeSlot(owner, sock);
    stopping = null;
    stopSettled = null;

    // Synchronous save of the session that OWNS this recording, with every
    // final and translation line the server sent for it.
    // saveSession reports its own failure.
    if (owner) useSessionStore.getState().saveSession(owner.sessionId);
    resolveSettled();
  };

  if (owner && sock && (unsent || sock.readyState === WebSocket.OPEN)) {
    let done = false;
    let deadline = 0;
    const settle = () => {
      if (done) return;
      done = true;
      clearTimeout(deadline);
      finishUp();
    };
    const sendStop = () => {
      clearTimeout(deadline);
      deadline = window.setTimeout(settle, STOP_SETTLE_DEADLINE_MS);
      try {
        flushPcmBuffer();
        sock.send(JSON.stringify({ type: 'stop' }));
      } catch {
        settle();
      }
    };
    stopping = { sock, settle, sendStop };
    stopSettled = new Promise<void>((resolve) => { resolveSettled = resolve; });
    if (sock.readyState === WebSocket.OPEN) sendStop();
    else deadline = window.setTimeout(settle, STOP_RECONNECT_DEADLINE_MS);
  } else {
    finishUp();
  }
}

/** Live engine switch while recording: gate the new engine's weights (the
 *  shared download banner + Cancel), then hand the open socket over to it.
 *  On cancel or download failure the recording stays on the current engine
 *  and the header select is put back to match, so the UI never claims an
 *  engine the server isn't actually running. */
async function switchBackendLive(backend: string): Promise<void> {
  if (liveSwitchActive) return; // one switch at a time
  const previous = activeBackend;
  if (engineOf(backend) === engineOf(previous)) return; // no real change
  liveSwitchActive = true;
  try {
    // config.transcriptionBackend is already `backend` (the header select set
    // it before dispatching the event), so the gate targets the new engine's
    // weights plus the speaker encoder.
    const result = await ensureRecordingModels();
    if (result !== 'ready') {
      // Cancelled or failed — keep the engine we're on and reflect that in the
      // header select / config so they match the server.
      revertBackend(previous);
      return;
    }
    // Recording may have stopped during a long download (the next start
    // reads config itself).
    if (!useRecordingStore.getState().isRecording) return;
    chunkSamples = chunkSamplesForBackend(backend);
    activeBackend = backend;
    // A socket that is down right now reconnects on activeBackend.
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'set_model', backend }));
    }
  } finally {
    liveSwitchActive = false;
  }
}

/** Put config / the header select back to `backend` (the engine actually
 *  running) after a live switch was cancelled or its download failed. The
 *  in-memory update flips the select back immediately; the PUT persists it. */
function revertBackend(backend: string): void {
  if (engineOf(useSettingsStore.getState().config.transcriptionBackend) === engineOf(backend)) {
    return; // already matches — nothing to revert
  }
  activeBackend = backend;
  chunkSamples = chunkSamplesForBackend(backend);
  useSettingsStore.getState().updateConfig({ transcriptionBackend: backend });
  put('/api/config', { transcription_backend: backend }).catch((err: unknown) => {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Could not save the transcription engine; the next start may use the other one: ${err instanceof Error ? err.message : String(err)}`,
    });
  });
}

export const recordingController = { start, stop };

let eventsInitialized = false;

/** Window-event wiring (start/stop from welcome cards, live backend
 *  switch, participant hint). Called once from AppShell. */
export function initRecordingControllerEvents(): void {
  if (eventsInitialized) return;
  eventsInitialized = true;

  // Start from elsewhere (welcome card). Must be dispatched synchronously
  // inside a user gesture so mic acquisition keeps the user activation.
  window.addEventListener('whisper-start-recording', () => {
    if (useRecordingStore.getState().isRecording) return;
    let sid = useSessionStore.getState().currentSessionId;
    if (!sid) sid = useSessionStore.getState().createSession();
    void start(sid);
  });

  // Live model switch from the transcript panel or Settings (same event).
  window.addEventListener('whisper-set-model', (e: Event) => {
    const backend = (e as CustomEvent<{ backend?: string }>).detail?.backend ?? 'whisper';
    // Idle (not recording): the model just changed in config; the next
    // start() gates its weights with the download banner. Keep the chunk
    // cadence and the tracked model in sync for that start. A recording whose
    // socket is momentarily down is not idle: its reconnect opens on
    // activeBackend, so the switch still goes through the gate.
    if (!useRecordingStore.getState().isRecording) {
      activeBackend = backend;
      chunkSamples = chunkSamplesForBackend(backend);
      return;
    }
    // Recording: the new model's weights must be on disk BEFORE the server
    // switches to it — otherwise the server downloads gigabytes silently (no
    // banner, socket appears to stall) or shows a memory-load ramp stuck at
    // 90%. Gate the download with the same banner + Cancel as record-start,
    // then relay set_model.
    void switchBackendLive(backend);
  });

  // Translate dropdown from the transcript panel or Settings. Config
  // persistence is the dispatcher's job; a live socket just needs the relay
  // (the server seeds from config at connect for sockets opened later).
  window.addEventListener('whisper-set-translate', (e: Event) => {
    const detail = (e as CustomEvent<{ mode?: string; target?: string }>).detail ?? {};
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(
        JSON.stringify({
          type: 'set_translate',
          mode: detail.mode ?? 'off',
          target: detail.target ?? 'en',
          apple_available: isNativeTranslationAvailable(),
        }),
      );
    }
  });

  // Participant-count hint: the panel keeps it in recordingStore (read at
  // connect by sockets opened later); an open socket gets it relayed live.
  window.addEventListener('whisper-set-speakers', (e: Event) => {
    const count = (e as CustomEvent<{ count?: number }>).detail?.count ?? 0;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'set_speakers', count }));
    }
  });
}
