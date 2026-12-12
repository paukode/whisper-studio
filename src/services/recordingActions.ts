/**
 * Start, stop and go to a recording: the header's Record, Stop and
 * "Recording in ..." buttons and the Mac app's Record menu (useAppMenu.ts)
 * call these.
 */
import { useSessionStore } from '@/stores/sessionStore';
import { useRecordingStore } from '@/stores/recordingStore';
import { recordingController } from '@/services/recordingController';

/** Record in the session in view, or in a new session when none is open.
 *  The caller refuses while another session records (one take at a time). */
export function startRecordingHere(): void {
  let sid = useSessionStore.getState().currentSessionId;
  if (!sid) sid = useSessionStore.getState().createSession();
  void recordingController.start(sid);
}

export function stopRecording(): void {
  recordingController.stop();
}

/** Show the session that records. */
export function goToRecording(): void {
  const sid = useRecordingStore.getState().recordingSessionId;
  if (sid) void useSessionStore.getState().switchSession(sid);
}
