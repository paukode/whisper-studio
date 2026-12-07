/**
 * Stop while the recording socket is down.
 *
 * Capture keeps queueing audio while the socket reconnects. A Stop in that
 * window must not drop the queue in silence: the controller reconnects for a
 * bounded time, sends the queued audio and then `stop`, and when the server
 * stays away it tells the user how much audio the transcript is missing.
 * Audio the browser accepted counts as delivered only once the server
 * confirms it (`audio_ack`); a socket that closes first leaves it
 * unconfirmed, and the user is warned before the take saves.
 * These tests drive the real controller through a native-only recording
 * against a socket the test opens, fails and answers by hand.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/services/recordingModels', () => ({
  ensureRecordingModels: vi.fn(async () => 'ready'),
}));

vi.mock('@/api/notify', () => ({ persistToastNotification: vi.fn() }));

import { recordingController, STOP_RECONNECT_DEADLINE_MS } from './recordingController';
import { __resetNativeAudioForTests } from './nativeAudioSource';
import { useRecordingStore } from '@/stores/recordingStore';
import { useSessionStore } from '@/stores/sessionStore';
import { getTranscriptionStore } from '@/stores/sessionRuntimes';
import { useUIStore } from '@/stores/uiStore';

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));
const native = () => window.__whisperNativeAudio!;

/** Base64-encode Int16 samples little-endian, like the Swift shell does. */
function encodeInt16(samples: number[]): string {
  const bytes: number[] = [];
  for (const s of samples) {
    const v = s < 0 ? s + 0x10000 : s;
    bytes.push(v & 0xff, (v >> 8) & 0xff);
  }
  return btoa(String.fromCharCode(...bytes));
}

/** A socket that does nothing by itself: the test opens it, fails it and
 *  plays the server's answers. */
class ManualSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;

  readyState = ManualSocket.CONNECTING;
  onopen: ((event: Event) => void) | null = null;
  onclose: ((event: CloseEvent) => void) | null = null;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  out: (string | ArrayBuffer)[] = [];
  bufferedAmount = 0;
  /** The browser refuses binary frames (a send that throws). */
  refuseAudio = false;

  constructor(public url: string) {
    sockets.push(this);
  }

  send(data: string | ArrayBuffer): void {
    if (this.readyState !== ManualSocket.OPEN) throw new Error('socket is not open');
    if (this.refuseAudio && typeof data !== 'string') throw new DOMException('send failed');
    this.out.push(data);
  }

  close(): void {
    if (this.readyState === ManualSocket.CLOSED) return;
    this.readyState = ManualSocket.CLOSED;
    this.onclose?.(new CloseEvent('close'));
  }

  open(): void {
    this.readyState = ManualSocket.OPEN;
    this.onopen?.(new Event('open'));
  }

  /** The connection attempt fails: error, then close, like a browser. */
  fail(): void {
    this.onerror?.(new Event('error'));
    this.close();
  }

  receive(data: object): void {
    this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(data) }));
  }

  /** The server confirms every audio byte this socket carried so far. */
  ack(): void {
    this.receive({ type: 'audio_ack', bytes: this.samplesSent() * 2 });
  }

  types(): string[] {
    return this.out.map((m) =>
      typeof m === 'string' ? String((JSON.parse(m) as { type?: unknown }).type) : 'pcm',
    );
  }

  samplesSent(): number {
    return this.out
      .filter((m): m is ArrayBuffer => typeof m !== 'string')
      .reduce((sum, m) => sum + m.byteLength / 2, 0);
  }
}

let sockets: ManualSocket[] = [];
let RealWS: typeof WebSocket;
const lastSocket = () => sockets[sockets.length - 1];
const warnings = () =>
  vi
    .mocked(useUIStore.getState().addToast)
    .mock.calls.map(([t]) => t)
    .filter((t) => t.type === 'warning')
    .map((t) => t.message);

/** 0.1 s of audio per call (1600 samples at 16 kHz). */
function feed(frames: number): void {
  const chunk = encodeInt16(new Array<number>(1600).fill(0x1000));
  for (let i = 0; i < frames; i++) native().onAudio(chunk, 1600);
}

async function startTake(sessionId: string): Promise<ManualSocket> {
  await recordingController.start(sessionId);
  const sock = lastSocket();
  sock.open();
  return sock;
}

beforeEach(() => {
  sockets = [];
  __resetNativeAudioForTests();
  window.__WHISPER_NATIVE_AUDIO = { available: true };
  window.webkit = {
    messageHandlers: {
      nativeAudio: {
        postMessage: (msg: unknown) => {
          const cmd = (msg as { cmd?: string }).cmd;
          if (cmd === 'start') queueMicrotask(() => native().onStarted());
          if (cmd === 'stop') queueMicrotask(() => native().onStopped());
        },
      },
    },
  };
  RealWS = globalThis.WebSocket;
  globalThis.WebSocket = ManualSocket as unknown as typeof WebSocket;
  useSessionStore.setState({ saveSession: vi.fn(), debouncedSave: vi.fn() });
  useUIStore.setState({ toasts: [], toastQueue: [], addToast: vi.fn(useUIStore.getInitialState().addToast) });
  useRecordingStore.setState({
    isRecording: false,
    isConnected: false,
    recordingSessionId: null,
    nativeSource: { pid: -1, name: 'System audio' },
    micEnabled: false,
    activeSourceLabel: null,
  });
});

afterEach(async () => {
  vi.useRealTimers();
  if (useRecordingStore.getState().recordingSessionId) {
    recordingController.stop();
    for (const sock of sockets) sock.close();
    await sleep(5);
  }
  globalThis.WebSocket = RealWS;
  __resetNativeAudioForTests();
  delete window.__WHISPER_NATIVE_AUDIO;
  delete (window as { webkit?: unknown }).webkit;
  vi.clearAllMocks();
});

describe('recordingController: stop while the socket is down', () => {
  it('reconnects, sends the queued audio and then stop, with no loss warning', async () => {
    const sid = 'stop-during-drop';
    const first = await startTake(sid);
    first.close(); // the connection drops mid-take
    feed(7); // 0.7 s of speech is captured while it is down
    expect(getTranscriptionStore(sid).getState().interimText).toBe('');

    recordingController.stop();
    // The take keeps its slot while the reconnect carries the audio.
    expect(useRecordingStore.getState().recordingSessionId).toBe(sid);
    const second = lastSocket();
    expect(second).not.toBe(first);
    expect(second.url).toBe(first.url); // the same take, not a new recording

    second.open();
    expect(second.samplesSent()).toBe(7 * 1600);
    const types = second.types();
    expect(types.indexOf('pcm')).toBeGreaterThan(-1);
    expect(types.indexOf('stop')).toBeGreaterThan(types.lastIndexOf('pcm'));

    second.receive({ type: 'transcript', text: 'Seven tenths.', speaker: 'Speaker 1', chunk_id: 0 });
    second.ack();
    second.receive({ type: 'session_ended' });
    second.close();

    expect(useRecordingStore.getState().recordingSessionId).toBeNull();
    expect(getTranscriptionStore(sid).getState().segments.map((s) => s.text)).toEqual(['Seven tenths.']);
    expect(warnings()).toEqual([]);
    expect(useSessionStore.getState().saveSession).toHaveBeenCalledWith(sid);
  });

  it('a stop while a reconnect is already under way uses that connection', async () => {
    const sid = 'stop-while-connecting';
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const first = await startTake(sid);
    first.close();
    feed(3);
    vi.advanceTimersByTime(3000); // the watchdog opens the reconnect
    const second = lastSocket();
    expect(second).not.toBe(first);
    feed(2);

    recordingController.stop();
    expect(lastSocket()).toBe(second);
    second.open();
    expect(second.samplesSent()).toBe(5 * 1600);
    expect(second.types().pop()).toBe('stop');
    second.ack();
    second.receive({ type: 'session_ended' });
    second.close();
    expect(warnings()).toEqual([]);
  });

  it('warns about the unsent audio when the server cannot be reached', async () => {
    const sid = 'stop-server-gone';
    const first = await startTake(sid);
    first.close();
    feed(25); // 2.5 s, and no live draft on screen
    expect(getTranscriptionStore(sid).getState().interimText).toBe('');

    recordingController.stop();
    lastSocket().fail();

    expect(useRecordingStore.getState().recordingSessionId).toBeNull();
    const told = warnings();
    expect(told).toHaveLength(1);
    expect(told[0]).toContain('2.5 seconds');
    expect(useSessionStore.getState().saveSession).toHaveBeenCalledWith(sid);
  });

  it('a reconnect that never opens ends at its deadline with the same warning', async () => {
    const sid = 'stop-reconnect-hangs';
    const first = await startTake(sid);
    first.close();
    feed(10);

    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    recordingController.stop();
    vi.advanceTimersByTime(STOP_RECONNECT_DEADLINE_MS - 1);
    expect(useRecordingStore.getState().recordingSessionId).toBe(sid);
    vi.advanceTimersByTime(1);

    expect(useRecordingStore.getState().recordingSessionId).toBeNull();
    expect(warnings().some((m) => m.includes('1 second'))).toBe(true);
    // The abandoned connection opens late: it must carry nothing.
    const late = lastSocket();
    expect(late.readyState).toBe(ManualSocket.CLOSED);
  });

  it('the next take does not send audio the stopped take left unsent', async () => {
    const first = await startTake('unsent-then-next');
    first.close();
    feed(4);
    recordingController.stop();
    lastSocket().fail();

    const next = await startTake('unsent-then-next');
    feed(1);
    expect(next.samplesSent()).toBe(0); // 0.1 s is under one chunk, nothing older rides along
    recordingController.stop();
    expect(next.samplesSent()).toBe(1600);
    next.ack();
    next.receive({ type: 'session_ended' });
    next.close();
  });

  it('a stop with nothing queued does not reconnect', async () => {
    const sid = 'stop-nothing-queued';
    const first = await startTake(sid);
    first.close();

    recordingController.stop();
    expect(lastSocket()).toBe(first);
    expect(useRecordingStore.getState().recordingSessionId).toBeNull();
    expect(warnings()).toEqual([]);
  });

  it('a binary send that throws at Stop keeps the audio and warns once before the save', async () => {
    const sid = 'stop-send-throws';
    const first = await startTake(sid);
    first.close();
    feed(12); // 1.2 s, and no live draft on screen
    expect(getTranscriptionStore(sid).getState().interimText).toBe('');

    recordingController.stop();
    const second = lastSocket();
    second.refuseAudio = true;
    second.open();

    expect(second.types()).not.toContain('stop');
    expect(useRecordingStore.getState().recordingSessionId).toBeNull();
    const told = warnings();
    expect(told).toHaveLength(1);
    expect(told[0]).toContain('1.2 seconds');
    const save = vi.mocked(useSessionStore.getState().saveSession);
    expect(save).toHaveBeenCalledTimes(1);
    expect(save).toHaveBeenCalledWith(sid);
    const toast = vi.mocked(useUIStore.getState().addToast);
    expect(toast.mock.invocationCallOrder[0]).toBeLessThan(save.mock.invocationCallOrder[0]);
    second.close();
    expect(save).toHaveBeenCalledTimes(1);
  });

  it('a socket that closes with audio sent but unconfirmed warns once before the save', async () => {
    const sid = 'stop-close-buffered';
    const first = await startTake(sid);
    first.close();
    feed(9);

    recordingController.stop();
    const second = lastSocket();
    second.open();
    expect(second.samplesSent()).toBe(9 * 1600);
    expect(second.types().pop()).toBe('stop');
    // The browser took the bytes into its buffer, then the connection died
    // before the server confirmed any of them.
    second.bufferedAmount = 9 * 1600 * 2;
    second.close();

    expect(useRecordingStore.getState().recordingSessionId).toBeNull();
    const told = warnings();
    expect(told).toHaveLength(1);
    expect(told[0]).toContain('0.9 seconds');
    expect(told[0]).toContain('may be missing');
    const save = vi.mocked(useSessionStore.getState().saveSession);
    expect(save).toHaveBeenCalledTimes(1);
    const toast = vi.mocked(useUIStore.getState().addToast);
    expect(toast.mock.invocationCallOrder[0]).toBeLessThan(save.mock.invocationCallOrder[0]);
    // Uncertain audio is not sent again.
    expect(lastSocket()).toBe(second);
  });

  it('a delivery the server confirms saves once with no warning', async () => {
    const sid = 'stop-confirmed';
    const first = await startTake(sid);
    first.close();
    feed(9);

    recordingController.stop();
    const second = lastSocket();
    second.open();
    second.ack();
    second.receive({ type: 'session_ended' });
    second.close();

    expect(warnings()).toEqual([]);
    expect(vi.mocked(useSessionStore.getState().saveSession)).toHaveBeenCalledTimes(1);
  });

  it.each([false, true])('saves on the replacement before the old socket closes (old audio confirmed: %s)', async (confirmed) => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    const sid = 'stop-before-old-close';
    const first = await startTake(sid);
    feed(8);
    expect(first.samplesSent()).toBe(8 * 1600);
    first.readyState = ManualSocket.CLOSING; // the close event has not fired
    vi.advanceTimersByTime(3000);
    const second = lastSocket();
    expect(second).not.toBe(first);
    second.open();
    feed(8);
    recordingController.stop();
    expect(second.types().pop()).toBe('stop');
    expect(second.samplesSent()).toBe(8 * 1600); // only the new audio
    second.ack();
    if (confirmed) first.ack();
    second.receive({ type: 'session_ended' });

    const save = vi.mocked(useSessionStore.getState().saveSession);
    expect(save).toHaveBeenCalledWith(sid);
    const expectedWarnings = confirmed ? [] : [expect.stringContaining('0.8 seconds')];
    expect(warnings()).toEqual(expectedWarnings);
    if (!confirmed) {
      const toast = vi.mocked(useUIStore.getState().addToast);
      expect(toast.mock.invocationCallOrder[0]).toBeLessThan(save.mock.invocationCallOrder[0]);
    }
    first.close();
    expect(warnings()).toEqual(expectedWarnings);
    expect(save).toHaveBeenCalledTimes(1);
  });

  it('shows the current loss at save while the previous take’s warning is still visible', async () => {
    const { render, cleanup } = await import('@testing-library/react/pure');
    const { createElement } = await import('react');
    const { ToastContainer } = await import('@/components/common/ToastContainer');
    const alertsAtSave: string[][] = [];
    vi.mocked(useSessionStore.getState().saveSession).mockImplementation(() => {
      const view = render(createElement(ToastContainer));
      alertsAtSave.push(view.queryAllByRole('alert').map((alert) => alert.textContent ?? ''));
      cleanup();
    });

    const sid = 'successive-losses';
    const first = await startTake(sid);
    first.close();
    feed(3);
    recordingController.stop();
    lastSocket().fail(); // the first take's queued audio never left this computer

    // Even two takes with the same unconfirmed duration get separate warnings.
    for (let i = 0; i < 2; i++) {
      const socket = await startTake(sid);
      feed(8);
      recordingController.stop();
      socket.close(); // sent, but not confirmed
    }

    const unsent = expect.stringMatching(/0\.3 seconds of audio did not get to it/);
    const unconfirmed = expect.stringMatching(/0\.8 seconds of audio\. The transcript may be missing/);
    expect(alertsAtSave).toEqual([[unsent], [unsent, unconfirmed], [unsent, unconfirmed, unconfirmed]]);
  });

  it('audio a dropped socket never confirmed is reported at Stop', async () => {
    const sid = 'drop-unconfirmed';
    const first = await startTake(sid);
    feed(20); // two 1 s chunks go out on the first socket
    expect(first.samplesSent()).toBe(2 * 16000);
    first.receive({ type: 'audio_ack', bytes: 16000 * 2 }); // only the first second arrived
    first.close();

    recordingController.stop(); // nothing queued: no reconnect
    expect(lastSocket()).toBe(first);
    const told = warnings();
    expect(told).toHaveLength(1);
    expect(told[0]).toContain('1 second');
  });
});
