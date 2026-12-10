/**
 * The captured audio of a recording on its way to the server.
 *
 * Capture pushes 16 kHz mono Float32 frames into the queue. The controller
 * sends the queue to the socket one chunk at a time and clears it only once
 * the browser has accepted the bytes, so a send that throws keeps them for
 * the reconnect. While the socket is down the frames stay queued.
 *
 * A browser that accepts bytes into its send buffer has not delivered them.
 * The server acknowledges each frame with the running total it received
 * (`audio_ack`), and the ledger keeps, per socket, the bytes sent and the
 * bytes confirmed. What a closed socket sent but never confirmed may be
 * missing from the transcript. It is not sent again: the server may have it
 * already, and a second copy would duplicate words. The user is told instead.
 */

export interface PcmQueue {
  /** Samples queued and not yet sent. */
  readonly samples: number;
  push(frame: Float32Array): void;
  /** Everything queued, as the PCM16 the socket carries. The queue keeps it
   *  until clear(). */
  encode(): Int16Array<ArrayBuffer>;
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
    encode() {
      const pcm16 = new Int16Array(samples);
      let offset = 0;
      for (const frame of frames) {
        for (let i = 0; i < frame.length; i++) {
          const s = Math.max(-1, Math.min(1, frame[i]));
          pcm16[offset + i] = s < 0 ? s * 0x8000 : s * 0x7fff;
        }
        offset += frame.length;
      }
      return pcm16;
    },
    clear() {
      frames = [];
      samples = 0;
    },
  };
}

/** One take's audio delivery across all its sockets, including sockets
 *  replaced by the watchdog whose close event hasn't fired at Stop. */
export interface DeliveryLedger {
  sent(sock: object, bytes: number): void;
  /** The server's running total for this socket. */
  confirmed(sock: object, total: number): void;
  /** Sent but not confirmed, over the whole take. */
  readonly unconfirmedBytes: number;
}

export function createDeliveryLedger(): DeliveryLedger {
  const books = new WeakMap<object, { sent: number; confirmed: number }>();
  let unconfirmedBytes = 0;
  const book = (sock: object) => {
    let b = books.get(sock);
    if (!b) {
      b = { sent: 0, confirmed: 0 };
      books.set(sock, b);
    }
    return b;
  };
  return {
    sent(sock, bytes) {
      book(sock).sent += bytes;
      unconfirmedBytes += bytes;
    },
    confirmed(sock, total) {
      const b = book(sock);
      const confirmed = Math.max(b.confirmed, Math.min(total, b.sent));
      unconfirmedBytes -= confirmed - b.confirmed;
      b.confirmed = confirmed;
    },
    get unconfirmedBytes() {
      return unconfirmedBytes;
    },
  };
}

function duration(seconds: number): string {
  const rounded = Math.max(0.1, Math.round(seconds * 10) / 10);
  return rounded === 1 ? '1 second' : `${rounded} seconds`;
}

/** The warning for a stopped take that lost audio, shown before it saves.
 *  `unsentSeconds` never left this computer; `unconfirmedSeconds` was sent
 *  but the server did not confirm it. Null when nothing was lost. */
export function audioLossToast(unsentSeconds: number, unconfirmedSeconds: number) {
  const parts: string[] = [];
  if (unsentSeconds > 0) {
    parts.push(
      'The transcription server could not be reached at Stop. ' +
        `The last ${duration(unsentSeconds)} of audio did not get to it. ` +
        'The transcript is missing that part.',
    );
  }
  if (unconfirmedSeconds > 0) {
    parts.push(
      'The connection to the transcription server closed before it confirmed ' +
        `${duration(unconfirmedSeconds)} of audio. The transcript may be missing that part.`,
    );
  }
  if (parts.length === 0) return null;
  // Stop reports loss once per take. A shared key would hide the next take's message.
  return {
    type: 'warning' as const,
    message: parts.join(' '),
    duration: 10000,
    source: 'recording',
  };
}
