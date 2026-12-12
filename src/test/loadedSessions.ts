/**
 * The metadata of loaded sessions, for tests that send a turn. A turn is
 * sent only into a session whose metadata is loaded (its own model settings
 * live there), as after switchSession or createSession.
 */
import type { Session } from '@/types/session';

export function loadedSession(id: string): Session {
  return {
    id,
    title: id,
    customTitle: false,
    generatedTitle: false,
    createdAt: '',
    updatedAt: '',
    segments: [],
    chatHistory: [],
    speakerNames: {},
  };
}

/** A liveSessions map holding each id. */
export function loadedSessions(...ids: string[]): Record<string, Session> {
  return Object.fromEntries(ids.map((id) => [id, loadedSession(id)]));
}
