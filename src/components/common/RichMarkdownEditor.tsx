import React, { useCallback, useEffect, useState } from 'react';
import { EditorContent, useEditor, useEditorState, type Editor } from '@tiptap/react';
import StarterKit from '@tiptap/starter-kit';
import { Markdown } from '@tiptap/markdown';
import { Table, TableCell, TableHeader, TableRow } from '@tiptap/extension-table';
import { ApiError } from '@/types/api';

/** A question that takes the place of the footer until it is answered. */
export interface FooterQuestion {
  text: string;
  cancelLabel: string;
  confirmLabel: string;
  onCancel: () => void;
  onConfirm: () => void;
}

export interface RichMarkdownEditorProps {
  /** The markdown to edit. Remount (a new key) to load other text. */
  initial: string;
  /** Accessible name of the editable document. */
  ariaLabel: string;
  /** Writes the markdown. A rejection shows "Save failed" with its message. */
  onSave: (markdown: string) => Promise<unknown>;
  /** Cancel or Close in the footer. The owner decides whether to ask first. */
  requestClose: () => void;
  /** Reports changes not saved yet: the body or `extraDirty`. */
  onDirty?: (dirty: boolean) => void;
  /** Unsaved changes outside the editor, such as header fields. */
  extraDirty?: boolean;
  /** Shown in place of the footer while set. */
  question?: FooterQuestion | null;
  /** Buttons at the left of the footer. */
  footerStart?: React.ReactNode;
  /** Label of the button that calls requestClose. Default: Cancel with changes, Close without. */
  cancelLabel?: string;
  /** id of the Save button. */
  saveId?: string;
}

const errorText = (err: unknown): string => (err instanceof ApiError ? err.message : 'unknown error');

/**
 * The editor's markdown in a stable form: no run of more than one blank line
 * outside code blocks and no trailing blank lines. The table extension adds
 * blank lines after a table when the cursor enters it, which would mark an
 * unchanged file as changed and leave stray blank lines in the saved file.
 */
export function tidyMarkdown(markdown: string): string {
  const out: string[] = [];
  let fence = false;
  for (const line of markdown.split('\n')) {
    if (/^\s*(```|~~~)/.test(line)) fence = !fence;
    if (!fence && line.trim() === '' && (out.length === 0 || out[out.length - 1].trim() === '')) continue;
    out.push(line);
  }
  while (out.length && out[out.length - 1].trim() === '') out.pop();
  return out.join('\n');
}

/**
 * The rich text editor: formatted text on screen, markdown on disk. Toolbar,
 * document, and a footer with the save status, Cancel and Save. Save is on
 * only while something changed; the baseline is the editor's own first
 * markdown, so opening a file never counts as a change even when the editor
 * spaces it differently.
 */
export const RichMarkdownEditor: React.FC<RichMarkdownEditorProps> = ({
  initial, ariaLabel, onSave, requestClose, onDirty, extraDirty = false, question, footerStart, cancelLabel, saveId,
}) => {
  const [saved, setSaved] = useState<string | null>(null);
  const [status, setStatus] = useState('');
  const [saving, setSaving] = useState(false);

  const editor = useEditor({
    // Tables are GitHub markdown tables on disk; without the extension a
    // table in the file would be dropped on the first save.
    extensions: [StarterKit, Markdown, Table.configure({ resizable: false }), TableRow, TableHeader, TableCell],
    content: initial,
    contentType: 'markdown',
    editorProps: { attributes: { class: 'pm-prose', 'aria-label': ariaLabel } },
    onCreate: ({ editor: e }) => setSaved(tidyMarkdown(e.getMarkdown())),
  });

  const state = useEditorState({
    editor,
    selector: ({ editor: e }) => ({
      markdown: e ? tidyMarkdown(e.getMarkdown()) : '',
      canUndo: e?.can().undo() ?? false,
      canRedo: e?.can().redo() ?? false,
      inTable: e?.isActive('table') ?? false,
    }),
  });
  const bodyDirty = saved !== null && state !== null && state.markdown !== saved;
  const dirty = bodyDirty || extraDirty;
  useEffect(() => onDirty?.(dirty), [dirty, onDirty]);

  const save = useCallback(async () => {
    if (!editor) return;
    const markdown = tidyMarkdown(editor.getMarkdown());
    setSaving(true);
    setStatus('');
    try {
      await onSave(markdown);
      setSaved(markdown);
      setStatus('Saved');
    } catch (err) {
      setStatus(`Save failed: ${errorText(err)}`);
    } finally {
      setSaving(false);
    }
  }, [editor, onSave]);

  return (
    <>
      <Toolbar editor={editor} canUndo={state?.canUndo ?? false} canRedo={state?.canRedo ?? false} inTable={state?.inTable ?? false} />
      <div className="pm-doc" onClick={() => editor?.commands.focus()}>
        <EditorContent editor={editor} />
      </div>
      <div className="pm-foot">
        {question ? (
          <>
            <span className="pm-status pm-ask">{question.text}</span>
            <button className="btn btn-sm" type="button" onClick={question.onCancel}>{question.cancelLabel}</button>
            <button className="btn btn-sm" type="button" onClick={question.onConfirm}>{question.confirmLabel}</button>
          </>
        ) : (
          <>
            {footerStart}
            <span className="pm-status" role="status">{status && !dirty ? status : dirty ? 'Unsaved changes' : status || 'No changes'}</span>
            <button className="btn btn-sm" type="button" onClick={requestClose}>{cancelLabel ?? (dirty ? 'Cancel' : 'Close')}</button>
            <button className="btn btn-primary btn-sm" type="button" id={saveId} disabled={!dirty || saving} onClick={() => void save()}>
              Save
            </button>
          </>
        )}
      </div>
    </>
  );
};

const TOOLS: { key: string; label: string; icon: React.ReactNode; run: (e: Editor) => void; active: (e: Editor) => boolean }[] = [
  { key: 'h', label: 'Heading', icon: <b>H</b>, run: (e) => e.chain().focus().toggleHeading({ level: 2 }).run(), active: (e) => e.isActive('heading') },
  { key: 'b', label: 'Bold', icon: <b>B</b>, run: (e) => e.chain().focus().toggleBold().run(), active: (e) => e.isActive('bold') },
  { key: 'i', label: 'Italic', icon: <i>I</i>, run: (e) => e.chain().focus().toggleItalic().run(), active: (e) => e.isActive('italic') },
  { key: 'ul', label: 'Bulleted list', icon: <ListIcon />, run: (e) => e.chain().focus().toggleBulletList().run(), active: (e) => e.isActive('bulletList') },
  { key: 'ol', label: 'Numbered list', icon: <span className="pm-ol">1.</span>, run: (e) => e.chain().focus().toggleOrderedList().run(), active: (e) => e.isActive('orderedList') },
  { key: 'table', label: 'Table', icon: <TableIcon />, run: (e) => e.chain().focus().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run(), active: (e) => e.isActive('table') },
  { key: 'code', label: 'Code', icon: <span className="pm-code">{'</>'}</span>, run: (e) => e.chain().focus().toggleCode().run(), active: (e) => e.isActive('code') },
];

// Shown only while the cursor is in a table.
const TABLE_TOOLS: { key: string; label: string; text: string; run: (e: Editor) => void }[] = [
  { key: 'row+', label: 'Add row below', text: '+ Row', run: (e) => e.chain().focus().addRowAfter().run() },
  { key: 'col+', label: 'Add column right', text: '+ Col', run: (e) => e.chain().focus().addColumnAfter().run() },
  { key: 'row-', label: 'Delete row', text: '- Row', run: (e) => e.chain().focus().deleteRow().run() },
  { key: 'col-', label: 'Delete column', text: '- Col', run: (e) => e.chain().focus().deleteColumn().run() },
  { key: 'tbl-', label: 'Delete table', text: 'Delete table', run: (e) => e.chain().focus().deleteTable().run() },
];

function TableIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <rect x="3" y="4" width="18" height="16" rx="2" /><path d="M3 10h18M3 15h18M9 4v16M15 4v16" />
    </svg>
  );
}

function ListIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="M9 6h11M9 12h11M9 18h11" /><circle cx="4" cy="6" r="1" /><circle cx="4" cy="12" r="1" /><circle cx="4" cy="18" r="1" />
    </svg>
  );
}

const Toolbar: React.FC<{ editor: Editor | null; canUndo: boolean; canRedo: boolean; inTable: boolean }> = ({ editor, canUndo, canRedo, inTable }) => (
  <div className="pm-toolbar" role="toolbar" aria-label="Formatting">
    {TOOLS.map((t) => (
      <button
        key={t.key}
        type="button"
        className={`pm-tool${editor && t.active(editor) ? ' on' : ''}`}
        title={t.label}
        aria-label={t.label}
        onMouseDown={(e) => e.preventDefault()}
        onClick={() => editor && t.run(editor)}
      >
        {t.icon}
      </button>
    ))}
    {inTable && (
      <>
        <span className="pm-sep" />
        {TABLE_TOOLS.map((t) => (
          <button
            key={t.key}
            type="button"
            className="pm-tool pm-tool-text"
            title={t.label}
            aria-label={t.label}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => editor && t.run(editor)}
          >
            {t.text}
          </button>
        ))}
      </>
    )}
    <span className="pm-sep" />
    <button type="button" className="pm-tool" title="Undo (Cmd+Z)" aria-label="Undo" disabled={!canUndo} onClick={() => editor?.chain().focus().undo().run()}>
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M9 14 4 9l5-5" /><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11" /></svg>
    </button>
    <button type="button" className="pm-tool" title="Redo (Shift+Cmd+Z)" aria-label="Redo" disabled={!canRedo} onClick={() => editor?.chain().focus().redo().run()}>
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="m15 14 5-5-5-5" /><path d="M20 9H9.5a5.5 5.5 0 0 0 0 11H13" /></svg>
    </button>
    <span className="pm-hint">Saved as markdown</span>
  </div>
);
