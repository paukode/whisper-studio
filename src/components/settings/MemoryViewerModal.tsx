import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { get, put, post, del as apiDel } from '@/api/client';
import { ApiError } from '@/types/api';
import { useUIStore } from '@/stores/uiStore';
import { sessionFolder, useSessionStore } from '@/stores/sessionStore';
import { toError } from '@/utils/toError';
import { useBackdropDismiss } from '@/hooks/useBackdropDismiss';
import { HelpTip } from '@/components/common/HelpTip';
import { RichMarkdownEditor, type FooterQuestion } from '@/components/common/RichMarkdownEditor';
import { MEMORY_TYPES, parseMemoryFile, serializeMemoryFile, type MemoryHeader } from './memoryFrontmatter';

interface MemoryFileMeta {
  filename: string;
  name: string;
  description: string;
  type: string;
  scope: 'global' | 'project';
  mtime: string;
  size: number;
}

interface MemoryTier {
  scope: 'global' | 'project';
  files: MemoryFileMeta[];
  index: string;
}

interface MemoryListing {
  tiers: MemoryTier[];
  has_project: boolean;
}

interface MemoryViewerModalProps {
  isOpen: boolean;
  onClose: () => void;
}

type Scope = 'global' | 'project';

/** A question in the editor footer: discard changes before leaving, or delete the file. */
type Ask = { kind: 'discard'; then: () => void } | { kind: 'delete' };

const ABOUT =
  'Global memory: facts about you and how you work, used in every session.\n' +
  "Project memory: facts about this session's folder, used only in sessions there.\n" +
  'The assistant writes these files itself; you can edit them here.';

const errorText = (err: unknown): string => (err instanceof ApiError ? err.message : 'unknown error');

/**
 * The memory files the assistant keeps, in two tiers (Global and Project).
 * A list first; a click opens the fact in the same dialog with its header as
 * fields and its body in the rich text editor. Distinct from
 * MemoryEditorModal, which edits the hand-written WHISPER.md.
 */
export const MemoryViewerModal: React.FC<MemoryViewerModalProps> = ({ isOpen, onClose }) => {
  const [tab, setTab] = useState<Scope>('global');
  // The project tier is the memory of the session in view: its own folder.
  const folder = useSessionStore((s) => sessionFolder(s.currentSessionId));
  const inFolder = `&folder=${encodeURIComponent(folder)}`;
  const [selected, setSelected] = useState<string | null>(null);
  const [ask, setAsk] = useState<Ask | null>(null);
  const [dirty, setDirty] = useState(false);
  const addToast = useUIStore((s) => s.addToast);
  const queryClient = useQueryClient();

  const { data: listing, isLoading, isError, error: listingError } = useQuery({
    queryKey: ['memory-listing', folder],
    queryFn: () => get<MemoryListing>(`/api/memory?folder=${encodeURIComponent(folder)}`),
    enabled: isOpen,
    staleTime: 0,
  });

  const tier = useMemo(() => listing?.tiers.find((t) => t.scope === tab), [listing, tab]);

  const {
    data: fileContent,
    isError: fileError,
    dataUpdatedAt,
  } = useQuery({
    queryKey: ['memory-file', tab, selected, folder],
    queryFn: () =>
      get<{ content: string }>(
        `/api/memory/file?scope=${tab}&filename=${encodeURIComponent(selected ?? '')}${inFolder}`,
      ),
    enabled: isOpen && !!selected,
    staleTime: 0,
  });

  // Seed the editor per FETCH (dataUpdatedAt), not once per file: reopening
  // the dialog refetches (staleTime 0) and must show the current file on
  // disk, or Save would overwrite what the assistant wrote in the meantime.
  // The refetch after our own Save returns the text we wrote: that one keeps
  // the editor (and its "Saved" status). During-render previous-value pattern.
  const [seenAt, setSeenAt] = useState(0);
  const [seed, setSeed] = useState<{ at: number; content: string } | null>(null);
  const [written, setWritten] = useState<string | null>(null);
  if (selected && fileContent !== undefined && dataUpdatedAt !== seenAt) {
    setSeenAt(dataUpdatedAt);
    if (!seed || fileContent.content !== written) setSeed({ at: dataUpdatedAt, content: fileContent.content });
  }

  const refresh = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: ['memory-listing'] });
    void queryClient.invalidateQueries({ queryKey: ['memory-file'] });
  }, [queryClient]);

  const closeFile = useCallback(() => {
    setSelected(null);
    setSeenAt(0);
    setSeed(null);
    setWritten(null);
    setAsk(null);
    setDirty(false);
  }, []);

  // The dialog stays mounted while closed (AppShell renders it with
  // isOpen=false), so drop the open file on close: the next open shows the
  // list. During-render previous-value pattern (lint bans setState in effects).
  const [wasOpen, setWasOpen] = useState(isOpen);
  if (wasOpen !== isOpen) {
    setWasOpen(isOpen);
    if (!isOpen) closeFile();
  }

  // Back, Cancel, x, Escape and a backdrop press: ask first when a field or
  // the body has unsaved changes.
  const requestLeave = useCallback(
    (then: () => void) => {
      if (selected && dirty) setAsk({ kind: 'discard', then });
      else then();
    },
    [selected, dirty],
  );
  const requestClose = useCallback(() => requestLeave(onClose), [requestLeave, onClose]);
  const requestBack = useCallback(() => requestLeave(closeFile), [requestLeave, closeFile]);
  const backdrop = useBackdropDismiss(requestClose);

  useEffect(() => {
    if (!isOpen) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        requestClose();
      }
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, requestClose]);

  const saveFile = useCallback(
    async (content: string) => {
      if (!selected) return;
      await put('/api/memory/file', { scope: tab, filename: selected, content, folder });
      setWritten(content);
      refresh();
    },
    [selected, tab, folder, refresh],
  );

  const handleDelete = useCallback(async () => {
    if (!selected) return;
    try {
      await apiDel(`/api/memory/file?scope=${tab}&filename=${encodeURIComponent(selected)}${inFolder}`);
      closeFile();
      refresh();
    } catch (err) {
      addToast({ type: 'error', message: `Delete failed: ${errorText(err)}` });
    }
  }, [selected, tab, inFolder, closeFile, refresh, addToast]);

  const handlePromote = useCallback(async () => {
    if (!selected) return;
    try {
      await post('/api/memory/promote', { filename: selected, folder });
      addToast({ type: 'success', message: `${selected} promoted to global memory` });
      closeFile();
      refresh();
    } catch (err) {
      addToast({ type: 'error', message: `Promote failed: ${errorText(err)}` });
    }
  }, [selected, folder, closeFile, refresh, addToast]);

  if (!isOpen) return null;

  const projectAvailable = listing?.has_project ?? false;
  const meta = selected ? tier?.files.find((f) => f.filename === selected) : undefined;

  const question: FooterQuestion | null =
    ask?.kind === 'discard'
      ? {
          text: 'Discard your changes?',
          cancelLabel: 'Keep editing',
          confirmLabel: 'Discard',
          onCancel: () => setAsk(null),
          onConfirm: () => {
            setAsk(null);
            ask.then();
          },
        }
      : ask?.kind === 'delete'
        ? {
            text: 'Delete this memory?',
            cancelLabel: 'Cancel',
            confirmLabel: 'Delete',
            onCancel: () => setAsk(null),
            onConfirm: () => {
              setAsk(null);
              void handleDelete();
            },
          }
        : null;

  const closeButton = (
    <button className="btn-icon settings-close" aria-label="Close" onClick={requestClose} type="button">
      ×
    </button>
  );

  return (
    <div className="settings-overlay" id="memoryViewerOverlay" {...backdrop}>
      <div
        className="settings-container pm-dialog mv-dialog"
        role="dialog"
        aria-label="Memory"
        onClick={(e) => e.stopPropagation()}
      >
        {selected ? (
          <>
            <div className="pm-head">
              <button type="button" className="mv-back" aria-label="Back to list" title="Back to list" onClick={requestBack}>
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M19 12H5" /><path d="m12 19-7-7 7-7" />
                </svg>
              </button>
              <h2 className="mv-title">{meta?.name || selected}</h2>
              {closeButton}
            </div>
            {fileError ? (
              <p className="mv-note mv-error" role="alert">
                Could not load {selected}. Go back to the list and try again.
              </p>
            ) : !seed ? (
              <div className="pm-doc" aria-busy="true">
                <span className="skeleton skeleton-text" style={{ width: '90%' }} />
                <span className="skeleton skeleton-text" style={{ width: '70%' }} />
              </div>
            ) : (
              <MemoryFileEditor
                key={`${tab}/${selected}/${seed.at}`}
                content={seed.content}
                onSave={saveFile}
                onDirty={setDirty}
                requestBack={requestBack}
                question={question}
                footerStart={
                  <>
                    <button type="button" className="btn btn-sm btn-secondary" onClick={() => setAsk({ kind: 'delete' })}>
                      Delete
                    </button>
                    {tab === 'project' && (
                      <button
                        type="button"
                        className="btn btn-sm btn-secondary"
                        disabled={dirty}
                        title={dirty ? 'Save or discard your changes first' : 'Move to global memory so every session can use it'}
                        onClick={() => void handlePromote()}
                      >
                        Promote to global
                      </button>
                    )}
                  </>
                }
              />
            )}
          </>
        ) : (
          <>
            <div className="pm-head">
              <h2>Memory</h2>
              <HelpTip text={ABOUT} />
              {closeButton}
            </div>
            <div className="mv-tabs-row">
              <div className="mv-tabs" role="group" aria-label="Memory tier">
                {(['global', 'project'] as const).map((scope) => {
                  const off = scope === 'project' && !projectAvailable;
                  return (
                    <button
                      key={scope}
                      type="button"
                      className={`mv-tab${tab === scope ? ' on' : ''}`}
                      aria-pressed={tab === scope}
                      disabled={off}
                      title={off ? 'This session has no folder, so it has no project memory' : undefined}
                      onClick={() => setTab(scope)}
                    >
                      {scope === 'global' ? 'Global' : 'Project'}
                      {listing && (
                        <span className="mv-count">
                          {listing.tiers.find((t) => t.scope === scope)?.files.length ?? 0}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
              {listing && !projectAvailable && (
                <HelpTip text="This session has no folder, so it has no project memory." />
              )}
            </div>
            {isLoading ? (
              <div aria-busy="true">
                <span className="skeleton skeleton-text" style={{ width: '90%' }} />
                <span className="skeleton skeleton-text" style={{ width: '75%' }} />
              </div>
            ) : isError ? (
              <p className="mv-note" role="alert">
                Could not load memory: {toError(listingError).message}
              </p>
            ) : tier && tier.files.length > 0 ? (
              <ul className="mv-list">
                {tier.files.map((f) => (
                  <li key={f.filename}>
                    <button type="button" className="mv-row" title={f.filename} onClick={() => setSelected(f.filename)}>
                      <span className="mv-row-head">
                        <span className="mv-name">{f.name}</span>
                        {f.type && <span className="mv-type">{f.type}</span>}
                      </span>
                      {f.description && <span className="mv-desc">{f.description}</span>}
                    </button>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="mv-note">No {tab} memories yet.</p>
            )}
          </>
        )}
      </div>
    </div>
  );
};

interface MemoryFileEditorProps {
  /** The file as it is on disk: header and body. */
  content: string;
  onSave: (content: string) => Promise<void>;
  onDirty: (dirty: boolean) => void;
  requestBack: () => void;
  question: FooterQuestion | null;
  footerStart: React.ReactNode;
}

const FIELDS: (keyof MemoryHeader)[] = ['name', 'description', 'type'];

/** The header as fields over the body in the rich editor. Save writes both back as one file. */
const MemoryFileEditor: React.FC<MemoryFileEditorProps> = ({
  content, onSave, onDirty, requestBack, question, footerStart,
}) => {
  const parsed = useMemo(() => parseMemoryFile(content), [content]);
  const [fields, setFields] = useState<MemoryHeader>(parsed.header);
  // The fields as last saved, so a Save clears the change.
  const [base, setBase] = useState<MemoryHeader>(parsed.header);
  const fieldsDirty = FIELDS.some((k) => fields[k] !== base[k]);

  // A type outside the list (or none) stays selectable, so opening a file never changes it.
  const types: string[] = (MEMORY_TYPES as readonly string[]).includes(parsed.header.type)
    ? [...MEMORY_TYPES]
    : [parsed.header.type, ...MEMORY_TYPES];

  const save = useCallback(
    async (body: string) => {
      await onSave(serializeMemoryFile(parsed, fields, body));
      setBase(fields);
    },
    [onSave, parsed, fields],
  );

  const set = (key: keyof MemoryHeader) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
    setFields((f) => ({ ...f, [key]: e.target.value }));

  return (
    <>
      <div className="mv-fields">
        <label className="mv-field">
          <span className="mv-label">Name</span>
          <input className="mv-input" type="text" value={fields.name} onChange={set('name')} spellCheck={false} />
        </label>
        <label className="mv-field">
          <span className="mv-label">Type</span>
          <select className="mv-input" value={fields.type} onChange={set('type')}>
            {types.map((t) => (
              <option key={t} value={t}>{t || 'Not set'}</option>
            ))}
          </select>
        </label>
        <label className="mv-field mv-field-wide">
          <span className="mv-label">Description</span>
          <input className="mv-input" type="text" value={fields.description} onChange={set('description')} />
        </label>
      </div>
      <RichMarkdownEditor
        initial={parsed.body}
        ariaLabel="Memory body"
        onSave={save}
        onDirty={onDirty}
        extraDirty={fieldsDirty}
        requestClose={requestBack}
        cancelLabel="Cancel"
        question={question}
        footerStart={footerStart}
      />
    </>
  );
};
