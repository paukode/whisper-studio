import { create } from 'zustand';

const MIC_SAMPLE_RATE = 16000;

/** getUserMedia constraints used by every consumer of the shared mic.
 *
 *  Kept permissive (echoCancellation/noiseSuppression OFF) so the
 *  documented system-audio aggregate-device workflow (see comment at
 *  the top of Header.tsx) keeps working. The Web Audio API's processed
 *  flags would re-route the stream through the browser's voice-isolation
 *  pipeline, which strips the loopback audio that aggregate devices feed
 *  in. The chat-input mic is happy with this same setting — voice
 *  recognition tolerates raw audio fine. */
const MIC_CONSTRAINTS: MediaStreamConstraints = {
  audio: {
    channelCount: 1,
    sampleRate: MIC_SAMPLE_RATE,
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: true,
  },
};

/** An armed native (shell-captured) audio source. pid -1 = whole-system
 *  audio; otherwise one specific app. App pids go stale across relaunches,
 *  so the recording controller re-resolves by bundleID at start(). */
export interface NativeSourceSelection {
  pid: number;
  name: string;
  bundleID?: string;
}

/** The sources a live take actually captures. */
export interface TakeSources {
  mic: boolean;
  native: NativeSourceSelection | null;
  tab: boolean;
}

const CAPTURE_PREF_KEY = 'whisper-native-capture-source';

/** RMS above this counts as "the native source is audibly producing sound"
 *  (~ -54 dBFS). Drives the live dots in the header and the source menu. */
export const NATIVE_LEVEL_ACTIVE_THRESHOLD = 0.002;

/** Quantize a raw RMS so repeated near-identical chunks don't re-render
 *  every subscriber 5-10 times a second. 0.001 steps keep resolution below
 *  the activity threshold while still deduplicating steady levels. */
function quantizeLevel(level: number): number {
  if (!Number.isFinite(level) || level <= 0) return 0;
  return Math.round(Math.min(level, 1) * 1000) / 1000;
}

interface CapturePrefs {
  nativeSource: NativeSourceSelection | null;
  micEnabled: boolean;
}

function loadCapturePrefs(): CapturePrefs {
  try {
    const raw = localStorage.getItem(CAPTURE_PREF_KEY);
    if (!raw) return { nativeSource: null, micEnabled: true };
    const parsed = JSON.parse(raw) as Partial<CapturePrefs>;
    const src = parsed.nativeSource;
    const nativeSource =
      src && typeof src.pid === 'number' && typeof src.name === 'string'
        ? {
            pid: src.pid,
            name: src.name,
            ...(typeof src.bundleID === 'string' ? { bundleID: src.bundleID } : {}),
          }
        : null;
    // Never restore a "no sources at all" state: mic can only be off while
    // a native source stands in for it.
    const micEnabled = parsed.micEnabled === false && nativeSource !== null ? false : true;
    return { nativeSource, micEnabled };
  } catch {
    return { nativeSource: null, micEnabled: true };
  }
}

function saveCapturePrefs(prefs: CapturePrefs): void {
  try {
    localStorage.setItem(CAPTURE_PREF_KEY, JSON.stringify(prefs));
  } catch {
    // localStorage unavailable — selection just won't persist.
  }
}

export interface RecordingState {
  isRecording: boolean;
  isConnected: boolean;
  /** Which session OWNS the live recording. Recording is decoupled from
   *  the viewed session: transcripts route here, the header shows a
   *  jump chip when this differs from currentSessionId, and stop/save
   *  always target this session. Null when idle. */
  recordingSessionId: string | null;
  micStream: MediaStream | null;
  audioContext: AudioContext | null;
  /** Optional Chrome/Edge tab-audio stream, armed from the source picker
   *  (CaptureSourceMenu) before recording via getDisplayMedia. The
   *  recording controller mixes it into the same mono worklet input as
   *  the mic at start(). Null when only the mic is captured. */
  tabStream: MediaStream | null;
  /** Armed native (shell) audio source: system audio or one app. Selected in
   *  CaptureSourceMenu, consumed by the recording controller at start().
   *  Persisted to localStorage. Null = no native source. */
  nativeSource: NativeSourceSelection | null;
  /** Whether the microphone participates in the next recording. Only
   *  allowed to be false while a native source is armed ("native only"
   *  mode — start() then skips getUserMedia entirely). */
  micEnabled: boolean;
  /** Human-readable description of the LIVE recording's sources (e.g.
   *  "Mic + Zoom"), set by the recording controller at start and shown in
   *  the header's recording indicator. Null when idle. */
  activeSourceLabel: string | null;
  /** The sources the LIVE take captures, filled in by the recording
   *  controller as it acquires each one and cleared when the take releases
   *  them; null when idle. The armed preferences (nativeSource, micEnabled)
   *  describe the next take and can differ from this: a native source the
   *  Mac cannot capture at start leaves the microphone in its place, and a
   *  capture helper that gets ready later changes only the next take. The
   *  capture picker's active indicators read this during a take. */
  takeSources: TakeSources | null;
  /** Live RMS level ([0, 1], quantized) of the NATIVE capture, fed by the
   *  recording controller from the shell's per-chunk rms. 0 when idle or
   *  when the native source is silent. Drives the activity indicators. */
  nativeLevel: number;
  /** Diarization participant-count hint from the transcript panel's
   *  Speakers dropdown; 0 means automatic estimation. Held here, not in the
   *  panel, because hiding the transcript unmounts the panel while the
   *  recording controller keeps sending this value to the server. */
  speakerCount: number;
  // Actions
  setRecording: (recording: boolean) => void;
  setRecordingSession: (sessionId: string | null) => void;
  setConnected: (connected: boolean) => void;
  /** Arm/disarm the native source. Disarming forces the mic back on so the
   *  next recording always has at least one source. */
  setNativeSource: (source: NativeSourceSelection | null) => void;
  /** Toggle mic participation. Turning it off is ignored unless a native
   *  source is armed. */
  setMicEnabled: (enabled: boolean) => void;
  setActiveSourceLabel: (label: string | null) => void;
  /** Start (an object) or end (null) the live take's source record. */
  setTakeSources: (sources: TakeSources | null) => void;
  /** Change part of the live take's source record; no-op when idle. */
  updateTakeSources: (patch: Partial<TakeSources>) => void;
  /** Update the live native-capture level (no-op when the quantized value
   *  is unchanged, so chunk-rate calls don't thrash subscribers). */
  setNativeLevel: (level: number) => void;
  setSpeakerCount: (count: number) => void;
  /** Capture a browser tab's audio (Chrome/Edge only). Requests display
   *  media WITH video so Chrome offers the "Also share tab audio"
   *  checkbox, then keeps only the audio track. Rejects with
   *  `Error('unsupported')` when getDisplayMedia is missing, or
   *  `Error('no-audio')` when the user shared a tab but not its audio. */
  acquireTabAudio: () => Promise<MediaStream>;
  /** Stop and drop the armed tab-audio stream. No-op when none is armed. */
  releaseTabAudio: () => void;
  cleanup: () => void;
  /** Refcounted acquisition of the shared mic stream + AudioContext.
   *
   *  Pass a stable owner key (e.g. ``"header-recorder"`` or
   *  ``"chat-input-mic"``) — each owner adds 1 to the refcount. Calling
   *  twice with the same owner is a no-op (returns the same instances).
   *  The first call lazily opens the device with `getUserMedia`; later
   *  calls return the same instances synchronously after the first
   *  promise resolves.
   *
   *  Each consumer should construct its own AudioWorkletNode hanging
   *  off the shared MediaStream — the source can have multiple
   *  connections, so two transcribers can read the same audio without
   *  fighting the OS for device exclusivity. */
  acquireMic: (owner: string) => Promise<{ stream: MediaStream; context: AudioContext }>;
  /** Drops the owner's refcount. When the count hits zero the tracks
   *  are stopped and the AudioContext is closed; when the device is still
   *  opening, the open stops them as it lands. */
  releaseMic: (owner: string) => Promise<void>;
}

interface MicPair {
  stream: MediaStream;
  context: AudioContext;
}

// Module-level shared state. Lives outside the zustand `set` because
// it's reference-counted and we want a single instance no matter how
// many `useRecordingStore` subscribers React mounts.
//
// One device open at a time: `_micPromise` is the open from the first
// owner's getUserMedia until the last owner lets go. An owner that arrives
// while it is still resolving shares it (also after every earlier owner
// released mid-open), so a second getUserMedia never runs beside a pending
// one and every stream that opens has exactly one place that stops it.
let _micPromise: Promise<MicPair> | null = null;
const _owners = new Set<string>();

function closeMicPair({ stream, context }: MicPair): Promise<void> {
  stream.getTracks().forEach((track) => track.stop());
  if (context.state === 'closed') return Promise.resolve();
  return context.close().catch(() => {
    // Already closed elsewhere: ignore.
  });
}

async function openMicPair(): Promise<MicPair> {
  const stream = await navigator.mediaDevices.getUserMedia(MIC_CONSTRAINTS);
  try {
    return { stream, context: new AudioContext({ sampleRate: MIC_SAMPLE_RATE }) };
  } catch (err) {
    // The device is open but unusable: stop it, nobody will ever own it.
    stream.getTracks().forEach((track) => track.stop());
    throw err;
  }
}

export const useRecordingStore = create<RecordingState>()((set, get) => ({
  isRecording: false,
  isConnected: false,
  recordingSessionId: null,
  micStream: null,
  audioContext: null,
  tabStream: null,
  ...loadCapturePrefs(),
  activeSourceLabel: null,
  takeSources: null,
  nativeLevel: 0,
  speakerCount: 0,

  setRecording: (recording: boolean) => {
    set({ isRecording: recording });
  },

  setRecordingSession: (sessionId: string | null) => {
    set({ recordingSessionId: sessionId });
  },

  setConnected: (connected: boolean) => {
    set({ isConnected: connected });
  },

  setNativeSource: (source: NativeSourceSelection | null) => {
    const micEnabled = source ? get().micEnabled : true;
    set({ nativeSource: source, micEnabled });
    saveCapturePrefs({ nativeSource: source, micEnabled });
  },

  setMicEnabled: (enabled: boolean) => {
    const { nativeSource } = get();
    // Mic off is only meaningful while a native source stands in for it.
    const micEnabled = enabled || !nativeSource;
    set({ micEnabled });
    saveCapturePrefs({ nativeSource, micEnabled });
  },

  setActiveSourceLabel: (label: string | null) => {
    set({ activeSourceLabel: label });
  },

  setTakeSources: (sources: TakeSources | null) => {
    set({ takeSources: sources });
  },

  updateTakeSources: (patch: Partial<TakeSources>) => {
    const current = get().takeSources;
    if (current) set({ takeSources: { ...current, ...patch } });
  },

  setNativeLevel: (level: number) => {
    const quantized = quantizeLevel(level);
    if (get().nativeLevel !== quantized) set({ nativeLevel: quantized });
  },

  setSpeakerCount: (count: number) => {
    set({ speakerCount: count });
  },

  acquireTabAudio: async () => {
    const md = navigator.mediaDevices;
    if (!md || typeof md.getDisplayMedia !== 'function') {
      throw new Error('unsupported');
    }
    // video:true is required for Chrome/Edge to offer the "Also share tab
    // audio" checkbox — audio-only getDisplayMedia is not accepted. We
    // drop the video track the moment we have the stream and keep audio.
    const display = await md.getDisplayMedia({ video: true, audio: true });
    display.getVideoTracks().forEach((track) => track.stop());
    const audioTracks = display.getAudioTracks();
    if (audioTracks.length === 0) {
      display.getTracks().forEach((track) => track.stop());
      throw new Error('no-audio');
    }
    const tabStream = new MediaStream(audioTracks);
    // Chrome's "Stop sharing" toolbar (or the picker's own stop) ends the
    // track — mirror that into state so the picker updates and any live
    // recording mix drops the source.
    audioTracks[0].addEventListener('ended', () => {
      if (get().tabStream === tabStream) set({ tabStream: null });
    });
    set({ tabStream });
    return tabStream;
  },

  releaseTabAudio: () => {
    const { tabStream } = get();
    if (tabStream) {
      tabStream.getTracks().forEach((track) => track.stop());
      set({ tabStream: null });
    }
  },

  cleanup: () => {
    const { micStream, audioContext, tabStream } = get();

    // Stop all tracks on the mic stream
    if (micStream) {
      micStream.getTracks().forEach((track) => track.stop());
    }

    // Stop the optional tab-audio stream too.
    if (tabStream) {
      tabStream.getTracks().forEach((track) => track.stop());
    }

    // Close the audio context
    if (audioContext && audioContext.state !== 'closed') {
      audioContext.close().catch(() => {
        // Ignore errors when closing audio context (may already be closed)
      });
    }

    // cleanup() is a "force-tear-down everything" operation, so it also
    // empties the owner set. Otherwise a stale owner could prevent the
    // next acquireMic() from re-initializing on the next start.
    _owners.clear();
    _micPromise = null;

    // nativeSource/micEnabled survive: they are armed preferences, not
    // live resources (the controller owns starting/stopping the capture).
    set({
      isRecording: false,
      isConnected: false,
      recordingSessionId: null,
      micStream: null,
      audioContext: null,
      tabStream: null,
      activeSourceLabel: null,
      takeSources: null,
      nativeLevel: 0,
    });
  },

  acquireMic: async (owner: string) => {
    _owners.add(owner);

    let opening = _micPromise;
    if (!opening) {
      const open = openMicPair();
      opening = open;
      _micPromise = open;
      // Registered before any owner awaits the open, so it runs first: the
      // pair is in state by the time acquireMic returns it.
      open.then(
        (pair) => {
          if (_micPromise === open && _owners.size > 0) {
            set({ micStream: pair.stream, audioContext: pair.context });
            return;
          }
          // Every owner let go while the device was opening (or cleanup()
          // dropped this open): no release will ever reach this stream.
          if (_micPromise === open) _micPromise = null;
          void closeMicPair(pair);
        },
        () => {
          // Open failed: the next acquire retries from scratch.
          if (_micPromise === open) _micPromise = null;
        },
      );
    }

    try {
      return await opening;
    } catch (err) {
      // Drop our owner so the refcount doesn't lock the store into a
      // broken state.
      _owners.delete(owner);
      throw err;
    }
  },

  releaseMic: async (owner: string) => {
    if (!_owners.delete(owner)) return;
    // Other consumers still need the stream: leave it running.
    if (_owners.size > 0) return;

    const { micStream, audioContext } = get();
    // Still opening: the open stops the stream itself when it lands with
    // no owner, and an owner that arrives first keeps it (see acquireMic).
    if (!micStream || !audioContext) return;

    _micPromise = null;
    set({ micStream: null, audioContext: null });
    await closeMicPair({ stream: micStream, context: audioContext });
  },
}));
