/**
 * A pick from the `@` menu: a workspace file or folder becomes a chip (the
 * `@query` text goes away), and any other mention is inserted as text.
 * A pick from the `/` menu: a skill becomes a skill mention, a command or a
 * prompt is inserted as text.
 */
import { renderHook, act } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

vi.mock('@/api/client', () => ({ get: vi.fn() }));

import { useChatAutocomplete } from './useChatAutocomplete';
import { fakeComposer } from '@/test/composer';

function setup(text: string) {
  const composer = fakeComposer(text);
  const onAttachWorkspacePath = vi.fn();
  const { result } = renderHook(() => useChatAutocomplete({
    composerRef: { current: composer },
    slashCommands: [],
    skills: [],
    mcpPrompts: [],
    mcpResources: [],
    sessions: [],
    agents: [{ name: 'explore', description: 'Read-only' }],
    workspace: true,
    onAttachWorkspacePath,
  }));
  return { result, composer, onAttachWorkspacePath };
}

describe('picking from the @ menu', () => {
  it('attaches a folder as a chip and removes the typed @query', () => {
    const { result, composer, onAttachWorkspacePath } = setup('look at @comp');

    act(() => { result.current.computeAutocomplete('look at @comp'); });
    act(() => {
      result.current.selectAcItem({ icon: 'folder', name: 'src/components/', desc: '', insert: '', kind: 'folder', path: 'src/components' });
    });

    expect(onAttachWorkspacePath).toHaveBeenCalledWith('src/components', true);
    expect(composer.text).toBe('look at ');
    expect(composer.edits).toEqual([{ length: '@comp'.length, insert: '' }]);
    expect(result.current.acVisible).toBe(false);
  });

  it('inserts an agent mention as text', () => {
    const { result, composer, onAttachWorkspacePath } = setup('ask @ag');

    act(() => { result.current.computeAutocomplete('ask @ag'); });
    const agent = result.current.acItems.find((i) => i.kind === 'agent')!;
    act(() => { result.current.selectAcItem(agent); });

    expect(composer.text).toBe('ask @agent-explore ');
    expect(composer.edits).toEqual([{ length: '@ag'.length, insert: '@agent-explore ' }]);
    expect(onAttachWorkspacePath).not.toHaveBeenCalled();
  });

  it('keeps the menu open on the file hint', () => {
    const { result, composer, onAttachWorkspacePath } = setup('@');

    act(() => { result.current.computeAutocomplete('@'); });
    act(() => { result.current.selectAcItem(result.current.acItems[0]); });

    expect(result.current.acItems[0].kind).toBe('hint');
    expect(result.current.acVisible).toBe(true);
    expect(onAttachWorkspacePath).not.toHaveBeenCalled();
    expect(composer.edits).toEqual([]);
  });
});

function setupSlash(text: string) {
  const composer = fakeComposer(text);
  const { result } = renderHook(() => useChatAutocomplete({
    composerRef: { current: composer },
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
  act(() => { result.current.computeAutocomplete(text); });
  return { result, composer };
}

describe('picking from the / menu', () => {
  const pick = (text: string, name: string, how: 'run' | 'complete') => {
    const { result, composer } = setupSlash(text);
    const item = result.current.acItems.find((i) => i.name === name)!;
    let send: string | null = null;
    act(() => { send = result.current.selectAcItem(item, how); });
    return { send, composer, result };
  };

  it('runs a command that needs no text on Enter', () => {
    const { send, composer } = pick('/mc', '/mcp', 'run');
    expect(send).toBe('/mcp ');
    expect(composer.text).toBe('/mcp ');
  });

  it('only completes on Tab', () => {
    const { send, composer } = pick('/mc', '/mcp', 'complete');
    expect(send).toBeNull();
    expect(composer.text).toBe('/mcp ');
  });

  it('waits for the text of a command that needs it', () => {
    const { send, composer } = pick('/ren', '/rename', 'run');
    expect(send).toBeNull();
    expect(composer.text).toBe('/rename ');
  });

  it('shows the options of a command, then runs the picked option', () => {
    const { send, result, composer } = pick('/the', '/theme', 'run');
    expect(send).toBeNull();
    expect(composer.text).toBe('/theme ');
    expect(result.current.acItems.map((i) => i.name)).toEqual(['light', 'dark']);
    expect(pick('/theme da', 'dark', 'run').send).toBe('/theme dark');
  });

  it('puts a skill in the composer, with hyphens, and waits for the user to send', () => {
    const { send, composer } = pick('/tidy', '/tidy-notes', 'run');
    expect(send).toBeNull();
    expect(composer.text).toBe('/tidy-notes ');
  });

  it('offers the skills inside a sentence and keeps the words before the pick', () => {
    const { send, composer, result } = pick('clean it with /ti', '/tidy-notes', 'run');
    expect(send).toBeNull();
    expect(composer.text).toBe('clean it with /tidy-notes ');
    expect(result.current.acVisible).toBe(false);
  });

  it('sends the message on Enter when the full skill name is typed already', () => {
    const { send, composer } = pick('clean it with /tidy-notes', '/tidy-notes', 'run');
    expect(send).toBe('clean it with /tidy-notes');
    expect(composer.edits).toEqual([]);
  });

  it('narrows the list of /skills by the word after the colon, and a pick puts the skill in its place', () => {
    const { result, composer } = setupSlash('/skills:ti');
    expect(result.current.acItems.map((i) => i.name)).toEqual(['/tidy-notes']);
    act(() => { result.current.selectAcItem(result.current.acItems[0], 'run'); });
    expect(composer.text).toBe('/tidy-notes ');
    expect(composer.edits).toEqual([{ length: '/skills:ti'.length, insert: { skill: 'tidy-notes' } }]);
    expect(setupSlash('/skills ti').result.current.acVisible).toBe(false);
  });

  it('runs a prompt with no required argument', () => {
    expect(pick('/srv', '/srv:free', 'run').send).toBe('/srv:free ');
    expect(pick('/srv', '/srv:strict', 'run').send).toBeNull();
  });
});

describe('what a pick inserts', () => {
  it('inserts a picked skill as a skill mention in place of the typed /query', () => {
    const { composer } = pick2('summarize with /ti', '/tidy-notes');
    expect(composer.edits).toEqual([{ length: '/ti'.length, insert: { skill: 'tidy-notes' } }]);
  });

  it('inserts a picked command and a picked prompt as text', () => {
    expect(pick2('/mc', '/mcp').composer.edits).toEqual([{ length: '/mc'.length, insert: '/mcp ' }]);
    expect(pick2('/srv', '/srv:free').composer.edits).toEqual([{ length: '/srv'.length, insert: '/srv:free ' }]);
  });

  it('inserts a picked @ mention as text', () => {
    const { result, composer } = setup('ask @ag');
    act(() => { result.current.computeAutocomplete('ask @ag'); });
    const agent = result.current.acItems.find((i) => i.kind === 'agent')!;
    act(() => { result.current.selectAcItem(agent, 'run'); });
    expect(composer.edits).toHaveLength(1);
    expect(typeof composer.edits[0].insert).toBe('string');
  });

  function pick2(text: string, name: string) {
    const { result, composer } = setupSlash(text);
    const item = result.current.acItems.find((i) => i.name === name)!;
    act(() => { result.current.selectAcItem(item, 'complete'); });
    return { composer };
  }
});
