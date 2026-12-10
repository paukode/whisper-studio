/* The composer's two menus, as pure data: `/` runs something, `@` points at
 * something to use as context. useChatAutocomplete shows them, and ChatInput
 * sends what they insert.
 *
 * `/` lists the built-in commands, the enabled skills (`/skill-name`) and the
 * prompts of connected MCP servers (`/server:prompt`). `@` lists workspace
 * files and folders (attached as chips, never inserted as text), agent types
 * (`@agent-<type>`), other sessions (`@<session>`), MCP resources
 * (`@server:uri`), `@index` and `@docs`. The server resolves the @ text
 * (server/chat/mentions.py). */

import type { IconName } from '@/components/chat/activityIcons';
import {
  slugifySessionTitle,
  SUPPORTED_ATTACHMENT_SUMMARY,
  type SessionLike,
  type SlashCommand,
} from './chatInputConstants';

export type ACKind =
  | 'command'
  | 'option'
  | 'skill'
  | 'prompt'
  | 'file'
  | 'folder'
  | 'agent'
  | 'session'
  | 'resource'
  | 'source'
  | 'hint';

/* ── Autocomplete item type ── */
export interface ACItem {
  icon: IconName;
  name: string;
  desc: string;
  /** The text the item puts in the composer (empty for files, folders and
   *  hints, which insert nothing). */
  insert: string;
  kind: ACKind;
  /** Enter or a click runs the item at once: it needs no more text. Tab
   *  only completes it. */
  runs?: boolean;
  /** A workspace file or folder: its path. */
  path?: string;
}

/* Structural shapes read off the stores, declared here so the menus stay
 * decoupled from the stores' own interfaces. */
export interface SkillLike {
  name: string;
  description?: string;
  enabled?: boolean;
  /** False when the skill's file sets `user-invocable: false`: the model
   *  can call it, but `/` does not run it. */
  userInvocable?: boolean;
}

/** A skill the user can run with `/name`: on, and not hidden by its file. */
const runsFromSlash = (s: SkillLike) => s.enabled !== false && s.userInvocable !== false;

export interface McpPromptLike {
  command: string;
  description: string;
  arguments: Array<{ name: string; required: boolean }>;
}

export interface McpResourceLike {
  mention: string;
  name: string;
  description: string;
}

export interface AgentTypeLike {
  name: string;
  description: string;
}

/** Synthetic anchor sent as the payload when the user runs a bare `/skill`
 *  with no text of their own. Keeps the API message non-empty and gives the
 *  model's call of the requested skill something to anchor on. NEVER shown in
 *  the UI: the bubble renders `displayText` (what the user typed) instead. */
export const SKILL_COMMAND_PLACEHOLDER = 'Run the requested skill on the conversation context.';

/** The arguments of an MCP prompt, as its row in the `/` menu shows them:
 *  optional ones in brackets. */
function promptDesc(p: McpPromptLike): string {
  const args = p.arguments.map((a) => (a.required ? a.name : `[${a.name}]`)).join(' ');
  const what = p.description || 'MCP prompt';
  return args ? `${what} (${args})` : what;
}

const includes = (hay: string, q: string) => hay.toLowerCase().includes(q);

/** The identity of a skill name: case and '-' versus '_' do not count. */
const skillKey = (name: string) => name.toLowerCase().replace(/-/g, '_');

/** How a skill shows in the menu and in the composer: `/meeting-notes`. */
export const skillCommand = (name: string) => name.replace(/_/g, '-');

/** The skills as menu rows. A pick puts `/skill-name` in the composer: the
 *  user sends it, alone or in a sentence. */
export function skillItems(query: string, skills: SkillLike[], skip?: ReadonlySet<string>): ACItem[] {
  const q = skillKey(query);
  return skills
    .filter((s) => runsFromSlash(s) && !skip?.has(s.name.toLowerCase()) && skillKey(s.name).includes(q))
    .map((s) => ({ icon: 'zap', name: '/' + skillCommand(s.name), desc: s.description || 'Skill', insert: skillCommand(s.name) + ' ', kind: 'skill' }));
}

function promptItems(query: string, prompts: McpPromptLike[]): ACItem[] {
  return prompts
    .filter((p) => includes(p.command, query))
    .map((p) => ({ icon: 'link', name: '/' + p.command, desc: promptDesc(p), insert: p.command + ' ', kind: 'prompt', runs: !p.arguments.some((a) => a.required) }));
}

/** The `/` menu for the text typed after the slash, at the start of the
 *  message. `/skills` lists every skill and `/mcp` every MCP prompt, below
 *  the command of that name. */
export function slashItems(
  query: string,
  ctx: { commands: SlashCommand[]; skills: SkillLike[]; prompts: McpPromptLike[] },
): ACItem[] {
  const q = query.toLowerCase();
  const builtIn = new Set(ctx.commands.map((c) => c.cmd.trim().toLowerCase()));
  const commands: ACItem[] = ctx.commands
    .filter((c) => c.cmd.toLowerCase().startsWith(q))
    .map((c) => ({ icon: c.icon, name: '/' + c.cmd.trim(), desc: c.desc, insert: c.cmd, kind: 'command', runs: !c.options && !c.needsText }));
  // A skill named like a built-in command cannot run from `/`: the command wins.
  const skills = skillItems(q === 'skills' ? '' : q, ctx.skills, builtIn);
  const prompts = promptItems(q === 'mcp' ? '' : q, ctx.prompts);
  return [...commands, ...skills, ...prompts];
}

const SOURCES: ACItem[] = [
  { icon: 'search', name: '@index', desc: 'Search your indexed folders for this message', insert: '@index', kind: 'source' },
  { icon: 'book', name: '@docs', desc: 'Ask the app documentation (answers cite pages)', insert: '@docs', kind: 'source' },
];

/** With nothing typed after the `@`, the menu shows this many sessions and
 *  resources (typing narrows them to every match). */
const UNFILTERED_SESSIONS = 10;
const UNFILTERED_RESOURCES = 10;

/** The `@` menu for the text typed after the `@`, without the workspace
 *  files and folders (they come from a search, see pathItems). */
export function atItems(
  query: string,
  ctx: { sessions: SessionLike[]; agents: AgentTypeLike[]; resources: McpResourceLike[]; workspace: boolean },
): ACItem[] {
  const q = query.toLowerCase();
  const agents: ACItem[] = ctx.agents
    .filter((a) => includes('agent-' + a.name, q))
    .map((a) => ({ icon: 'users', name: '@agent-' + a.name, desc: a.description || 'Agent', insert: '@agent-' + a.name, kind: 'agent' }));
  const sessions: ACItem[] = ctx.sessions
    .filter((s) => !q || includes(s.title, q) || slugifySessionTitle(s.title).includes(q))
    .slice(0, q ? undefined : UNFILTERED_SESSIONS)
    .map((s) => ({
      icon: 'message',
      name: '@' + s.title,
      desc: "Pull this session's recent conversation in as context",
      insert: '@' + slugifySessionTitle(s.title),
      kind: 'session',
    }));
  const resources: ACItem[] = ctx.resources
    .filter((r) => !q || includes(r.mention, q) || includes(r.name, q))
    .slice(0, q ? undefined : UNFILTERED_RESOURCES)
    .map((r) => ({ icon: 'link', name: '@' + r.mention, desc: r.description || r.name, insert: '@' + r.mention, kind: 'resource' }));
  const sources = SOURCES.filter((s) => includes(s.name, q));
  const hint: ACItem[] = ctx.workspace && !q
    ? [{ icon: 'folder', name: 'Type to search files and folders', desc: `Attach ${SUPPORTED_ATTACHMENT_SUMMARY}`, insert: '', kind: 'hint' }]
    : [];
  return [...hint, ...agents, ...sessions, ...resources, ...sources];
}

/** Workspace search results as `@` menu rows: a pick attaches the path as a
 *  chip, so nothing is inserted. */
export function pathItems(results: Array<{ path: string; folder?: boolean }>): ACItem[] {
  return results.map((r) => (r.folder
    ? { icon: 'folder', name: r.path + '/', desc: 'Workspace folder: attach its listing', insert: '', kind: 'folder', path: r.path }
    : { icon: 'file', name: r.path, desc: 'Workspace file', insert: '', kind: 'file', path: r.path }));
}

/** What a sent message runs when it is no built-in command: a skill named
 *  anywhere in it (`/skill-name text`, or `use /skill-name on this`) or an
 *  MCP prompt at its start (`/server:prompt args`). Null when it names
 *  neither, and the text goes to the model as typed. `text` is what the model
 *  gets: the words after a leading `/skill-name`, or the full sentence when
 *  the skill is named inside it. With more than one skill in a sentence the
 *  first one runs. */
export type SlashSend =
  | { kind: 'skill'; name: string; text: string }
  | { kind: 'prompt'; command: string; args: string };

/** The skill a typed `/name` runs, by its real name, or undefined. */
export function enabledSkillName(typed: string, skills: SkillLike[]): string | undefined {
  const key = skillKey(typed);
  return skills.find((s) => runsFromSlash(s) && skillKey(s.name) === key)?.name;
}

/** Each `/name` in the text that runs a skill, with its position. */
export function skillMentions(text: string, skills: SkillLike[]): Array<{ start: number; end: number; name: string }> {
  const byKey = new Map(skills.filter(runsFromSlash).map((s) => [skillKey(s.name), s.name]));
  const out: Array<{ start: number; end: number; name: string }> = [];
  for (const m of text.matchAll(/(^|\s)\/([\w-]+)(?=$|[\s.,;:!?)])/g)) {
    const name = byKey.get(skillKey(m[2]));
    const start = m.index + m[1].length;
    if (name) out.push({ start, end: start + 1 + m[2].length, name });
  }
  return out;
}

export function parseSlashSend(
  text: string,
  ctx: { skills: SkillLike[]; prompts: McpPromptLike[] },
): SlashSend | null {
  const lead = /^\/(\S+)(?:\s+([\s\S]*))?$/.exec(text);
  if (lead) {
    const prompt = ctx.prompts.find((p) => p.command.toLowerCase() === lead[1].toLowerCase());
    if (prompt) return { kind: 'prompt', command: prompt.command, args: (lead[2] ?? '').trim() };
  }
  const [first] = skillMentions(text, ctx.skills);
  if (!first) return null;
  return { kind: 'skill', name: first.name, text: first.start === 0 ? text.slice(first.end).trim() : text };
}

/** Name what the open menu lists, for the popup's heading: `subCmd` is a
 *  slash command whose options are showing (`effort `). */
export function autocompleteHeading(mode: 'slash' | 'at' | null, subCmd: string | null): string {
  if (subCmd) return 'Options';
  return mode === 'at' ? 'Mentions' : 'Commands';
}
