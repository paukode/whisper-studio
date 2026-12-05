/**
 * A pick from the `@` menu: a workspace file or folder becomes a chip (the
 * `@query` text goes away), and any other mention is inserted as text.
 */
import { renderHook, act } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/api/client', () => ({ get: vi.fn() }));

import { useChatAutocomplete } from './useChatAutocomplete';

function setup(text: string) {
  const textarea = document.createElement('textarea');
  textarea.value = text;
  document.body.appendChild(textarea);
  textarea.setSelectionRange(text.length, text.length);
  const setText = vi.fn();
  const onAttachWorkspacePath = vi.fn();
  const { result } = renderHook(() => useChatAutocomplete({
    text,
    setText,
    textareaRef: { current: textarea },
    slashCommands: [],
    skills: [],
    mcpPrompts: [],
    mcpResources: [],
    sessions: [],
    agents: [{ name: 'explore', description: 'Read-only' }],
    workspace: true,
    onAttachWorkspacePath,
  }));
  return { result, setText, onAttachWorkspacePath };
}

describe('picking from the @ menu', () => {
  it('attaches a folder as a chip and removes the typed @query', () => {
    const { result, setText, onAttachWorkspacePath } = setup('look at @comp');

    act(() => { result.current.computeAutocomplete('look at @comp', 13); });
    act(() => {
      result.current.selectAcItem({ icon: 'folder', name: 'src/components/', desc: '', insert: '', kind: 'folder', path: 'src/components' });
    });

    expect(onAttachWorkspacePath).toHaveBeenCalledWith('src/components', true);
    expect(setText).toHaveBeenCalledWith('look at ');
    expect(result.current.acVisible).toBe(false);
  });

  it('inserts an agent mention as text', () => {
    const { result, setText, onAttachWorkspacePath } = setup('ask @ag');

    act(() => { result.current.computeAutocomplete('ask @ag', 7); });
    const agent = result.current.acItems.find((i) => i.kind === 'agent')!;
    act(() => { result.current.selectAcItem(agent); });

    expect(setText).toHaveBeenCalledWith('ask @agent-explore ');
    expect(onAttachWorkspacePath).not.toHaveBeenCalled();
  });

  it('keeps the menu open on the file hint', () => {
    const { result, onAttachWorkspacePath } = setup('@');

    act(() => { result.current.computeAutocomplete('@', 1); });
    act(() => { result.current.selectAcItem(result.current.acItems[0]); });

    expect(result.current.acItems[0].kind).toBe('hint');
    expect(result.current.acVisible).toBe(true);
    expect(onAttachWorkspacePath).not.toHaveBeenCalled();
  });
});

function setupSlash(text: string) {
  const textarea = document.createElement('textarea');
  textarea.value = text;
  document.body.appendChild(textarea);
  textarea.setSelectionRange(text.length, text.length);
  const setText = vi.fn();
  const { result } = renderHook(() => useChatAutocomplete({
    text,
    setText,
    textareaRef: { current: textarea },
    slashCommands: [
      { cmd: 'mcp ', icon: 'link', desc: '' },
      { cmd: 'rename ', icon: 'pencil', desc: '', needsText: true },
      { cmd: 'theme ', icon: 'moon', desc: '', options: ['light', 'dark'] },
    ],
    skills: [{ name: 'tidy_notes' }],
    mcpPrompts: [
      { command: 'srv:free', description: '', arguments: [{ name: 'topic', required: false }] },
      { command: 'srv:strict', description: '', arguments: [{ name: 'topic', required: true }] },
    ],
    mcpResources: [],
    sessions: [],
    agents: [],
    workspace: false,
    onAttachWorkspacePath: vi.fn(),
  }));
  act(() => { result.current.computeAutocomplete(text, text.length); });
  return { result, setText };
}

describe('picking from the / menu', () => {
  const pick = (text: string, name: string, how: 'run' | 'complete') => {
    const { result, setText } = setupSlash(text);
    const item = result.current.acItems.find((i) => i.name === name)!;
    let send: string | null = null;
    act(() => { send = result.current.selectAcItem(item, how); });
    return { send, setText, result };
  };

  it('runs a command that needs no text on Enter', () => {
    expect(pick('/mc', '/mcp', 'run').send).toBe('/mcp ');
  });

  it('only completes on Tab', () => {
    const { send, setText } = pick('/mc', '/mcp', 'complete');
    expect(send).toBeNull();
    expect(setText).toHaveBeenCalledWith('/mcp ');
  });

  it('waits for the text of a command that needs it', () => {
    const { send, setText } = pick('/ren', '/rename', 'run');
    expect(send).toBeNull();
    expect(setText).toHaveBeenCalledWith('/rename ');
  });

  it('shows the options of a command, then runs the picked option', () => {
    const { send, result } = pick('/the', '/theme', 'run');
    expect(send).toBeNull();
    expect(result.current.acItems.map((i) => i.name)).toEqual(['light', 'dark']);
    expect(pick('/theme da', 'dark', 'run').send).toBe('/theme dark');
  });

  it('puts a skill in the composer, with hyphens, and waits for the user to send', () => {
    const { send, setText } = pick('/tidy', '/tidy-notes', 'run');
    expect(send).toBeNull();
    expect(setText).toHaveBeenCalledWith('/tidy-notes ');
  });

  it('offers the skills inside a sentence and keeps the words before the pick', () => {
    const { send, setText, result } = pick('clean it with /ti', '/tidy-notes', 'run');
    expect(send).toBeNull();
    expect(setText).toHaveBeenCalledWith('clean it with /tidy-notes ');
    expect(result.current.acVisible).toBe(false);
  });

  it('sends the message on Enter when the full skill name is typed already', () => {
    const { send, setText } = pick('clean it with /tidy-notes', '/tidy-notes', 'run');
    expect(send).toBe('clean it with /tidy-notes');
    expect(setText).not.toHaveBeenCalled();
  });

  it('narrows the list of /skills by the word after the colon, and a pick puts the skill in its place', () => {
    const { result, setText } = setupSlash('/skills:ti');
    expect(result.current.acItems.map((i) => i.name)).toEqual(['/tidy-notes']);
    act(() => { result.current.selectAcItem(result.current.acItems[0], 'run'); });
    expect(setText).toHaveBeenCalledWith('/tidy-notes ');
    expect(setupSlash('/skills ti').result.current.acVisible).toBe(false);
  });

  it('runs a prompt with no required argument', () => {
    expect(pick('/srv', '/srv:free', 'run').send).toBe('/srv:free ');
    expect(pick('/srv', '/srv:strict', 'run').send).toBeNull();
  });
});
