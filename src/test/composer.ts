import { act, fireEvent } from '@testing-library/react';
import type { Editor } from '@tiptap/core';
import type { ComposerHandle } from '@/components/chat/composer/ComposerEditor';

/*
 * Test helpers for the composer's rich text editor (ComposerEditor).
 *
 * The editable element is a ProseMirror view, not a textarea: jsdom cannot
 * type into it, so tests change its document through the editor's commands
 * (which run the same change events as typing) and press keys with real
 * keydown events on the element, which reach the composer's key rules.
 */

/** The TipTap editor behind an editable element (default: the chat composer). */
export function editorOf(el: Element | null = document.getElementById('chatInput')): Editor {
  const editor = (el as (Element & { editor?: Editor }) | null)?.editor;
  if (!editor) throw new Error('no composer editor in the document');
  return editor;
}

/** Replace the composer's text with `text`, as if the user typed it, with
 *  the caret at its end. A change event runs, so the `/` and `@` menus and
 *  the draft follow. Newlines become line breaks. */
export function typeInto(text: string, el?: Element | null): void {
  const editor = editorOf(el);
  act(() => {
    editor.chain().clearContent(true).run();
    text.split('\n').forEach((line, i) => {
      if (i > 0) editor.commands.setHardBreak();
      if (line) editor.commands.insertContent({ type: 'text', text: line });
    });
  });
}

/** Press a key in the composer (default: the chat composer). Gives back
 *  whether the composer handled it (the event's default was prevented). */
export function pressKey(
  key: string,
  opts: { metaKey?: boolean; shiftKey?: boolean; isComposing?: boolean } = {},
  el: Element | null = document.getElementById('chatInput'),
): boolean {
  if (!el) throw new Error('no composer in the document');
  let handled = false;
  act(() => {
    handled = !fireEvent.keyDown(el, { key, code: key, ...opts });
  });
  return handled;
}

/** A stand-in for the editor handle, over plain text with the caret at the
 *  end: what the `/` and `@` menu hook needs, without an editor. `edits`
 *  records each replacement; a skill insert shows as `/name `. */
export function fakeComposer(initial = ''): ComposerHandle & {
  text: string;
  paragraphAtEnd: boolean;
  edits: Array<{ length: number; insert: string | { skill: string } }>;
} {
  const handle = {
    text: initial,
    edits: [] as Array<{ length: number; insert: string | { skill: string } }>,
    markdown: () => handle.text,
    textBeforeCaret: () => handle.text,
    replaceBeforeCaret: (length: number, insert: string | { skill: string }) => {
      handle.edits.push({ length, insert });
      const add = typeof insert === 'string' ? insert : `/${insert.skill} `;
      handle.text = handle.text.slice(0, handle.text.length - length) + add;
      return handle.text;
    },
    insertSkillAtStart: (name: string) => {
      handle.text = `/${name} ${handle.text}`;
    },
    rect: () => new DOMRect(0, 0, 0, 0),
    focus: () => {},
    focusEnd: () => {},
    /** Set false to stand for a document that ends in a list, quote or code block. */
    paragraphAtEnd: true,
    endsInParagraph: () => handle.paragraphAtEnd,
    caretToEnd: () => {},
  };
  return handle;
}
