import React, { useCallback, useEffect, useRef, useState } from 'react';
import { searchWorkspaceFiles } from '@/api/workspace';
import { useUIStore } from '@/stores/uiStore';
import { optLabel, optValue, type SessionLike, type SlashCommand } from '@/components/chat/chatInputConstants';
import {
  atItems,
  autocompleteHeading,
  pathItems,
  skillItems,
  slashItems,
  type ACItem,
  type AgentTypeLike,
  type McpPromptLike,
  type McpResourceLike,
  type SkillLike,
} from '@/components/chat/composerMenus';
import type { ComposerHandle } from '@/components/chat/composer/ComposerEditor';

export interface UseChatAutocompleteOptions {
  /** The composer's editor: the text before the caret, and the edit a
   *  pick makes. */
  composerRef: React.RefObject<ComposerHandle | null>;
  /** Already-hydrated slash command list (the /model entry's options are
   *  filled from live config by the caller). */
  slashCommands: SlashCommand[];
  skills: SkillLike[];
  /** The prompts of the connected MCP servers (`/server:prompt`). */
  mcpPrompts: McpPromptLike[];
  /** The resources of the connected MCP servers (`@server:uri`). */
  mcpResources: McpResourceLike[];
  /** Other chat sessions, mentionable as a bare `@<slug>` to pull that
   *  session's recent conversation in as context (resolved server-side). */
  sessions: SessionLike[];
  /** The agent types the user can name as `@agent-<type>`. */
  agents: AgentTypeLike[];
  /** Whether a workspace is connected, so `@` searches its files. */
  workspace: boolean;
  /** A file or folder picked from the `@` menu: attach it as a chip. */
  onAttachWorkspacePath: (path: string, folder: boolean) => void;
}

export interface UseChatAutocompleteResult {
  acItems: ACItem[];
  acVisible: boolean;
  acIndex: number;
  /** What the open menu lists ("Commands", "Mentions", "Options"), shown as
   *  the popup's heading. */
  acHeading: string;
  acRect: { left: number; bottom: number; width: number } | null;
  setAcIndex: React.Dispatch<React.SetStateAction<number>>;
  closeAc: () => void;
  selectAcItem: (item: ACItem, how?: 'run' | 'complete') => string | null;
  /** Open, narrow or close the menus for the text before the caret. */
  computeAutocomplete: (before: string) => void;
}

/** A search runs this long after the last keystroke. */
const SEARCH_DEBOUNCE_MS = 120;
/** The most files and folders one `@` search lists. */
const PATH_RESULTS = 50;

/**
 * The composer's `/` and `@` menus (src/components/chat/composerMenus.ts):
 * owns the popup state (items, visibility, selection index, mode, the
 * command whose options show, screen rect) and the text changes a pick makes.
 */
export function useChatAutocomplete(opts: UseChatAutocompleteOptions): UseChatAutocompleteResult {
  const {
    composerRef,
    slashCommands,
    skills,
    mcpPrompts,
    mcpResources,
    sessions,
    agents,
    workspace,
    onAttachWorkspacePath,
  } = opts;

  const [acItems, setAcItems] = useState<ACItem[]>([]);
  const [acVisible, setAcVisible] = useState(false);
  const [acIndex, setAcIndex] = useState(0);
  const [acMode, setAcMode] = useState<'slash' | 'at' | null>(null);
  const [acSubCmd, setAcSubCmd] = useState<string | null>(null);
  const [acRect, setAcRect] = useState<{ left: number; bottom: number; width: number } | null>(null);

  const updateAcRect = useCallback(() => {
    const rect = composerRef.current?.rect();
    if (!rect) return;
    setAcRect({ left: rect.left, bottom: window.innerHeight - rect.top, width: rect.width });
  }, [composerRef]);

  // Monotonic request id: each path search claims the next id, and a result
  // whose id is no longer current is dropped, so a slow answer for an earlier
  // query never overwrites a newer one. Closing the menu bumps it too.
  const searchReqIdRef = useRef(0);
  const searchTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (searchTimer.current) clearTimeout(searchTimer.current);
  }, []);

  const closeAc = useCallback(() => {
    searchReqIdRef.current++;
    setAcVisible(false);
    setAcItems([]);
    setAcIndex(0);
    setAcMode(null);
    setAcSubCmd(null);
  }, []);

  const show = useCallback((mode: 'slash' | 'at', subCmd: string | null, items: ACItem[]) => {
    updateAcRect();
    setAcMode(mode);
    setAcSubCmd(subCmd);
    setAcItems(items);
    setAcIndex(0);
    setAcVisible(items.length > 0);
  }, [updateAcRect]);

  /** Files and folders for an `@` query, ahead of the other mentions. */
  const searchPaths = useCallback((query: string, others: ACItem[]) => {
    const reqId = ++searchReqIdRef.current;
    if (searchTimer.current) clearTimeout(searchTimer.current);
    searchTimer.current = setTimeout(async () => {
      try {
        // The folder connected now; the server lists nothing if another
        // folder is connected by the time the request lands.
        const results = await searchWorkspaceFiles(query, useUIStore.getState().wsPath, {
          limit: PATH_RESULTS,
          folders: true,
        });
        if (reqId !== searchReqIdRef.current) return;
        const items = [...pathItems(results), ...others];
        setAcItems(items);
        setAcIndex(0);
        setAcVisible(items.length > 0);
      } catch {
        // No search result: the other mentions stay listed.
      }
    }, SEARCH_DEBOUNCE_MS);
  }, []);

  const optionItems = useCallback((cmd: SlashCommand, query: string): ACItem[] => (cmd.options ?? [])
    // Match either the shown label or the inserted value, so typing "son"
    // (or "sonnet5") both surface "Sonnet 5.5".
    .filter((o) => optLabel(o).toLowerCase().startsWith(query) || optValue(o).toLowerCase().startsWith(query))
    .map((opt) => ({
      icon: cmd.icon,
      name: optLabel(opt),
      desc: `${cmd.cmd.trim()} ${optValue(opt)}`,
      insert: cmd.cmd + optValue(opt),
      kind: 'option',
      runs: true,
    })), []);

  const computeAutocomplete = useCallback((before: string) => {

    // `/skills:name` and `/mcp:name` narrow the list of that command.
    const listed = before.match(/^\/(skills|mcp):(\S*)$/i);
    if (listed) {
      searchReqIdRef.current++;
      const all = slashItems(listed[1].toLowerCase(), { commands: [], skills, prompts: mcpPrompts });
      const q = listed[2].toLowerCase().replace(/-/g, '_');
      show('slash', null, all.filter((i) => i.name.toLowerCase().replace(/-/g, '_').includes(q)));
      return;
    }

    // `/` and a command, skill or prompt name, at the start of the message.
    const slash = before.match(/^\/(\S*)$/);
    if (slash) {
      searchReqIdRef.current++;
      show('slash', null, slashItems(slash[1], { commands: slashCommands, skills, prompts: mcpPrompts }));
      return;
    }

    // A skill inside a sentence: `summarize this with /meet`.
    const inline = before.match(/\s\/(\S*)$/);
    if (inline) {
      searchReqIdRef.current++;
      show('slash', null, skillItems(inline[1], skills));
      return;
    }

    // The options of a command: `/effort hi`.
    const option = before.match(/^\/(\S+)\s+(\S*)$/);
    if (option) {
      const cmd = slashCommands.find((c) => c.cmd.trim().toLowerCase() === option[1].toLowerCase());
      if (cmd?.options) {
        searchReqIdRef.current++;
        show('slash', cmd.cmd, optionItems(cmd, option[2].toLowerCase()));
        return;
      }
    }

    // `@` at the start of the message or after a space ("a@b" is an address).
    const at = before.match(/(?:^|\s)@(\S*)$/);
    if (at) {
      const others = atItems(at[1], { sessions, agents, resources: mcpResources, workspace });
      show('at', null, others);
      if (workspace && at[1]) searchPaths(at[1], others);
      else searchReqIdRef.current++;
      return;
    }

    closeAc();
  }, [show, closeAc, searchPaths, optionItems, slashCommands, skills, mcpPrompts, sessions, agents, mcpResources, workspace]);

  /** Replace the token being typed (`/name` or `@name`) with `insert`, and
   *  give back the new text of the composer. A picked skill becomes a skill
   *  mention: one unit that links to the skill. */
  const replaceToken = useCallback((insert: string, skill = false): string => {
    const composer = composerRef.current;
    if (!composer) return '';
    const before = composer.textBeforeCaret();
    const marker = acMode === 'slash' ? '/' : '@';
    const start = before.lastIndexOf(marker);
    const length = start >= 0 ? before.length - start : 0;
    if (skill) return composer.replaceBeforeCaret(length, { skill: insert.trim() });
    const replacement = acMode === 'slash' ? '/' + insert : insert ? insert + ' ' : '';
    return composer.replaceBeforeCaret(length, replacement);
  }, [acMode, composerRef]);

  /** Pick a menu item. `run` is Enter or a click: an item that needs no more
   *  text gives back the message to send. Tab (`complete`) only fills the
   *  composer, so the user can add text. Null means there is nothing to send. */
  const selectAcItem = useCallback((item: ACItem, how: 'run' | 'complete' = 'complete'): string | null => {
    if (item.kind === 'hint') return null;

    // A file or folder becomes a chip: the `@query` text goes away.
    if ((item.kind === 'file' || item.kind === 'folder') && item.path) {
      onAttachWorkspacePath(item.path, item.kind === 'folder');
      replaceToken('');
      closeAc();
      return null;
    }

    // A command with options shows them next.
    if (item.kind === 'command') {
      const cmd = slashCommands.find((c) => c.cmd === item.insert);
      if (cmd?.options) {
        replaceToken(cmd.cmd);
        show('slash', cmd.cmd, optionItems(cmd, ''));
        return null;
      }
    }

    // Enter on a skill whose full name is typed already sends the message:
    // there is nothing left to complete.
    if (how === 'run' && item.kind === 'skill') {
      const before = composerRef.current?.textBeforeCaret() ?? '';
      const typed = before.slice(before.lastIndexOf('/') + 1).toLowerCase().replace(/-/g, '_');
      if (typed === item.insert.trim().toLowerCase().replace(/-/g, '_')) {
        closeAc();
        return composerRef.current?.markdown() ?? null;
      }
    }

    const next = replaceToken(item.insert, item.kind === 'skill');
    closeAc();
    return how === 'run' && item.runs ? next : null;
  }, [onAttachWorkspacePath, replaceToken, closeAc, show, optionItems, slashCommands, composerRef]);

  // Derived from the menu state rather than stored, so the heading can never
  // disagree with the menu it names.
  const acHeading = autocompleteHeading(acMode, acSubCmd);

  return {
    acItems,
    acVisible,
    acIndex,
    acHeading,
    acRect,
    setAcIndex,
    closeAc,
    selectAcItem,
    computeAutocomplete,
  };
}
