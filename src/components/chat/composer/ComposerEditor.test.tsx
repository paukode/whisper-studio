import React, { useEffect, useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render } from '@testing-library/react';
import type { JSONContent } from '@tiptap/core';

const api = vi.hoisted(() => ({
  get: vi.fn(() => Promise.resolve({})),
  put: vi.fn(() => Promise.resolve({})),
  post: vi.fn(() => Promise.resolve({})),
  del: vi.fn(() => Promise.resolve({})),
}));
vi.mock('@/api/client', () => api);

import { ComposerEditor, type ComposerHandle, type ComposerKeyContext } from './ComposerEditor';
import type { SkillLike } from '../composerMenus';
import { editorOf, pressKey, typeInto } from '@/test/composer';

/*
 * The composer's rich text box as its owner sees it: markdown in through
 * `value`, markdown out through onChange, the key context for the owner's
 * key rules, and the handle the `/` and `@` menus use.
 */

const SKILLS: SkillLike[] = [{ name: 'tidy-notes', enabled: true }];
const ATTRS = { id: 'composerUnderTest' };

interface HostProps {
  initial?: string;
  onChange?: (md: string) => void;
  onTextChange?: (text: string) => void;
  onKeyDown?: (event: KeyboardEvent, ctx: ComposerKeyContext) => boolean;
  onPasteFiles?: (files: File[]) => void;
  handle: React.RefObject<ComposerHandle | null>;
  /** Gets the host's setter, to change the value from outside. */
  exposeSetValue?: (set: (md: string) => void) => void;
}

/** A controlled owner: keeps the markdown in state, as ChatInput does. */
function Host({ initial = '', onChange, onTextChange, onKeyDown, onPasteFiles, handle, exposeSetValue }: HostProps) {
  const [value, setValue] = useState(initial);
  useEffect(() => exposeSetValue?.(setValue), [exposeSetValue]);
  return (
    <ComposerEditor
      ref={handle}
      value={value}
      onChange={(md) => {
        setValue(md);
        onChange?.(md);
      }}
      onTextChange={onTextChange}
      onKeyDown={onKeyDown}
      onPasteFiles={onPasteFiles}
      skills={SKILLS}
      placeholder="Message"
      attributes={ATTRS}
    />
  );
}

function setup(props: Omit<HostProps, 'handle'> = {}) {
  const handle = React.createRef<ComposerHandle>() as React.RefObject<ComposerHandle | null>;
  let setHostValue: ((md: string) => void) | null = null;
  const expose = (set: (md: string) => void) => {
    setHostValue = set;
  };
  const utils = render(<Host {...props} handle={handle} exposeSetValue={expose} />);
  const el = document.getElementById(ATTRS.id)!;
  const editor = editorOf(el);
  const setValue = (md: string) => act(() => setHostValue!(md));
  return { ...utils, handle, el, editor, setValue, composer: () => handle.current! };
}

/** All nodes of a type anywhere in the document. */
function nodesOfType(node: JSONContent, type: string): JSONContent[] {
  const own = node.type === type ? [node] : [];
  return own.concat(...(node.content ?? []).map((c) => nodesOfType(c, type)));
}

/** A paste event as the browser sends it, with the given clipboard. */
function pasteEvent(data: { text?: string; html?: string; files?: File[]; vscode?: string }): Event {
  const event = new Event('paste', { bubbles: true, cancelable: true });
  const types = [...(data.text != null ? ['text/plain'] : []), ...(data.html != null ? ['text/html'] : []), ...(data.files?.length ? ['Files'] : [])];
  Object.defineProperty(event, 'clipboardData', {
    value: {
      types,
      files: data.files ?? [],
      getData: (type: string) =>
        type === 'text/plain' ? (data.text ?? '') : type === 'text/html' ? (data.html ?? '') : type === 'vscode-editor-data' ? (data.vscode ?? '') : '',
    },
  });
  return event;
}

beforeEach(() => {
  api.post.mockClear();
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('ComposerEditor: value and onChange', () => {
  it('loads the markdown value as formatted content', () => {
    const { editor, composer } = setup({ initial: '- one\n- two' });
    expect(nodesOfType(editor.getJSON(), 'listItem')).toHaveLength(2);
    expect(composer().markdown()).toBe('- one\n- two');
  });

  it('gives onChange the markdown on each edit', () => {
    const onChange = vi.fn();
    const { el } = setup({ onChange });
    typeInto('one\ntwo', el);
    expect(onChange).toHaveBeenLastCalledWith('one\ntwo');
  });

  it('gives onChange the markdown of formatting the user made', () => {
    const onChange = vi.fn();
    const { editor } = setup({ onChange });
    act(() => {
      editor.chain().insertContent('plain ').toggleBold().insertContent('strong').run();
    });
    expect(onChange).toHaveBeenLastCalledWith('plain **strong**');
  });

  it('gives onTextChange the text before the caret', () => {
    const onTextChange = vi.fn();
    const { el, editor } = setup({ onTextChange });
    typeInto('hello world', el);
    act(() => {
      // Position 1 is the start of the paragraph: 7 is after "hello ".
      editor.commands.setTextSelection(7);
      editor.commands.insertContent('big ');
    });
    expect(onTextChange).toHaveBeenLastCalledWith('hello big ', false);
  });

  it('replaces the document on an outside value, without calling onChange', () => {
    const onChange = vi.fn();
    const { editor, setValue, composer } = setup({ initial: 'old text', onChange });
    setValue('> new quote\n\n1. step');
    expect(onChange).not.toHaveBeenCalled();
    expect(composer().markdown()).toBe('> new quote\n\n1. step');
    expect(nodesOfType(editor.getJSON(), 'blockquote')).toHaveLength(1);
    expect(nodesOfType(editor.getJSON(), 'orderedList')).toHaveLength(1);
  });

  it('clears the document when the value becomes empty (a clear after send)', () => {
    const { el, setValue, composer } = setup();
    typeInto('draft', el);
    setValue('');
    expect(composer().markdown()).toBe('');
  });

  it('does not reload its own echo, so the caret stays where the user put it', () => {
    const { el, editor } = setup();
    typeInto('abcdef', el);
    act(() => {
      editor.commands.setTextSelection(3);
      editor.commands.insertContent('X');
    });
    // The host re-rendered with the markdown the editor emitted.
    expect(editor.state.selection.from).toBe(4);
    expect(editor.getText()).toBe('abXcdef');
  });
});

describe('ComposerEditor: key context', () => {
  function keySetup(initial: string) {
    const seen: ComposerKeyContext[] = [];
    const onKeyDown = vi.fn((_e: KeyboardEvent, ctx: ComposerKeyContext) => {
      seen.push(ctx);
      return true;
    });
    const utils = setup({ initial, onKeyDown });
    act(() => utils.composer().caretToEnd());
    return { ...utils, seen, onKeyDown };
  }

  it('reports a plain paragraph as not in a list or code', () => {
    const { el, seen } = keySetup('just text');
    expect(pressKey('Enter', {}, el)).toBe(true);
    expect(seen).toEqual([{ inList: false, inCode: false, composing: false }]);
  });

  it('reports a list item', () => {
    const { el, seen } = keySetup('- one\n- two');
    pressKey('Enter', {}, el);
    expect(seen[0]).toMatchObject({ inList: true, inCode: false });
  });

  it('reports a code block', () => {
    const { el, seen } = keySetup('```\ncode\n```');
    pressKey('Enter', {}, el);
    expect(seen[0]).toMatchObject({ inList: false, inCode: true });
  });

  it('reports an open IME composition', () => {
    const { el, seen } = keySetup('text');
    pressKey('Enter', { isComposing: true }, el);
    act(() => {
      fireEvent.keyDown(el, { key: 'Process', keyCode: 229 });
    });
    expect(seen.map((c) => c.composing)).toEqual([true, true]);
  });

  it('leaves a key it did not handle to the editor', () => {
    const onKeyDown = vi.fn(() => false);
    const { el, composer } = setup({ initial: 'text', onKeyDown });
    act(() => composer().caretToEnd());
    expect(pressKey('Enter', {}, el)).toBe(true); // the editor split the block
    expect(onKeyDown).toHaveBeenCalledTimes(1);
  });
});

describe('ComposerEditor: the handle', () => {
  it('replaces the text before the caret with text', () => {
    const onChange = vi.fn();
    const { el, composer } = setup({ onChange });
    typeInto('see @fi', el);
    let out = '';
    act(() => {
      out = composer().replaceBeforeCaret(3, '@file.ts ');
    });
    expect(out).toBe('see @file.ts ');
    expect(composer().markdown()).toBe('see @file.ts ');
    expect(onChange).toHaveBeenLastCalledWith('see @file.ts ');
  });

  it('deletes the text before the caret when the insert is empty', () => {
    const { el, composer } = setup();
    typeInto('keep /x', el);
    act(() => {
      composer().replaceBeforeCaret(2, '');
    });
    expect(composer().markdown()).toBe('keep ');
  });

  it('replaces the text before the caret with a skill mention and a space', () => {
    const { el, editor, composer } = setup();
    typeInto('use /ti', el);
    let out = '';
    act(() => {
      out = composer().replaceBeforeCaret(3, { skill: 'tidy-notes' });
    });
    expect(out).toBe('use /tidy-notes ');
    const mentions = nodesOfType(editor.getJSON(), 'skillMention');
    expect(mentions.map((m) => m.attrs?.name)).toEqual(['tidy-notes']);
    // Typing goes on after the mention and its space.
    act(() => {
      editor.commands.insertContent('now');
    });
    expect(composer().markdown()).toBe('use /tidy-notes now');
  });

  it('shows a skill mention as one U+FFFC in the text before the caret, and a line break as a newline', () => {
    const { el, composer } = setup();
    typeInto('first\nuse /ti', el);
    act(() => {
      composer().replaceBeforeCaret(3, { skill: 'tidy-notes' });
    });
    expect(composer().textBeforeCaret()).toBe('first\nuse ￼ ');
  });

  it('puts a skill at the start of the first line, inside a leading list', () => {
    const { editor, composer } = setup({ initial: '- first\n- second' });
    act(() => composer().insertSkillAtStart('tidy-notes'));
    expect(composer().markdown()).toBe('- /tidy-notes first\n- second');
    const list = nodesOfType(editor.getJSON(), 'bulletList');
    expect(list).toHaveLength(1);
    expect(nodesOfType(list[0], 'skillMention')).toHaveLength(1);
  });

  it('puts a skill at the start of a plain message', () => {
    const { composer } = setup({ initial: 'tidy this' });
    act(() => composer().insertSkillAtStart('tidy-notes'));
    expect(composer().markdown()).toBe('/tidy-notes tidy this');
  });

  it('gives focusEnd after a quote a new empty paragraph with the caret in it', () => {
    const { editor, composer } = setup({ initial: '> quoted' });
    act(() => composer().focusEnd());
    const last = editor.state.doc.lastChild!;
    expect(last.type.name).toBe('paragraph');
    expect(last.content.size).toBe(0);
    const { $from } = editor.state.selection;
    expect($from.parent).toBe(last);
    // The empty paragraph does not change what goes out.
    expect(composer().markdown()).toBe('> quoted');
    // What the user types next is outside the quote.
    act(() => {
      editor.commands.insertContent('reply');
    });
    expect(composer().markdown()).toBe('> quoted\n\nreply');
  });

  it('adds no paragraph on focusEnd when the document ends in one', () => {
    const { editor, composer } = setup({ initial: 'one\n\ntwo' });
    const before = editor.state.doc.childCount;
    act(() => composer().focusEnd());
    expect(editor.state.doc.childCount).toBe(before);
    expect(editor.state.selection.from).toBe(editor.state.doc.content.size - 1);
  });
});

describe('ComposerEditor: paste', () => {
  it('keeps the lines of pasted plain text (a paste event)', () => {
    const onChange = vi.fn();
    const { el, composer } = setup({ onChange });
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'a\nb\n\nc' }));
    });
    expect(composer().markdown()).toBe('a\nb\n\nc');
    expect(onChange).toHaveBeenLastCalledWith('a\nb\n\nc');
  });

  it('keeps the lines of pasted plain text (view.pasteText)', () => {
    const { editor, composer } = setup();
    act(() => {
      editor.view.pasteText('a\nb\n\nc', pasteEvent({}) as ClipboardEvent);
    });
    expect(composer().markdown()).toBe('a\nb\n\nc');
  });

  it('keeps Windows line endings as lines', () => {
    const { el, composer } = setup();
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'a\r\nb\r\n\r\nc' }));
    });
    expect(composer().markdown()).toBe('a\nb\n\nc');
  });

  it('keeps the formatting of pasted HTML', () => {
    const { el, composer } = setup();
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'one two', html: '<ul><li>one</li><li><strong>two</strong></li></ul>' }));
    });
    expect(composer().markdown()).toBe('- one\n- **two**');
  });

  it('hands pasted files to onPasteFiles and inserts nothing', () => {
    const onPasteFiles = vi.fn();
    const onChange = vi.fn();
    const { el, composer } = setup({ initial: 'before', onPasteFiles, onChange });
    const file = new File(['x'], 'shot.png', { type: 'image/png' });
    const event = pasteEvent({ text: 'shot.png', files: [file] });
    act(() => {
      el.dispatchEvent(event);
    });
    expect(onPasteFiles).toHaveBeenCalledTimes(1);
    expect(onPasteFiles.mock.calls[0][0]).toEqual([file]);
    expect(event.defaultPrevented).toBe(true);
    expect(composer().markdown()).toBe('before');
    expect(onChange).not.toHaveBeenCalled();
  });
});

describe('ComposerEditor: skill mention click', () => {
  it('asks the server to reveal the clicked skill', () => {
    const { el, editor } = setup({ initial: 'use /tidy-notes now' });
    let at = -1;
    editor.state.doc.descendants((node, pos) => {
      if (node.type.name === 'skillMention') at = pos;
    });
    expect(at).toBeGreaterThan(-1);
    const span = el.querySelector('[data-skill="tidy-notes"]')!;
    expect(span).not.toBeNull();
    // jsdom has no layout: map the click point to the mention by hand.
    vi.spyOn(editor.view, 'posAtCoords').mockReturnValue({ pos: at, inside: at, affinity: 0 });
    act(() => {
      fireEvent.mouseDown(span, { button: 0, clientX: 1, clientY: 1 });
      fireEvent.mouseUp(span, { button: 0, clientX: 1, clientY: 1 });
    });
    expect(api.post).toHaveBeenCalledWith('/api/skills/tidy-notes/reveal', {});
  });

  it('does not call the reveal API for a click on plain text', () => {
    const { el, editor } = setup({ initial: 'plain words' });
    vi.spyOn(editor.view, 'posAtCoords').mockReturnValue({ pos: 3, inside: -1, affinity: 0 });
    const p = el.querySelector('p')!;
    act(() => {
      fireEvent.mouseDown(p, { button: 0, clientX: 1, clientY: 1 });
      fireEvent.mouseUp(p, { button: 0, clientX: 1, clientY: 1 });
    });
    expect(api.post).not.toHaveBeenCalled();
  });
});

/** A keydown on the editor; gives back whether its default was prevented. */
function keyDown(el: Element, init: KeyboardEventInit & { keyCode?: number }): boolean {
  const event = new KeyboardEvent('keydown', { bubbles: true, cancelable: true, ...init });
  if (init.keyCode) Object.defineProperty(event, 'keyCode', { value: init.keyCode });
  act(() => {
    el.dispatchEvent(event);
  });
  return event.defaultPrevented;
}

describe('ComposerEditor: keys the app owns', () => {
  it('leaves Escape to the app (the stream kill switch) when the owner does not use it', () => {
    const { el } = setup({ onKeyDown: () => false });
    expect(keyDown(el, { key: 'Escape', keyCode: 27 })).toBe(false);
  });

  it('cancels Escape when the owner uses it (an open menu, the edit box)', () => {
    const onKeyDown = vi.fn((e: KeyboardEvent) => e.key === 'Escape');
    const { el } = setup({ onKeyDown });
    expect(keyDown(el, { key: 'Escape', keyCode: 27 })).toBe(true);
    expect(onKeyDown).toHaveBeenCalledTimes(1);
  });

  it('leaves Cmd+B and Ctrl+B to the app (the sidebar toggle) and does not bold', () => {
    const { el, editor, composer } = setup({ initial: 'word' });
    act(() => {
      editor.commands.selectAll();
    });
    expect(keyDown(el, { key: 'b', keyCode: 66, metaKey: true })).toBe(false);
    expect(keyDown(el, { key: 'b', keyCode: 66, ctrlKey: true })).toBe(false);
    expect(composer().markdown()).toBe('word');
  });
});

describe('ComposerEditor: Shift+Enter in a code block', () => {
  it('adds a line of code and stays in the block', () => {
    const { editor, el, composer } = setup({ initial: '```\nabc\n```' });
    act(() => {
      editor.commands.focus('end');
    });
    pressKey('Enter', { shiftKey: true }, el);
    act(() => {
      editor.commands.insertContent({ type: 'text', text: 'def' });
    });
    expect(composer().markdown()).toBe('```\nabc\ndef\n```');
  });
});

describe('ComposerEditor: paste of code and tables', () => {
  it('pastes indented plain-text lines as a code block with the caret after it', () => {
    const { el, editor, composer } = setup();
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'def f():\n    return 1' }));
    });
    act(() => {
      editor.commands.insertContent({ type: 'text', text: 'why?' });
    });
    expect(composer().markdown()).toBe('```\ndef f():\n    return 1\n```\n\nwhy?');
  });

  it('pastes a multi-line VS Code copy as a code block in its language', () => {
    const { el, composer } = setup();
    const html = '<div style="white-space: pre;"><div>a = 1</div><div>b = 2</div></div>';
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'a = 1\nb = 2', html, vscode: JSON.stringify({ mode: 'python' }) }));
    });
    expect(composer().markdown()).toBe('```python\na = 1\nb = 2\n```');
  });

  it('pastes a one-line VS Code copy inline, so Enter still sends', () => {
    const { el, editor, composer } = setup({ initial: 'rename' });
    act(() => {
      editor.commands.focus('end');
      editor.commands.insertContent({ type: 'text', text: ' ' });
    });
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'fooBar', html: '<div style="white-space: pre;">fooBar</div>', vscode: JSON.stringify({ mode: 'typescript' }) }));
    });
    expect(composer().markdown()).toBe('rename fooBar');
    expect(editor.isActive('codeBlock')).toBe(false);
  });

  it('keeps the lines of an editor or terminal copy (one block per line) with no blank lines', () => {
    const { el, composer } = setup();
    const html = '<div style="white-space: pre;"><div>line one</div><div>line two</div></div>';
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'line one\nline two', html }));
    });
    expect(composer().markdown()).toBe('line one\nline two');
  });

  it('pastes a table as a markdown table, one row per line, and keeps the formatting around it', () => {
    const { el, editor, composer } = setup();
    const html = '<h2>Result</h2><table><tr><th>Name</th><th>Age</th></tr><tr><td>Alice</td><td>30</td></tr></table><p><strong>Note</strong></p>';
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'Result\nName\tAge\nAlice\t30\nNote', html }));
    });
    expect(composer().markdown()).toBe('## Result\n\n| Name | Age |\n| --- | --- |\n| Alice | 30 |\n\n**Note**');
    expect(nodesOfType(editor.getJSON() as JSONContent, 'heading')).toHaveLength(1);
  });

  it('keeps the formatting of Google Docs HTML, whose spans say white-space: pre-wrap', () => {
    const { el, editor } = setup();
    const span = (t: string) => `<span style="white-space:pre;white-space:pre-wrap;">${t}</span>`;
    const html = `<h1>${span('Plan')}</h1><ul><li><p><b>${span('Ship it')}</b></p></li></ul>`;
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'Plan\nShip it', html }));
    });
    const json = editor.getJSON() as JSONContent;
    expect(nodesOfType(json, 'heading')).toHaveLength(1);
    expect(nodesOfType(json, 'bulletList')).toHaveLength(1);
  });

  it('pastes indented code into a line that has text as a code block of its own', () => {
    const { el, editor, composer } = setup({ initial: 'Here is my code:' });
    act(() => {
      editor.commands.focus('end');
    });
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'def f():\n    return 1' }));
    });
    expect(composer().markdown()).toBe('Here is my code:\n\n```\ndef f():\n    return 1\n```');
  });

  it.each([
    ['an email line that starts with a space', 'Hi team,\n Thanks for the update'],
    ['an indented bullet list', '  - a\n  - b'],
    ['a signature', 'John Smith\n    Senior Engineer, Acme'],
  ])('keeps %s as text, not code', (_label, text) => {
    const { el, editor } = setup();
    act(() => {
      el.dispatchEvent(pasteEvent({ text }));
    });
    expect(nodesOfType(editor.getJSON() as JSONContent, 'codeBlock')).toEqual([]);
  });

  it('pastes text as usual when the owner takes no files (the edit box)', () => {
    const { el, composer } = setup();
    const file = new File(['x'], 'notes.txt', { type: 'text/plain' });
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'notes.txt', files: [file] }));
    });
    expect(composer().markdown()).toBe('notes.txt');
  });

  it('does not turn pasted underscores and stars into formatting', () => {
    const { el, editor } = setup();
    act(() => {
      el.dispatchEvent(pasteEvent({ text: 'call __init__ and 2 * 3 * 4' }));
    });
    expect(nodesOfType(editor.getJSON() as JSONContent, 'text').every((t) => !t.marks?.length)).toBe(true);
    expect(editor.getText()).toBe('call __init__ and 2 * 3 * 4');
  });
});

describe('ComposerEditor: loading keeps the text', () => {
  it('shows a reloaded draft exactly as it was typed', () => {
    const { editor, setValue, composer } = setup();
    typeInto('C:\\Users\\me\\_tmp and __init__', editor.view.dom);
    const sent = composer().markdown();
    setValue('other session');
    setValue(sent);
    expect(editor.getText()).toBe('C:\\Users\\me\\_tmp and __init__');
    expect(composer().markdown()).toBe(sent);
  });
});
