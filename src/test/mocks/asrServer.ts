/**
 * The recording websocket as server/websocket.py runs it: each binary frame
 * is acknowledged with the running total of audio bytes received
 * (`audio_ack`), and `stop` is answered with `session_ended` once the final
 * decode and the translation drain are done, then the server closes the
 * socket. A test socket calls this from its send() so
 * recordingController.stop() settles the way it does against the real
 * server.
 */
interface ServerDrivenSocket {
  readyState: number;
  close(): void;
  _receiveMessage(data: object): void;
}

const received = new WeakMap<ServerDrivenSocket, number>();

export function answerStopLikeServer(sock: ServerDrivenSocket, data: string | ArrayBuffer): void {
  if (typeof data !== 'string') {
    const total = (received.get(sock) ?? 0) + data.byteLength;
    received.set(sock, total);
    setTimeout(() => {
      if (sock.readyState === WebSocket.OPEN) sock._receiveMessage({ type: 'audio_ack', bytes: total });
    }, 0);
    return;
  }
  let type: unknown;
  try {
    type = (JSON.parse(data) as { type?: unknown }).type;
  } catch {
    return;
  }
  if (type !== 'stop') return;
  setTimeout(() => {
    if (sock.readyState !== WebSocket.OPEN) return;
    sock._receiveMessage({ type: 'session_ended' });
    sock.close();
  }, 0);
}
