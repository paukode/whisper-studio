/**
 * The transcript settings a recording uses: the transcription model, the
 * translation line and the speaker count. The transcript panel's header and
 * the Mac app's Record menu (useAppMenu.ts) both change them here.
 *
 * Each setter updates the shared state at once, saves the choice where it is
 * kept, and relays it to a running recording through a window event that
 * recordingController.ts listens for (no reconnect; a no-op when idle).
 */
import { put } from '@/api/client';
import { useSettingsStore } from '@/stores/settingsStore';
import { useRecordingStore } from '@/stores/recordingStore';
import { useUIStore } from '@/stores/uiStore';
import { toError } from '@/utils/toError';

/** Live-switches the ASR engine on the recording's WebSocket. Carries { backend }. */
export const SET_MODEL_EVENT = 'whisper-set-model';
/** A participant-count hint for diarization. Carries { count }; 0 means
 *  automatic estimation. With the hint, speaker clustering cuts at exactly
 *  that count. */
export const SET_SPEAKERS_EVENT = 'whisper-set-speakers';
/** Sent to the recording WebSocket as `set_translate`. Carries { mode, target }. */
export const SET_TRANSLATE_EVENT = 'whisper-set-translate';

/** `backend` is the transcription_backend config value. */
export function setTranscriptionModel(backend: string): void {
  useSettingsStore.getState().updateConfig({ transcriptionBackend: backend });
  put('/api/config', { transcription_backend: backend }).catch((err: unknown) => {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Could not save the transcription engine (it applies until the app restarts): ${toError(err).message}`,
    });
  });
  window.dispatchEvent(new CustomEvent(SET_MODEL_EVENT, { detail: { backend } }));
}

export function setTranslation(mode: string, target: string): void {
  useSettingsStore.getState().updateConfig({ translateMode: mode, translateTarget: target });
  put('/api/config', { translate_mode: mode, translate_target: target }).catch((err: unknown) => {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Could not save the translation setting (it applies until the app restarts): ${toError(err).message}`,
    });
  });
  window.dispatchEvent(new CustomEvent(SET_TRANSLATE_EVENT, { detail: { mode, target } }));
}

/** The value lives in recordingStore, not in the panel: hiding the
 *  transcript unmounts the panel, and recordingController keeps sending the
 *  hint on the recording WebSocket (relayed live on change, and read at
 *  connect for hints set beforehand). */
export function setSpeakerCount(count: number): void {
  useRecordingStore.getState().setSpeakerCount(count);
  window.dispatchEvent(new CustomEvent(SET_SPEAKERS_EVENT, { detail: { count } }));
}
