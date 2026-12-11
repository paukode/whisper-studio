import React, { useCallback, useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { get, put } from '@/api/client';
import { RichMarkdownEditor } from '@/components/common/RichMarkdownEditor';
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
          <RichMarkdownEditor
            key={dataUpdatedAt}
            initial={data.content}
            ariaLabel="WHISPER.md"
            saveId="memorySaveBtn"
            onSave={(content) => put('/api/whisper-md', { folder, content })}
            onDirty={setDirty}
            requestClose={requestClose}
            question={confirming ? {
              text: 'Discard your changes?',
              cancelLabel: 'Keep editing',
              confirmLabel: 'Discard',
              onCancel: () => setConfirming(false),
              onConfirm: onClose,
            } : null}
          />
        )}
      </div>
    </div>
  );
};
