/**
 * Send the last user message again: Regenerate (on the message or on the
 * reply to it) and an edit of the message. ONE path for all three, so each
 * keeps the message's files the same way.
 *
 * The server keeps the message and its reply as an earlier version and cuts
 * the transcript at the message (./versions). The send then adds the new
 * version, whose row id the server already has as the selected version.
 * Files travel by id when they were uploaded. A message whose workspace
 * files never finished uploading uploads them again (./workspaceFileTurn).
 * A message that names a file the app has no copy of is not sent without
 * it: the user is told instead, before anything changes, because the model
 * would answer about some other file.
 *
 * A row that ran `/init` shows only what the user typed. Its request is
 * built again from the command the row recorded (../initCommand), for the
 * project that is connected now, so the model gets the whole instruction
 * and the row stays short. An edit that is no longer `/init` is a plain
 * message.
 *
 * Resolves to whether the cut ran: false when the message was not sent
 * again (the upload refusal, a Cancel in the dialog, another operation of
 * the session still running, a failed step), so an edit box keeps its text.
 */
import { newRowId } from '@/stores/chatStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import { sessionFolder, useSessionStore } from '@/stores/sessionStore';
import { useUIStore } from '@/stores/uiStore';
import { initNote, initRequest } from '../initCommand';
import { sendChatTurn, type SendOptions } from '../useChatStream';
import { runVersionsCut } from './versions';
import { sendWithWorkspaceRefs } from './workspaceFileTurn';

export async function resendUserMessage(index: number, content?: string): Promise<boolean> {
  const sessionId = useSessionStore.getState().currentSessionId;
  if (!sessionId) return false;
  const message = getChatStore(sessionId).getState().messages[index];
  if (message?.role !== 'user' || !message.id) return false;
  const text = content ?? message.content;
  const names = message.attachmentNames ?? [];
  const ids = message.attachmentIds ?? [];
  const uploadAgain = ids.length < names.length;

  if (uploadAgain && !message.workspaceRefs?.length) {
    useUIStore.getState().addToast({
      type: 'error',
      message: `Not sent: ${names.join(', ')} did not finish uploading. Attach the file again.`,
    });
    return false;
  }

  const note = message.command?.name === 'init' ? initNote(text) : null;
  const initPath = note !== null ? message.command?.path : undefined;
  // A check before the cut: a project that cannot be read, or another
  // project, refuses before anything changes.
  if (note !== null && !(await initRequest(note, useUIStore.getState().addToast, sessionFolder(sessionId), initPath))) return false;

  const rowId = newRowId();
  if (!(await runVersionsCut(sessionId, 'edit', { row_id: message.id, new_head_id: rowId }))) return false;

  /** The new version's row with no reply, for a send that did not run: the
   *  server already made rowId the selected version, and without its row
   *  the earlier version has no switcher on screen. */
  const keepRow = (command: SendOptions['command']) => {
    const chat = getChatStore(sessionId).getState();
    if (chat.messages.some((m) => m.id === rowId)) return;
    chat.addMessage({
      id: rowId,
      role: 'user',
      content: text,
      timestamp: new Date().toISOString(),
      ...(names.length ? { attachmentNames: names } : {}),
      ...(ids.length ? { attachmentIds: ids } : {}),
      ...(command ? { command } : {}),
    });
  };

  let question = text;
  let shown: Pick<SendOptions, 'displayText' | 'command'> = {};
  if (note !== null) {
    // The instruction is built from the project as the cut left it: the cut
    // undoes the removed turn's writes, so a WHISPER.md that turn created is
    // gone again. The cut can also wait on a dialog, during which another
    // project can be connected: then nothing is sent.
    const request = await initRequest(note, useUIStore.getState().addToast, sessionFolder(sessionId), initPath);
    if (!request) {
      keepRow(message.command);
      return true;
    }
    question = request.prompt;
    shown = { displayText: text, command: request.command };
  }

  if (uploadAgain && message.workspaceRefs) {
    // The workspace files come last on the message: the names before them
    // belong to the files that were already uploaded.
    sendWithWorkspaceRefs(sessionId, text, {
      refs: message.workspaceRefs,
      attachmentIds: ids,
      attachmentNames: names.slice(0, ids.length),
      rowId,
    });
    return true;
  }

  const sent = await sendChatTurn(question, {
    attachmentIds: message.attachmentIds,
    attachmentNames: message.attachmentNames,
    sessionId,
    rowId,
    ...shown,
  });
  // A send refused before it added the row (consent declined, too many
  // active sessions) still leaves the new version. The row stays with no reply.
  if (!sent) keepRow(shown.command);
  return true;
}
