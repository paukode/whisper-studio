import React, { useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { EditorContent, useEditor, type Editor, type UseEditorOptions } from '@tiptap/react';
import type { JSONContent } from '@tiptap/core';
import { Fragment, Slice, type Node as PMNode, type Schema } from '@tiptap/pm/model';
import { Selection } from '@tiptap/pm/state';
import type { EditorView } from '@tiptap/pm/view';
import type { SkillLike } from '../composerMenus';
import { revealSkill } from '../UserMessageText';
import { composerExtensions } from './composerExtensions';
import { docToMarkdown, markdownToHtml, PARSE_OPTIONS } from './composerMarkdown';

/** Where the caret is when a key goes down, for the owner's key rules. */
export interface ComposerKeyContext {
  /** Inside a list item: Enter makes the next item. */
  inList: boolean;
  /** Inside a code block: Enter is a newline. */
  inCode: boolean;
  /** An IME composition is open: Enter confirms it. */
  composing: boolean;
}

/** What the composer's owner can do with the editor. */
export interface ComposerHandle {
  /** The document as the markdown the composer sends. */
  markdown(): string;
  /** The plain text from the start to the caret: blocks and line breaks are
   *  newlines, a skill mention is U+FFFC. The `/` and `@` menus read it. */
  textBeforeCaret(): string;
  /** Replace the `length` characters before the caret (a typed `/name` or
   *  `@name`) with text, or with a skill mention and a space. Focuses the
   *  editor and gives back the new markdown. */
  replaceBeforeCaret(length: number, insert: string | { skill: string }): string;
  /** Put a skill mention and a space at the start of the first line. */
  insertSkillAtStart(name: string): void;
  /** The editor's box on screen (the menus open above it). */
  rect(): DOMRect | null;
  focus(): void;
  /** Focus with the caret at the end, in a paragraph of its own when the
   *  document ends in a quote, list or code block. */
  focusEnd(): void;
  /** Whether the document is empty or ends in a plain paragraph (text
   *  added to its markdown then continues that paragraph). */
  endsInParagraph(): boolean;
  /** The caret to the end, without taking focus. */
  caretToEnd(): void;
}

export interface ComposerEditorProps {
  /** The markdown shown. A value the editor did not emit itself (a session
   *  switch, dictation, a clear after send) replaces the document. */
  value: string;
  onChange: (markdown: string) => void;
  /** After each edit by the user, the text before the caret, and whether
   *  the caret is in a code block (where the menus stay closed). */
  onTextChange?: (textBeforeCaret: string, inCode: boolean) => void;
  /** Return true when the key was handled (it is then not typed). */
  onKeyDown?: (event: KeyboardEvent, ctx: ComposerKeyContext) => boolean;
  /** Files pasted from the clipboard. The text that comes with them is not
   *  inserted. */
  onPasteFiles?: (files: File[]) => void;
  skills: SkillLike[];
  placeholder: string;
  /** Attributes of the editable element (id, class, aria-*). */
  attributes: Record<string, string>;
  /** Class of the element around the editable one. */
  className?: string;
  autoFocus?: boolean;
}

const leafText = (node: PMNode) => (node.type.name === 'hardBreak' ? '\n' : '￼');

/** Whether pasted plain text looks like code: more than one line, an
 *  indented line, no list markers, and either two indented lines or a line
 *  that reads as code (brackets, `;`, `=`, or a `:` at the end). */
function looksLikeCode(lines: string[]): boolean {
  const filled = lines.filter((line) => line.trim() !== '');
  if (filled.length < 2 || filled.some((line) => /^\s*([-*+]|\d+[.)])\s/.test(line))) return false;
  const indented = filled.filter((line) => /^[ \t]+\S/.test(line)).length;
  if (indented === 0) return false;
  return indented >= 2 || filled.some((line) => /[{}();=]|:\s*$/.test(line));
}

/** Pasted plain text. Code (see looksLikeCode, or a copy from VS Code)
 *  becomes a code block of its own, so the indentation goes out as it was,
 *  with the caret on a new line after it. Other text keeps its lines:
 *  blank lines part paragraphs, other newlines are line breaks. */
function pastedTextSlice(schema: Schema, raw: string, code?: { language: string | null }): Slice {
  const text = raw.replace(/\r\n?/g, '\n').replace(/\n+$/, '');
  const lines = text.split('\n');
  if (code || looksLikeCode(lines)) {
    const block = schema.nodes.codeBlock.create({ language: code?.language ?? null }, text ? schema.text(text) : null);
    // Closed at the start: the code block splits the line it lands in
    // rather than joining it. Open at the end: text after the caret goes
    // to the new line.
    return new Slice(Fragment.from([block, schema.nodes.paragraph.create()]), 0, 1);
  }
  const paragraphs = text.split(/\n{2,}/).map((para) => {
    const inline: PMNode[] = [];
    para.split('\n').forEach((line, i) => {
      if (i > 0) inline.push(schema.nodes.hardBreak.create());
      if (line) inline.push(schema.text(line));
    });
    return schema.nodes.paragraph.create(null, inline);
  });
  return Slice.maxOpen(Fragment.from(paragraphs));
}

/** Whether pasted HTML is a copy from a code editor or a terminal: one
 *  block per line under `white-space: pre`, and no formatting (headings,
 *  lists, bold, links) the composer could keep. Its plain text is the copy. */
function isPreformattedCopy(html: string): boolean {
  if (!/white-space:\s*pre\s*(;|"|')/i.test(html)) return false;
  const body = new window.DOMParser().parseFromString(html, 'text/html').body;
  return !body.querySelector('p, h1, h2, h3, h4, h5, h6, ul, ol, li, blockquote, a, b, strong, i, em, table, pre');
}

/** A pasted table as a markdown table, written as text: the composer has
 *  no table node, the sent bubble shows it as a table, and the rest of the
 *  paste keeps its formatting. */
function tablesAsLines(html: string): string {
  if (!/<table[\s>]/i.test(html)) return html;
  const doc = new window.DOMParser().parseFromString(html, 'text/html');
  doc.querySelectorAll('table').forEach((table) => {
    const p = doc.createElement('p');
    const rows = Array.from(table.querySelectorAll('tr')).map((row) =>
      Array.from(row.querySelectorAll('th, td')).map((cell) => (cell.textContent ?? '').trim().replace(/\|/g, '\\|')));
    const lines = rows.map((cells) => `| ${cells.join(' | ')} |`);
    if (rows.length > 0) lines.splice(1, 0, `|${rows[0].map(() => ' --- ').join('|')}|`);
    lines.forEach((line, i) => {
      if (i > 0) p.appendChild(doc.createElement('br'));
      p.appendChild(doc.createTextNode(line));
    });
    table.replaceWith(p);
  });
  return doc.body.innerHTML;
}

/** The language VS Code names in its clipboard data, if any. */
function vscodeLanguage(data: string): string | null {
  try {
    const mode = (JSON.parse(data) as { mode?: unknown }).mode;
    return typeof mode === 'string' && mode !== 'plaintext' ? mode : null;
  } catch {
    return null;
  }
}

/** Replace the whole document with markdown: not an undo step, no change
 *  event, the caret at the end. */
function loadMarkdown(editor: Editor, markdown: string, skills: SkillLike[]): void {
  editor
    .chain()
    .command(({ tr }) => {
      tr.setMeta('addToHistory', false);
      return true;
    })
    .setContent(markdownToHtml(markdown, skills), { emitUpdate: false, parseOptions: PARSE_OPTIONS })
    .command(({ tr }) => {
      tr.setSelection(Selection.atEnd(tr.doc));
      return true;
    })
    .run();
}

/**
 * The chat's rich text box (TipTap on ProseMirror). It reads and writes
 * markdown (composerMarkdown.ts): typing `- `, `1. `, `> `, `#`, `**`,
 * backticks or ``` formats as you go, and the owner gets the markdown back.
 * Used by the composer and by the edit box of a sent message.
 */
export const ComposerEditor = React.forwardRef<ComposerHandle, ComposerEditorProps>(function ComposerEditor(props, ref) {
  // The editor is built once; its callbacks read the latest props here.
  const propsRef = useRef(props);
  propsRef.current = props;
  // The markdown the document last matched, so an echo of our own change
  // never reloads the document (which would move the caret).
  const shownRef = useRef(props.value);

  const editorRef = useRef<Editor | null>(null);
  // Built once: a new extension list on each render would set the options
  // of the editor again for nothing.
  const [extensions] = useState(() => composerExtensions(() => propsRef.current.placeholder));
  // The first document only: later values load through the layout effect.
  const [initialContent] = useState(() => markdownToHtml(props.value, props.skills));
  // Rebuilt only when the attributes change (aria-expanded, the
  // placeholder): the editor then takes the new ones.
  const editorProps = useMemo<NonNullable<UseEditorOptions['editorProps']>>(() => {
    /** The owner's key rule for this key, with where the caret is. */
    const ownerKey = (view: EditorView, event: KeyboardEvent): boolean => {
      const on = propsRef.current.onKeyDown;
      const ed = editorRef.current;
      if (!on || !ed) return false;
      return on(event, {
        inList: ed.isActive('listItem'),
        inCode: ed.isActive('codeBlock'),
        composing: view.composing || event.isComposing || event.keyCode === 229,
      });
    };
    return {
      attributes: props.attributes,
      handleDOMEvents: {
        // ProseMirror cancels Escape and Cmd+B even when nothing in the editor
        // uses them. They belong to the app (stop the running turn, show or
        // hide the sidebar), so the editor leaves them alone: returning true
        // here skips ProseMirror's own key handling.
        keydown: (view, event) => {
          const mod = event.metaKey || event.ctrlKey;
          if (mod && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'b') return true;
          if (event.key !== 'Escape') return false;
          if (ownerKey(view, event)) event.preventDefault();
          return true;
        },
      },
      handleKeyDown: ownerKey,
      handlePaste: (view, event) => {
        const data = event.clipboardData;
        if (!data) return false;
        const files = Array.from(data.files ?? []);
        const onFiles = propsRef.current.onPasteFiles;
        if (files.length > 0 && onFiles) {
          onFiles(files);
          return true;
        }
        // In a code block ProseMirror pastes the plain text as code.
        if (editorRef.current?.isActive('codeBlock')) return false;
        const text = data.getData?.('text/plain') ?? '';
        const html = data.getData?.('text/html') ?? '';
        const vscode = data.getData?.('vscode-editor-data') ?? '';
        // A copy from a code editor or a terminal (its HTML is one block per
        // line), or plain text that looks like code: the plain text keeps the
        // lines and the indentation. Pasted here, not through
        // clipboardTextParser: ProseMirror opens that slice at the start, which
        // would join the code to the line at the caret.
        const plainCode = !html && looksLikeCode(text.replace(/\r\n?/g, '\n').split('\n'));
        if (!text || !(vscode || plainCode || isPreformattedCopy(html))) return false;
        const code = vscode && /\n/.test(text.trim()) ? { language: vscodeLanguage(vscode) } : undefined;
        view.dispatch(
          view.state.tr
            .replaceSelection(pastedTextSlice(view.state.schema, text, code))
            .scrollIntoView()
            .setMeta('paste', true)
            .setMeta('uiEvent', 'paste'),
        );
        return true;
      },
      // A dropped file is the form's (it becomes a chip): never its text.
      handleDrop: (_view, event, _slice, moved) => {
        if (moved) return false;
        return Array.from(event.dataTransfer?.files ?? []).length > 0;
      },
      clipboardTextParser: (text, _context, _plain, view) => pastedTextSlice(view.state.schema, text),
      transformPastedHTML: tablesAsLines,
      handleClickOn: (_view, _pos, node) => {
        if (node.type.name !== 'skillMention') return false;
        revealSkill(String(node.attrs.name));
        return true;
      },
    };
  }, [props.attributes]);

  const editor = useEditor({
    extensions,
    content: initialContent,
    parseOptions: PARSE_OPTIONS,
    autofocus: props.autoFocus ? 'end' : false,
    editorProps,
    // A paste never turns text into formatting (`__init__` stays as pasted);
    // formatting comes from what the user types and from pasted HTML.
    enablePasteRules: false,
    onUpdate: ({ editor: ed }) => {
      const markdown = docToMarkdown(ed.state.doc);
      shownRef.current = markdown;
      propsRef.current.onChange(markdown);
      const sel = ed.state.selection;
      propsRef.current.onTextChange?.(ed.state.doc.textBetween(0, sel.from, '\n', leafText), ed.isActive('codeBlock'));
    },
  });
  editorRef.current = editor;

  // A new placeholder shows at once: an empty transaction redraws it.
  useEffect(() => {
    if (!editor || editor.isDestroyed) return;
    editor.view.dispatch(editor.state.tr.setMeta('addToHistory', false));
  }, [editor, props.placeholder]);

  // A value from outside replaces the document before the next paint.
  useLayoutEffect(() => {
    if (!editor || editor.isDestroyed || props.value === shownRef.current) return;
    shownRef.current = props.value;
    loadMarkdown(editor, props.value, propsRef.current.skills);
  }, [editor, props.value]);

  useImperativeHandle(ref, () => ({
    markdown: () => (editor ? docToMarkdown(editor.state.doc) : shownRef.current),
    textBeforeCaret: () => {
      if (!editor) return '';
      return editor.state.doc.textBetween(0, editor.state.selection.from, '\n', leafText);
    },
    replaceBeforeCaret: (length, insert) => {
      if (!editor) return shownRef.current;
      const to = editor.state.selection.from;
      const range = { from: Math.max(0, to - length), to };
      const content: JSONContent[] = typeof insert === 'string'
        ? (insert ? [{ type: 'text', text: insert }] : [])
        : [{ type: 'skillMention', attrs: { name: insert.skill } }, { type: 'text', text: ' ' }];
      const chain = editor.chain().focus();
      (content.length ? chain.insertContentAt(range, content) : chain.deleteRange(range)).run();
      return docToMarkdown(editor.state.doc);
    },
    insertSkillAtStart: (name) => {
      if (!editor) return;
      let at = 1;
      let found = false;
      editor.state.doc.descendants((node, pos) => {
        if (found) return false;
        if (node.isTextblock) {
          at = pos + 1;
          found = true;
          return false;
        }
        return true;
      });
      editor.chain().focus().insertContentAt(at, [
        { type: 'skillMention', attrs: { name } },
        { type: 'text', text: ' ' },
      ]).run();
    },
    rect: () => (editor ? editor.view.dom.getBoundingClientRect() : null),
    focus: () => {
      editor?.commands.focus();
    },
    focusEnd: () => {
      if (!editor) return;
      const last = editor.state.doc.lastChild;
      if (last && last.type.name !== 'paragraph') {
        const { tr, schema } = editor.state;
        editor.view.dispatch(tr.insert(tr.doc.content.size, schema.nodes.paragraph.create()));
      }
      editor.commands.focus('end');
    },
    endsInParagraph: () => {
      const last = editor?.state.doc.lastChild;
      return !last || last.type.name === 'paragraph';
    },
    caretToEnd: () => {
      if (!editor) return;
      editor.view.dispatch(editor.state.tr.setSelection(Selection.atEnd(editor.state.doc)));
    },
  }), [editor]);

  return <EditorContent editor={editor} className={props.className} />;
});
