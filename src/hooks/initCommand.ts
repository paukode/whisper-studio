/**
 * `/init [note]`: the chat studies the connected project and writes its
 * WHISPER.md, the project instructions that every chat turn and every agent
 * in the project reads (server/whisper_md.py). The file is in the project's
 * folder under the data root, so nothing goes into the repository, and the
 * chat's file tools may write it (server/workspace/paths.py
 * _is_profile_file). GET /api/whisper-md gives its absolute path.
 *
 * The bubble shows what the user typed; the model gets the instruction that
 * initPrompt builds. With no session yet (a new window), send makes one, as
 * for a typed message.
 */
import { get } from '@/api/client';
import { getChatStore } from '@/stores/sessionRuntimes';
import type { UIState } from '@/stores/uiStore';
import type { SendOptions } from '@/hooks/useChatStream';
import { toError } from '@/utils/toError';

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

export async function runInit(
  sessionId: string | null,
  input: string,
  send: (question: string, opts?: SendOptions) => Promise<boolean>,
  addToast: UIState['addToast'],
): Promise<void> {
  if (sessionId && getChatStore(sessionId).getState().isStreaming) {
    addToast({ type: 'info', message: 'Wait for the reply to finish, then run /init.', duration: 3000, persist: false });
    return;
  }
  let profile: WhisperMd;
  try {
    profile = await get<WhisperMd>('/api/whisper-md');
  } catch (e) {
    addToast({ type: 'error', message: `Could not find the project instructions file: ${toError(e).message}`, duration: 4000 });
    return;
  }
  if (!profile.path) {
    addToast({ type: 'info', message: 'Connect a project folder first, then run /init.', duration: 3000, persist: false });
    return;
  }
  const note = input.trim().slice('/init'.length).trim();
  const displayText = input.trim();
  await send(initPrompt(profile.path, profile.exists, note), sessionId ? { displayText, sessionId } : { displayText });
}
