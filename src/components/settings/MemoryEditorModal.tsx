import React, { useCallback, useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { EditorContent, useEditor, useEditorState, type Editor } from '@tiptap/react';
import StarterKit from '@tiptap/starter-kit';
import { Markdown } from '@tiptap/markdown';
import { get, put } from '@/api/client';
import { ApiError } from '@/types/api';
import { useBackdropDismiss } from '@/hooks/useBackdropDismiss';
import { sessionFolder, useSessionStore } from '@/stores/sessionStore';

interface MemoryEditorModalProps {
  isOpen: boolean;
  onClose: () => void;
}

interface WhisperMd {
  content: string;
  path?: string;
}

const folderName = (p: string): string => p.split('/').filter(Boolean).pop() || p;
const errorText = (err: unknown): string => (err instanceof ApiError ? err.message : 'unknown error');

/**
 * Project memory: the WHISPER.md of the session's own folder. The file lives
 * in the project's folder under the data root (never inside the folder), as
 * GET /api/whisper-md names it, and the assistant reads it on every turn there. A session with no folder has none,
 * so the editor opens only for a session in a folder.
 */
export const MemoryEditorModal: React.FC<MemoryEditorModalProps> = ({ isOpen, onClose }) => {
  const folder = useSessionStore((s) => sessionFolder(s.currentSessionId));
  if (!isOpen || !folder) return null;
  return <ProjectMemoryDialog key={folder} folder={folder} onClose={onClose} />;
};

const ProjectMemoryDialog: React.FC<{ folder: string; onClose: () => void }> = ({ folder, onClose }) => {
  const { data, isLoading, isError, error, dataUpdatedAt } = useQuery({
    queryKey: ['whisper-md', folder],
    queryFn: () => get<WhisperMd>(`/api/whisper-md?folder=${encodeURIComponent(folder)}`),
    staleTime: 0,
  });
  const [dirty, setDirty] = useState(false);
  const [confirming, setConfirming] = useState(false);

  // Leaving with unsaved changes asks first: Cancel, x, Escape and a
  // backdrop press all come here.
  const requestClose = useCallback(() => {
    if (dirty) setConfirming(true);
    else onClose();
  }, [dirty, onClose]);
  const backdrop = useBackdropDismiss(requestClose);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') { e.preventDefault(); requestClose(); }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [requestClose]);

  const name = folderName(folder);
  return (
    <div className="settings-overlay" id="memoryOverlay" {...backdrop}>
      <div className="settings-container pm-dialog" role="dialog" aria-label={`Project memory for ${name}`} onClick={(e) => e.stopPropagation()}>
        <div className="pm-head">
          <h2>Project memory</h2>
          <span className="pm-folder">{name}</span>
          <button className="btn-icon settings-close" id="memoryClose" aria-label="Close" onClick={requestClose} type="button">×</button>
        </div>
        <div className="pm-path">{data?.path ? `${data.path} · ` : ''}read on every turn in {name}</div>
        {isLoading ? (
          <div className="pm-doc" aria-busy="true">
            <span className="skeleton skeleton-text" style={{ width: '90%' }} />
            <span className="skeleton skeleton-text" style={{ width: '75%' }} />
          </div>
        ) : isError || !data ? (
          <>
            {/* No editor and no Save: saving over a file that could not be
                read would replace its instructions. */}
            <div className="pm-doc pm-error">Load failed: {errorText(error)}</div>
            <div className="pm-foot">
              <span className="pm-status" />
              <button className="btn btn-sm" type="button" onClick={onClose}>Close</button>
            </div>
          </>
        ) : (
          <RichMarkdown
            key={dataUpdatedAt}
            folder={folder}
            initial={data.content}
            confirming={confirming}
            onDirty={setDirty}
            onKeepEditing={() => setConfirming(false)}
            onClose={onClose}
            requestClose={requestClose}
          />
        )}
      </div>
    </div>
  );
};

interface RichMarkdownProps {
  folder: string;
  initial: string;
  confirming: boolean;
  onDirty: (dirty: boolean) => void;
  onKeepEditing: () => void;
  onClose: () => void;
  requestClose: () => void;
}

/** The rich text editor: formatted text on screen, markdown on disk. */
const RichMarkdown: React.FC<RichMarkdownProps> = ({
  folder, initial, confirming, onDirty, onKeepEditing, onClose, requestClose,
}) => {
  // The markdown last saved, as the editor writes it, so opening a file never
  // counts as a change even when the editor spaces it differently.
  const [saved, setSaved] = useState<string | null>(null);
  const [status, setStatus] = useState('');
  const [saving, setSaving] = useState(false);

  const editor = useEditor({
    extensions: [StarterKit, Markdown],
    content: initial,
    contentType: 'markdown',
    editorProps: { attributes: { class: 'pm-prose', 'aria-label': 'WHISPER.md' } },
    onCreate: ({ editor: e }) => setSaved(e.getMarkdown()),
  });

  const state = useEditorState({
    editor,
    selector: ({ editor: e }) => ({
      markdown: e?.getMarkdown() ?? '',
      canUndo: e?.can().undo() ?? false,
      canRedo: e?.can().redo() ?? false,
    }),
  });
  const dirty = saved !== null && state !== null && state.markdown !== saved;
  useEffect(() => onDirty(dirty), [dirty, onDirty]);

  const save = useCallback(async () => {
    if (!editor) return;
    const markdown = editor.getMarkdown();
    setSaving(true);
    setStatus('');
    try {
      await put('/api/whisper-md', { folder, content: markdown });
      setSaved(markdown);
      setStatus('Saved');
    } catch (err) {
      setStatus(`Save failed: ${errorText(err)}`);
    } finally {
      setSaving(false);
    }
  }, [editor, folder]);

  return (
    <>
      <Toolbar editor={editor} canUndo={state?.canUndo ?? false} canRedo={state?.canRedo ?? false} />
      <div className="pm-doc" onClick={() => editor?.commands.focus()}>
        <EditorContent editor={editor} />
      </div>
      <div className="pm-foot">
        {confirming ? (
          <>
            <span className="pm-status pm-ask">Discard your changes?</span>
            <button className="btn btn-sm" type="button" onClick={onKeepEditing}>Keep editing</button>
            <button className="btn btn-sm" type="button" onClick={onClose}>Discard</button>
          </>
        ) : (
          <>
            <span className="pm-status" role="status">{status && !dirty ? status : dirty ? 'Unsaved changes' : status || 'No changes'}</span>
            <button className="btn btn-sm" type="button" onClick={requestClose}>{dirty ? 'Cancel' : 'Close'}</button>
            <button className="btn btn-primary btn-sm" type="button" id="memorySaveBtn" disabled={!dirty || saving} onClick={() => void save()}>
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
  { key: 'code', label: 'Code', icon: <span className="pm-code">{'</>'}</span>, run: (e) => e.chain().focus().toggleCode().run(), active: (e) => e.isActive('code') },
];

function ListIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="M9 6h11M9 12h11M9 18h11" /><circle cx="4" cy="6" r="1" /><circle cx="4" cy="12" r="1" /><circle cx="4" cy="18" r="1" />
    </svg>
  );
}

const Toolbar: React.FC<{ editor: Editor | null; canUndo: boolean; canRedo: boolean }> = ({ editor, canUndo, canRedo }) => (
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
