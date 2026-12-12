/**
 * `/init [note]`: the chat studies the session's project folder and writes its
 * WHISPER.md, the project instructions that every chat turn and every agent
 * in the project reads (server/whisper_md.py). The file is in the project's
 * folder under the data root, so nothing goes into the repository, and the
 * chat's file tools may write it (server/workspace/paths.py
 * _is_profile_file). GET /api/whisper-md gives its absolute path.
 *
 * The bubble shows what the user typed; the model gets the instruction that
 * initPrompt builds. With no session yet (a new window), send makes one, as
 * for a typed message. The user row records the command (ChatMessage.command),
 * so a Regenerate or an edit of the row builds the instruction again
 * (./chatStream/resend) and never sends the bare `/init` to the model.
 */
import { get } from '@/api/client';
import { sessionFolder, useSessionStore } from '@/stores/sessionStore';
import type { UIState } from '@/stores/uiStore';
import type { SendOptions } from '@/hooks/useChatStream';
import type { InitCommand } from '@/types/chat';
import { toError } from '@/utils/toError';
import { sessionIdle } from './chatStream/waitingCards';

interface WhisperMd {
  exists: boolean;
  path?: string;
}

/** The instruction the model gets for `/init`. */
export function initPrompt(path: string, exists: boolean, note: string): string {
  const start = exists
    ? `Improve the project instructions file of this project: ${path}. The file exists. ` +
      'Read it first. Keep what the user wrote. Change a line only when the project shows that it is wrong, and add what is missing.'
    : `Write the project instructions file of this project: ${path}. The file does not exist yet, so create it.`;
  const lines = [
    start,
    '',
    'Study the project before you write. Read the README, the manifests and build files (for example package.json, ' +
      'pyproject.toml, Cargo.toml, go.mod or a Makefile), the CI configuration, the linter and formatter configuration, ' +
      'and AGENTS.md, CLAUDE.md or other assistant rule files if the project has them. Look at the folder layout and at a ' +
      'few typical source files and test files.',
    '',
    'The file tells another assistant what it cannot see quickly:',
    '1. Commands: install, build, test (all tests and one test), lint, format and run, each exactly as the project runs it.',
    '2. Layout: the main folders and what each one holds, in a few lines.',
    '3. Conventions that the code follows and a newcomer would miss: patterns, names, error handling, test style, commit rules.',
    '4. Traps: generated files that must not be edited, required environment variables, steps that must run in a fixed order.',
    '',
    'Rules:',
    '- Write only facts that you found in the project. Take each command from a manifest, a script or the CI configuration. Do not invent one.',
    '- Keep it short, at most about 100 lines. Do not list every file, and do not give advice that applies to every project.',
    '- Read and search the files with the file tools, not with shell commands, so that the work needs no approval.',
    '- Use headings and short bullet lists.',
    '- Do not change any other file.',
    '',
    'When you finish, say in two lines what the file contains now, and give its path.',
  ];
  if (note) lines.push('', `The user adds: ${note}`);
  return lines.join('\n');
}

/** The note of a typed `/init [note]`, or null when the text is not that
 *  command (an edit of the row changed it to other words). */
export function initNote(text: string): string | null {
  const typed = text.trim();
  return /^\/init(\s|$)/i.test(typed) ? typed.slice('/init'.length).trim() : null;
}

const NO_FOLDER = 'Run /init in a session that has a project folder.';

/** The request `/init` sends for the session's project folder: the
 *  instruction for the model and the command the user row records. Null,
 *  with a toast that says why, when no request can be made: the session has
 *  no folder, the path cannot be read, or (`sameAs`, the path an earlier run
 *  of the row named) the folder is another project now. */
export async function initRequest(
  note: string,
  addToast: UIState['addToast'],
  folder: string,
  sameAs?: string,
): Promise<{ prompt: string; command: InitCommand } | null> {
  if (!folder) {
    addToast({ type: 'info', message: NO_FOLDER, duration: 3000, persist: false });
    return null;
  }
  let profile: WhisperMd;
  try {
    profile = await get<WhisperMd>(`/api/whisper-md?folder=${encodeURIComponent(folder)}`);
  } catch (e) {
    addToast({ type: 'error', message: `Could not find the project instructions file: ${toError(e).message}`, duration: 4000 });
    return null;
  }
  if (!profile.path) {
    addToast({ type: 'info', message: NO_FOLDER, duration: 3000, persist: false });
    return null;
  }
  if (sameAs && profile.path !== sameAs) {
    addToast({
      type: 'info',
      message: 'Not sent: this /init ran for another project folder. Type /init again.',
      duration: 4000,
      persist: false,
    });
    return null;
  }
  return {
    prompt: initPrompt(profile.path, profile.exists, note),
    command: { name: 'init', note, path: profile.path },
  };
}

export async function runInit(
  sessionId: string | null,
  input: string,
  send: (question: string, opts?: SendOptions) => Promise<boolean>,
  addToast: UIState['addToast'],
): Promise<void> {
  // The session /init claims, resolved once: the given one, else the one on
  // screen now. Null in a new window: the send makes the session.
  const target = sessionId ?? useSessionStore.getState().currentSessionId;
  // A typed message would close a waiting card and replace a starting or
  // streaming turn. /init does neither: it runs only on an idle session.
  const busy = (): boolean => !!target && !sessionIdle(target);
  const wait = () =>
    addToast({
      type: 'info',
      message: 'Wait for the reply to finish, or answer the waiting card, then run /init.',
      duration: 3000,
      persist: false,
    });
  if (busy()) {
    wait();
    return;
  }
  const displayText = input.trim();
  const request = await initRequest(initNote(displayText) ?? '', addToast, target ? sessionFolder(target) : '');
  if (!request) return;
  // The read took a moment. A message sent in that time owns the session
  // now (it may stream, or have paused on a card). The send checks again
  // after its consent prompt, with no await between that check and the claim.
  if (busy()) {
    wait();
    return;
  }
  if (!target && useSessionStore.getState().currentSessionId) {
    addToast({ type: 'info', message: 'Not sent: another chat opened while /init read the project. Run /init again.', duration: 3000, persist: false });
    return;
  }
  await send(request.prompt, {
    displayText,
    command: request.command,
    onlyIfIdle: true,
    ...(target ? { sessionId: target } : {}),
  });
}
