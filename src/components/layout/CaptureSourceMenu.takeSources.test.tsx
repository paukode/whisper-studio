/**
 * The capture picker shows what the live take captures, not the saved
 * preference.
 *
 * A native-only preference (System audio, microphone off) is restored on a
 * Mac where native capture is not there at Record: macOS 14.3 (process taps
 * need 14.4), or 14.4 with a capture helper that gets ready only after the
 * take started. The recorder then takes the browser microphone. For the
 * whole take the picker must show the mic on and native capture inactive;
 * the helper getting ready changes only the next take. These tests drive the
 * real recording controller and the real picker.
 */
import { act, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/services/recordingModels', () => ({
  ensureRecordingModels: vi.fn(async () => 'ready'),
}));

import { CaptureSourceMenu } from './CaptureSourceMenu';
import { recordingController } from '@/services/recordingController';
import { __resetNativeAudioForTests } from '@/services/nativeAudioSource';
import { useRecordingStore } from '@/stores/recordingStore';
import { useSessionStore } from '@/stores/sessionStore';
import { answerStopLikeServer } from '@/test/mocks/asrServer';

const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));
const SYSTEM = { pid: -1, name: 'System audio' };

class FakeAudioContext {
  state = 'running';
  destination = {};
  audioWorklet = { addModule: vi.fn(async () => undefined) };
  createMediaStreamSource() {
    return { connect: vi.fn(), disconnect: vi.fn() };
  }
  async close(): Promise<void> {
    this.state = 'closed';
  }
}

class FakeAudioWorkletNode {
  port = { onmessage: null as unknown };
  connect(): void {}
  disconnect(): void {}
}

let posted: { cmd?: string; pid?: number }[] = [];
let getUserMedia: ReturnType<typeof vi.fn>;
let RealWS: typeof WebSocket;
let realAudioContext: unknown;
let realWorkletNode: unknown;

/** The capture helper says it runs: the same globals captureHelperBridge
 *  installs, with a shell that answers list, start and stop. */
function helperReady(): void {
  window.webkit = {
    messageHandlers: {
      nativeAudio: {
        postMessage: (msg: unknown) => {
          const m = msg as { cmd?: string; pid?: number };
          posted.push(m);
          const cb = window.__whisperNativeAudio!;
          if (m.cmd === 'list') queueMicrotask(() => cb.onSources([]));
          if (m.cmd === 'start') queueMicrotask(() => cb.onStarted());
          if (m.cmd === 'stop') queueMicrotask(() => cb.onStopped());
        },
      },
    },
  };
  window.__WHISPER_NATIVE_AUDIO = { available: true };
}

function micRow(): HTMLElement {
  return screen.getByText('Microphone').closest('.capture-source-row') as HTMLElement;
}

/** The picker shows the browser microphone on and no native capture. */
function expectMicOnNativeInactive(): void {
  expect(within(micRow()).getByText('Your headset or laptop mic')).toBeInTheDocument();
  expect(within(micRow()).getByText('On')).toBeInTheDocument();
  expect(screen.queryByText('Capturing everything the Mac plays')).toBeNull();
  expect(screen.queryByText(/using System audio only/)).toBeNull();
  expect(screen.queryByTestId('native-level-meter')).toBeNull();
}

beforeEach(() => {
  posted = [];
  __resetNativeAudioForTests();
  RealWS = globalThis.WebSocket;
  class ServerWS extends (RealWS as unknown as {
    new (url: string): { readyState: number; send(d: string | ArrayBuffer): void; close(): void; _receiveMessage(d: object): void };
  }) {
    send(data: string | ArrayBuffer): void {
      super.send(data);
      answerStopLikeServer(this, data);
    }
  }
  globalThis.WebSocket = ServerWS as unknown as typeof WebSocket;
  realAudioContext = (globalThis as { AudioContext?: unknown }).AudioContext;
  realWorkletNode = (globalThis as { AudioWorkletNode?: unknown }).AudioWorkletNode;
  (globalThis as { AudioContext: unknown }).AudioContext = FakeAudioContext;
  (globalThis as { AudioWorkletNode: unknown }).AudioWorkletNode = FakeAudioWorkletNode;
  const stream = { getTracks: () => [], getAudioTracks: () => [], getVideoTracks: () => [] };
  getUserMedia = vi.fn(async () => stream);
  Object.defineProperty(navigator, 'mediaDevices', {
    value: { getUserMedia },
    configurable: true,
  });
  useSessionStore.setState({ saveSession: vi.fn(), debouncedSave: vi.fn() });
  useRecordingStore.getState().cleanup();
  // The restored preference: System audio only, microphone off.
  useRecordingStore.setState({
    nativeSource: SYSTEM,
    micEnabled: false,
    tabStream: null,
    activeSourceLabel: null,
    nativeLevel: 0,
  });
});

afterEach(async () => {
  if (useRecordingStore.getState().recordingSessionId) {
    recordingController.stop();
    await sleep(50);
  }
  useRecordingStore.getState().cleanup();
  globalThis.WebSocket = RealWS;
  (globalThis as { AudioContext: unknown }).AudioContext = realAudioContext;
  (globalThis as { AudioWorkletNode: unknown }).AudioWorkletNode = realWorkletNode;
  __resetNativeAudioForTests();
  delete window.__WHISPER_NATIVE_AUDIO;
  delete window.__WHISPER_NATIVE_MIC;
  delete (window as { webkit?: unknown }).webkit;
  vi.clearAllMocks();
});

describe('capture picker during a take', () => {
  it('macOS 14.3: a native-only preference records with the mic, and the picker says so', async () => {
    window.__WHISPER_NATIVE_AUDIO = { available: false };
    render(<CaptureSourceMenu />);

    await act(async () => {
      await recordingController.start('picker-14-3');
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(posted).toEqual([]);
    expectMicOnNativeInactive();

    // The saved preference is untouched: it is for the next take.
    expect(useRecordingStore.getState().nativeSource).toEqual(SYSTEM);
    expect(useRecordingStore.getState().micEnabled).toBe(false);
  });

  it('macOS 14.4: a helper that gets ready mid-take does not relabel the take', async () => {
    const { rerender } = render(<CaptureSourceMenu />);

    await act(async () => {
      await recordingController.start('picker-14-4');
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expectMicOnNativeInactive();

    // The helper is ready now: the "This Mac" section appears, but the take
    // still records the browser mic only.
    await act(async () => {
      helperReady();
      rerender(<CaptureSourceMenu />);
      screen.getByRole('button', { name: 'Audio sources' }).click();
      await sleep(5);
    });
    expect(screen.getByText('This Mac')).toBeInTheDocument();
    expect(screen.getByText('Everything the Mac plays')).toBeInTheDocument();
    expectMicOnNativeInactive();
    expect(posted.some((m) => m.cmd === 'start')).toBe(false);

    // The next take uses the preference: System audio only, no microphone.
    await act(async () => {
      recordingController.stop();
      await sleep(50);
    });
    await act(async () => {
      await recordingController.start('picker-14-4');
    });
    expect(posted).toContainEqual({ cmd: 'start', pid: -1 });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Capturing everything the Mac plays')).toBeInTheDocument();
    expect(within(micRow()).getByText('Off')).toBeInTheDocument();
  });
});
