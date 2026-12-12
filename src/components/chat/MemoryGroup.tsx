import React, { useRef } from 'react';
import { useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { useDismiss } from '@/hooks/useDismiss';
import { usePanelRoom } from '@/hooks/usePanelRoom';
import { HelpTip } from '@/components/common/HelpTip';

const BrainIcon = (
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M9.5 3A2.5 2.5 0 0 0 7 5.5v.3A3 3 0 0 0 4.5 11a3 3 0 0 0 1 5.2A2.8 2.8 0 0 0 9.5 20 2.5 2.5 0 0 0 12 17.5v-12A2.5 2.5 0 0 0 9.5 3z" />
    <path d="M14.5 3A2.5 2.5 0 0 1 17 5.5v.3A3 3 0 0 1 19.5 11a3 3 0 0 1-1 5.2 2.8 2.8 0 0 1-4 3.8 2.5 2.5 0 0 1-2.5-2.5" />
  </svg>
);

interface MemoryGroupProps {
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  /** The folder of the session in view ('' for a session with no folder). */
  folder: string;
}

const folderName = (p: string): string => p.split('/').filter(Boolean).pop() || p;

/**
 * The composer's Memory capsule. It says whether memory is on and opens a
 * panel with the switch, the memory files, and the project memory
 * (WHISPER.md) of the session's folder. A session with no folder has no
 * project memory, so that row says so instead.
 */
export const MemoryGroup: React.FC<MemoryGroupProps> = ({ open, onToggle, onClose, folder }) => {
  const ref = useRef<HTMLDivElement>(null);
  useDismiss(ref, onClose, { enabled: open });
  const panelRef = useRef<HTMLDivElement>(null);
  usePanelRoom(panelRef, open);
  const memoryOn = useSettingsStore((s) => s.memoryOn);
  const setMemoryOn = useSettingsStore((s) => s.setMemoryOn);
  const openMemoryViewer = useUIStore((s) => s.openMemoryViewer);
  const openMemoryEditor = useUIStore((s) => s.openMemoryEditor);
  const state = memoryOn ? 'Memory on' : 'Memory off';

  return (
    <div className="cg-wrap" ref={ref}>
      <button
        type="button"
        className={`cg-group${open ? ' open' : ''}`}
        id="memoryGroup"
        aria-expanded={open}
        aria-label={state}
        onClick={onToggle}
      >
        <span className={`cg-seg cg-mem${memoryOn ? ' on' : ''}`} title={state}>{BrainIcon}<span className="cg-t">{state}</span></span>
      </button>
      {open && (
        <div ref={panelRef} className="cg-panel" role="group" aria-label="Memory" data-testid="memory-panel">
          <div className="cg-panel-title">Memory</div>
          <div className="cg-row cg-mem-row">
            <div className="cg-row-label">
              <b id="memoryLabel">Memory</b>
              <HelpTip text="Saves facts about you and your projects as plain files, and reads them in later sessions. Off: no facts are read or saved." />
            </div>
            <div className="cg-switch">
              <label className="toggle-switch">
                <input
                  type="checkbox"
                  role="switch"
                  aria-labelledby="memoryLabel"
                  data-testid="memory-switch"
                  checked={memoryOn}
                  onChange={(e) => setMemoryOn(e.target.checked)}
                />
                <span className="toggle-slider"></span>
              </label>
            </div>
          </div>
          <div className="cg-mem-list">
            <button type="button" className="cg-opt" data-testid="memory-files" onClick={() => { onClose(); openMemoryViewer(); }}>
              <b>Memory files</b>
            </button>
            {folder ? (
              <div className="cg-opt-row">
                <button type="button" className="cg-opt" data-testid="project-memory" title={folder} onClick={() => { onClose(); openMemoryEditor(); }}>
                  <b>Project memory</b>
                </button>
                <HelpTip text={`The WHISPER.md of ${folderName(folder)}. The assistant reads it on every turn in this folder.`} />
              </div>
            ) : (
              <div className="cg-muted cg-mem-none" data-testid="no-project-memory">
                No project memory
                <HelpTip text="This session has no folder. Start a session in a folder to give it project memory." />
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};
