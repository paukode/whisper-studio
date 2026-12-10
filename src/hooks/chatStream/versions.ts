/**
 * Message versions: every cut of the transcript runs here. Edit and
 * Regenerate (./resend), Delete on the last user message, Delete on the last
 * reply, and the version switcher on a user message.
 *
 * One order for all of them:
 *   1. stop this session's stream (and the commands it started). Messages
 *      the user sent into the running turn that the model has not read yet
 *      belong to the turn the cut removes: they do not join the transcript.
 *      When the operation does not run, they are added as a plain stop adds
 *      them;
 *   2. save the session, and wait for the save, so the server cuts what the
 *      user sees;
 *   3. ask the server what the cut undoes and restores. When some changes
 *      cannot be undone or restored, a dialog lists them, and Cancel
 *      changes nothing more;
 *   4. run the operation and show the chat history the server stored. A
 *      toast says which files it undid or restored, and which it skipped.
 *
 * The server keeps the removed rows as an earlier version, undoes their file
 * changes, and stops the work they started
 * (server/infrastructure/session_versions_routes.py).
 */
import { createElement } from 'react';
import { previewVersions, runVersionsOp } from '@/api/sessions';
import { BlockedChangesList } from '@/components/chat/BlockedChangesList';
import { getChatStore } from '@/stores/sessionRuntimes';
import { noteServerHoldsHistory, useSessionStore } from '@/stores/sessionStore';
import { dialogConfirm, useUIStore } from '@/stores/uiStore';
import type { ChatMessage } from '@/types/chat';
import type { VersionOp, VersionsOpBody, VersionsReport } from '@/types/versions';
import { toError } from '@/utils/toError';
import { killSessionStream } from './streamControl';
import { dropWaitingCards } from './waitingCards';

/** The dialog of each operation, shown only when some changes cannot be
 *  undone or restored. */
const BLOCKED_DIALOG: Record<VersionOp, { title: string; intro: string }> = {
  edit: {
    title: 'Some changes cannot be undone',
    intro: 'The app undoes the file changes of the reply. It cannot undo these changes, so they stay:',
  },
  delete: {
    title: 'Some changes cannot be undone',
    intro: 'The app undoes the file changes of this message and its reply. It cannot undo these changes, so they stay:',
  },
  delete_reply: {
    title: 'Some changes cannot be undone',
    intro: 'The app undoes the file changes of this reply. It cannot undo these changes, so they stay:',
  },
  switch: {
    title: 'Some changes cannot be undone or restored',
    intro: 'The app undoes the file changes of this version and restores the file changes of the other version. It cannot undo or restore these changes:',
  },
};

/** What the error toast says the user tried to do. */
const ACTION: Record<VersionOp, string> = {
  edit: 'send the message again',
  delete: 'delete the message',
  delete_reply: 'delete the reply',
  switch: 'show that version',
};

const files = (n: number) => (n === 1 ? '1 file' : `${n} files`);

/** Say what the operation did to the files, and refresh the views of them. */
function reportFiles(report: VersionsReport): void {
  const { addToast } = useUIStore.getState();
  const undone = new Set(report.undone).size;
  const redone = new Set(report.redone).size;
  if (undone > 0) {
    addToast({ type: 'success', message: `Undid changes to ${files(undone)}`, duration: 3000, persist: false });
  }
  if (redone > 0) {
    addToast({ type: 'success', message: `Restored ${files(redone)}`, duration: 3000, persist: false });
  }
  if (undone > 0 || redone > 0) window.dispatchEvent(new CustomEvent('whisper-workspace-refresh'));
  if (report.skipped.length > 0) {
    const names = report.skipped.map((s) => `${s.path ?? s.label} (${s.reason})`).join(', ');
    addToast({ type: 'warning', message: `These changes were not undone or restored: ${names}`, duration: 8000 });
  }
}

/** Save the session now and wait for the server. False when the save failed
 *  (sessionStore already said so). */
async function flushSave(sessionId: string): Promise<boolean> {
  try {
    await useSessionStore.getState().saveSession(sessionId);
    return true;
  } catch {
    return false;
  }
}

/**
 * Run one versions operation in this session. Resolves to true when the
 * server ran it and the store shows its result; false when the user
 * cancelled, another operation of the session still runs, or a step failed
 * (a toast says which).
 */
export async function runVersionsCut(sessionId: string, op: VersionOp, body: VersionsOpBody): Promise<boolean> {
  const chat = () => getChatStore(sessionId).getState();
  if (chat().versionsBusy) return false;
  chat().setVersionsBusy(true);
  const notes = chat().takePendingNotes();
  let ran = false;
  try {
    killSessionStream(sessionId);
    if (!(await flushSave(sessionId))) return false;

    const preview = await previewVersions(sessionId, op, body);
    if (preview.blocked.length > 0) {
      const { title, intro } = BLOCKED_DIALOG[op];
      const ok = await dialogConfirm({
        title,
        body: createElement(BlockedChangesList, { intro, items: preview.blocked }),
        size: 'md',
        danger: true,
        confirmText: 'Continue',
        cancelText: 'Cancel',
      });
      if (!ok) return false;
    }

    // The cut ends the turn a card waits on: its cards go without resuming it.
    dropWaitingCards(sessionId);
    const result = await runVersionsOp(sessionId, op, body);
    ran = true;
    chat().setHistory(result.chat_history, result.forks, result.history_rev);
    noteServerHoldsHistory(sessionId);
    reportFiles(result.report);
    return true;
  } catch (err) {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Could not ${ACTION[op]}: ${toError(err).message}`,
      duration: 6000,
    });
    return false;
  } finally {
    if (!ran) for (const note of notes) chat().addMessage(note);
    chat().setVersionsBusy(false);
  }
}

/** The last user row of the transcript and its index, or null. Edit,
 *  Regenerate and Delete act only on it. */
export function lastUserRow(messages: ChatMessage[]): { row: ChatMessage; index: number } | null {
  const index = messages.map((m) => m.role).lastIndexOf('user');
  return index < 0 ? null : { row: messages[index], index };
}

/** Delete the last user message and its reply. */
export function deleteLastMessage(sessionId: string, rowId: string): Promise<boolean> {
  return runVersionsCut(sessionId, 'delete', { row_id: rowId });
}

/** Delete the reply after the last user message. */
export function deleteLastReply(sessionId: string): Promise<boolean> {
  const last = lastUserRow(getChatStore(sessionId).getState().messages);
  if (!last?.row.id) return Promise.resolve(false);
  return runVersionsCut(sessionId, 'delete_reply', { row_id: last.row.id });
}

/** Show another version of the user message `rowId`. */
export function switchVersion(sessionId: string, rowId: string, toHead: string): Promise<boolean> {
  return runVersionsCut(sessionId, 'switch', { row_id: rowId, to_head: toHead });
}
