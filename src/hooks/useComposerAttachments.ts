import { useCallback, useRef } from 'react';
import { useUIStore } from '@/stores/uiStore';
import {
  useComposerAttachmentsStore,
  EMPTY_ATTACHMENTS,
} from '@/stores/composerAttachmentsStore';
import { DRAFT_SESSION } from '@/stores/sessionRuntimes';
import { readErrorBody } from '@/api/client';

/**
 * Owns the chat composer's attachment chips and every way a file gets onto
 * them: the paperclip picker and drag-drop upload a file at once, and a
 * workspace file or folder (the @ menu, the tree's Add to Chat) is a chip
 * that holds only its path and uploads when the message is sent
 * (chatStream/workspaceFileTurn.ts).
 *
 * Extracted from ChatInput.tsx so the component stays under the file-size
 * guardrail and the upload logic lives in one cohesive, reusable place.
 *
 * Chips show an instant `_uploading_…` placeholder that is swapped for the
 * real attachment id once `/api/upload` resolves (or dropped on failure), so
 * uploads always start at attach time and a later submit rarely has to wait.
 */
export interface ComposerAttachment {
  id: string;
  filename: string;
  /** Keeps a resolved upload tied to the placeholder submitted with the text. */
  placeholderId?: string;
  /** A workspace file or folder picked from the @ menu: it holds only the
   *  path, and uploads when the message is sent. */
  workspacePath?: string;
  folder?: boolean;
}

export interface UseComposerAttachmentsResult {
  attachments: ComposerAttachment[];
  uploadFilesAsChips: (files: File[]) => Promise<void>;
  /** Add a workspace file or folder as a path chip (no upload yet). */
  attachWorkspacePath: (path: string, folder: boolean) => void;
  removeAttachment: (idx: number) => void;
}

export function getAttachments(owner: string) {
  return useComposerAttachmentsStore.getState().bySession[owner] ?? EMPTY_ATTACHMENTS;
}

/** Wait only on the submitted chips still present in their owning chat. */
export async function waitForUploads(owner: string, submitted: ComposerAttachment[]): Promise<boolean> {
  const deadline = Date.now() + 20000;
  while (getAttachments(owner).some(a => a.id.startsWith('_uploading_') && submitted.includes(a))) {
    if (Date.now() > deadline) return false;
    await new Promise(r => setTimeout(r, 120));
  }
  return true;
}

export function useComposerAttachments(sessionId: string | null): UseComposerAttachmentsResult {
  // Chips live in a per-session store so a file attached in one session never
  // leaks into another's composer. A null session (welcome / pre-first-turn)
  // uses the draft key until createSession adopts its chips.
  const key = sessionId ?? DRAFT_SESSION;
  const attachments = useComposerAttachmentsStore((s) => s.bySession[key] ?? EMPTY_ATTACHMENTS);
  const update = useComposerAttachmentsStore((s) => s.update);

  // Abort controllers for in-flight uploads, keyed by placeholder chip id, so
  // clicking × on a chip mid-upload cancels the network request, not just the
  // chip. One controller per uploadFilesAsChips batch — cancelling any chip in
  // a batch aborts that batch's shared request.
  const uploadControllers = useRef<Map<string, AbortController>>(new Map());

  // Upload File objects to the composer as attachment chips. Each starts as an
  // instant placeholder (id prefixed `_uploading_`) that the chip renders with
  // an "uploading…" badge, then gets swapped for the real attachment id when
  // /api/upload resolves. Shared by the paperclip picker and drag-drop.
  const uploadFilesAsChips = useCallback(async (files: File[]) => {
    if (files.length === 0) return;
    // Bind the session that started this upload so the result lands on the
    // right composer even if the user switches sessions while it is in flight.
    const startKey = key;
    const placeholders = files.map((f) => ({
      // The filename stays clean (no suffix); the chip renders a separate,
      // never-truncated "uploading…" badge keyed off this `_uploading_` id.
      id: `_uploading_${crypto.randomUUID()}`,
      filename: f.name,
    }));
    update(startKey, (prev) => [...prev, ...placeholders]);

    // A welcome upload can finish after createSession moved its placeholder.
    // Follow that chip, not the active chat; a cancelled upload has no owner.
    const updateUpload = (apply: (prev: ComposerAttachment[]) => ComposerAttachment[]) => {
      const { bySession } = useComposerAttachmentsStore.getState();
      const owner = startKey === DRAFT_SESSION
        ? Object.keys(bySession).find(id => bySession[id].some(chip => placeholders.includes(chip)))
        : startKey;
      if (owner && bySession[owner]?.some(chip => placeholders.includes(chip))) update(owner, apply);
    };

    const controller = new AbortController();
    for (const p of placeholders) uploadControllers.current.set(p.id, controller);

    const formData = new FormData();
    for (const file of files) formData.append('files', file);

    try {
      const response = await fetch('/api/upload', {
        method: 'POST',
        body: formData,
        signal: controller.signal,
      });
      if (!response.ok) {
        // Surface the backend's reason (e.g. "Unsupported file type",
        // "exceeds 50MB limit") rather than a blanket failure message.
        throw new Error(await readErrorBody(response));
      }
      const data = (await response.json()) as { attachments: ComposerAttachment[] };
      const items = data.attachments ?? [];
      // /api/upload returns one result per file, in request order. Replace
      // surviving placeholders in place; a removed chip stays removed.
      updateUpload((prev) => prev.flatMap((chip) => {
        const index = placeholders.indexOf(chip);
        if (index < 0) return [chip];
        return items[index] ? [{ ...items[index], placeholderId: chip.id }] : [];
      }));
    } catch (err) {
      // Drop the placeholders. An AbortError is a user-initiated cancel via the
      // × button, so it stays silent; anything else is a real failure.
      updateUpload((prev) => prev.filter((a) => !placeholders.some((p) => p.id === a.id)));
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        console.warn('File upload failed:', err);
        // A TypeError from fetch means the server was unreachable (e.g. the
        // backend isn't running) — say so plainly instead of "Failed to fetch".
        const message = err instanceof TypeError
          ? "Can't reach the server. Make sure the app's backend is running, then try again."
          : err instanceof Error ? err.message : 'File upload failed';
        useUIStore.getState().addToast({ type: 'error', message });
      }
    } finally {
      for (const p of placeholders) uploadControllers.current.delete(p.id);
    }
  }, [update, key]);

  // A workspace file or folder from the @ menu or the tree's Add to Chat: a
  // chip that holds the path. The message uploads it when sent, with the
  // upload shown in the chat and stopped by Stop. The same path twice is one
  // chip.
  const attachWorkspacePath = useCallback((path: string, folder: boolean) => {
    const name = path.split('/').pop() || path;
    update(key, (prev) => (prev.some((a) => a.workspacePath === path)
      ? prev
      : [...prev, { id: `ws:${path}`, filename: folder ? `${name}/` : name, workspacePath: path, folder }]));
  }, [update, key]);


  // Remove a chip. If it's an in-flight upload, abort its request first so the
  // network task is cancelled, not just the chip (the catch handler then drops
  // any sibling chips from the same batch).
  const removeAttachment = useCallback((idx: number) => {
    const target = getAttachments(key)[idx];
    if (target?.id.startsWith('_uploading_')) {
      uploadControllers.current.get(target.id)?.abort();
    }
    update(key, (prev) => prev.filter((_, i) => i !== idx));
  }, [update, key]);

  return {
    attachments,
    uploadFilesAsChips,
    attachWorkspacePath,
    removeAttachment,
  };
}
