/**
 * The captured audio of a recording that has not gone to the server yet.
 *
 * Capture pushes 16 kHz mono Float32 frames here. The controller drains the
 * queue to the socket one chunk at a time, and while the socket is down the
 * frames stay queued for the reconnect. What is still queued when a take
 * ends is audio the transcript does not have, and the user is told.
 */

export interface PcmQueue {
  /** Samples queued and not yet sent. */
  readonly samples: number;
  push(frame: Float32Array): void;
  /** Take everything queued, as the PCM16 the socket carries. */
  drain(): Int16Array<ArrayBuffer>;
  clear(): void;
}

export function createPcmQueue(): PcmQueue {
  let frames: Float32Array[] = [];
  let samples = 0;
  return {
    get samples() {
      return samples;
    },
    push(frame) {
      frames.push(frame);
      samples += frame.length;
    },
    drain() {
      const pcm16 = new Int16Array(samples);
      let offset = 0;
      for (const frame of frames) {
        for (let i = 0; i < frame.length; i++) {
          const s = Math.max(-1, Math.min(1, frame[i]));
          pcm16[offset + i] = s < 0 ? s * 0x8000 : s * 0x7fff;
        }
        offset += frame.length;
      }
      frames = [];
      samples = 0;
      return pcm16;
    },
    clear() {
      frames = [];
      samples = 0;
    },
  };
}

/** The warning for a stopped take that could not send `seconds` of audio:
 *  how much speech the transcript is missing, and why. */
export function unsentAudioToast(seconds: number) {
  const rounded = Math.max(0.1, Math.round(seconds * 10) / 10);
  const amount = rounded === 1 ? '1 second' : `${rounded} seconds`;
  return {
    type: 'warning' as const,
    message:
      `The transcription server could not be reached at Stop, so the last ${amount} of ` +
      'audio never got to it. The transcript is missing that part.',
    duration: 10000,
    key: 'recording-audio-unsent',
    source: 'recording',
  };
}
