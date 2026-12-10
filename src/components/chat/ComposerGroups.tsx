import React, { useMemo, useRef } from 'react';
import { activeUltracode, modelCanOrchestrate, useSettingsStore } from '@/stores/settingsStore';
import { useDismiss } from '@/hooks/useDismiss';
import { usePanelRoom } from '@/hooks/usePanelRoom';
import { effortLabel, thinkingLabel } from '@/utils/effort';
import { EFFORT_NOTES, THINKING_NOTES, ULTRACODE_NOTE, ULTRACODE_UNAVAILABLE_NOTE } from '@/utils/effortNotes';
import { PERMISSION_MODES } from '@/utils/permissionModes';
import { ModelDropdown } from './ModelDropdown';
import { LocalContextWindowSlider } from './LocalContextWindowSlider';
import { TokenCounter } from './TokenCounter';

/**
 * The composer's controls. Collapsed, each is a capsule: "How it thinks"
 * (model and thinking in short segments, and Ultracode when it is on), then
 * permissions, then the workspace. A click opens the capsule's labeled panel above the composer,
 * where every setting is named and explained. The parent owns which panel is
 * open, so opening one closes the others and the More menu.
 */

const Icon = {
  model: (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 2l2.4 5.3L20 8.5l-4 4.1.9 5.9L12 15.8l-4.9 2.7.9-5.9-4-4.1 5.6-1.2z" />
    </svg>
  ),
  think: (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M9 3a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 1V5a2 2 0 0 0-3-2z" />
      <path d="M15 3a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-6 1" />
    </svg>
  ),
  folder: (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z" />
    </svg>
  ),
  shield: (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
    </svg>
  ),
};

/** The tint of a permission mode: risky modes read amber or red at a glance. */
const modeTone = (mode: string): string => {
  const risk = PERMISSION_MODES.find((m) => m.value === mode)?.risk;
  return risk ?? (mode === 'plan' || mode === 'dontAsk' ? 'calm' : 'safe');
};

interface ThinkGroupProps {
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  modelOpen: boolean;
  onToggleModel: () => void;
  onSelectModel: (key: string) => void;
}

export const ThinkGroup: React.FC<ThinkGroupProps> = ({
  open, onToggle, onClose, modelOpen, onToggleModel, onSelectModel,
}) => {
  const models = useSettingsStore((s) => s.models);
  const selectedModel = useSettingsStore((s) => s.selectedModel);
  const loadedLocalModel = useSettingsStore((s) => s.loadedLocalModel);
  const cloudLevel = useSettingsStore((s) => s.effortLevel);
  const setCloudLevel = useSettingsStore((s) => s.setEffortLevel);
  const localLevel = useSettingsStore((s) => s.localThinkingLevel);
  const setLocalLevel = useSettingsStore((s) => s.setLocalThinkingLevel);
  // What a turn on the selected model sends: the stored switch, gated on the
  // model. The same selector feeds turnModelSettings and the status strip.
  const ultracodeOn = useSettingsStore(activeUltracode);
  const setUltracode = useSettingsStore((s) => s.setUltracode);
  const ref = useRef<HTMLDivElement>(null);
  useDismiss(ref, onClose, { enabled: open });

  const model = useMemo(() => models.find((m) => m.key === selectedModel), [models, selectedModel]);
  const local = !!model?.is_local;
  const levels = model?.effort_levels ?? [];
  const level = local ? localLevel : cloudLevel;
  const setLevel = local ? setLocalLevel : setCloudLevel;
  const labelOf = local ? thinkingLabel : effortLabel;
  const note = (local ? THINKING_NOTES : EFFORT_NOTES)[level] ?? 'Adaptive reasoning depth.';
  const modelName = model?.name ?? (selectedModel || 'No model');
  const canOrchestrate = modelCanOrchestrate(model);

  return (
    <div className="cg-wrap" ref={ref}>
      <button
        type="button"
        className={`cg-group${open ? ' open' : ''}`}
        id="thinkGroup"
        aria-expanded={open}
        aria-label={`How it thinks: ${modelName}${levels.length ? `, thinking ${labelOf(level)}` : ''}${ultracodeOn ? ', Ultracode on' : ''}`}
        onClick={onToggle}
      >
        <span className="cg-seg cg-model" title={`Model: ${modelName}`}>{Icon.model}<span className="cg-t">{modelName}</span></span>
        {levels.length > 0 && (
          <>
            <span className="cg-dv" aria-hidden="true" />
            <span className={`cg-seg cg-think effort-${level}`} title={`Thinking: ${labelOf(level)}`}>{Icon.think}<span className="cg-t">{labelOf(level)}</span></span>
          </>
        )}
        {/* Ultracode starts costly runs, so the collapsed composer says when
         *  it is on. Its text stays at every composer width (the level text
         *  hides in a narrow one). */}
        {ultracodeOn && (
          <span className="cg-seg cg-ultra" title="Ultracode is on: the work is split across parallel agents" data-testid="ultracode-chip"><span className="cg-t">Ultracode</span></span>
        )}
      </button>
      {open && (
        <div className="cg-panel cg-panel-think" role="group" aria-label="How it thinks" data-testid="think-panel">
          <div className="cg-panel-title">How it thinks</div>
          <div className="cg-row">
            <div className="cg-row-label"><b>Model</b><small>who answers</small></div>
            <ModelDropdown
              models={models}
              selectedModel={selectedModel}
              loadedLocalModel={loadedLocalModel}
              open={modelOpen}
              onToggle={onToggleModel}
              onSelect={onSelectModel}
            />
          </div>
          {levels.length > 0 ? (
            <div className="cg-row cg-row-stack">
              <div className="cg-row-label"><b>Thinking</b><small>how hard it works</small></div>
              <div className="cg-segctl" role="radiogroup" aria-label="Thinking level">
                {levels.map((lv) => (
                  <button
                    type="button"
                    key={lv}
                    role="radio"
                    aria-checked={lv === level}
                    className={lv === level ? 'on' : ''}
                    data-testid={`effort-option-${lv}`}
                    onClick={() => setLevel(lv)}
                  >
                    {labelOf(lv)}
                  </button>
                ))}
              </div>
              <div className="cg-note" data-testid="effort-note">{note}</div>
            </div>
          ) : (
            <div className="cg-row">
              <div className="cg-row-label"><b>Thinking</b><small>how hard it works</small></div>
              <span className="cg-muted">This model has no thinking levels</span>
            </div>
          )}
          {/* The one control for workflow orchestration. It stays in the
           *  panel on a model that cannot orchestrate, disabled and with the
           *  reason, so the switch never seems to be lost. The stored choice
           *  is kept and applies again on a model that can. */}
          <div className="cg-row" data-testid="ultracode-row">
            <div className="cg-row-label"><b id="ultracodeLabel">Ultracode</b><small>how it splits work</small></div>
            <div className={`cg-switch${canOrchestrate ? '' : ' off'}`}>
              <span className="cg-note" id="ultracodeNote" data-testid="ultracode-note">
                {canOrchestrate ? ULTRACODE_NOTE : ULTRACODE_UNAVAILABLE_NOTE}
              </span>
              <label className="toggle-switch">
                <input
                  type="checkbox"
                  role="switch"
                  aria-labelledby="ultracodeLabel"
                  aria-describedby="ultracodeNote"
                  data-testid="ultracode-switch"
                  checked={ultracodeOn}
                  disabled={!canOrchestrate}
                  onChange={(e) => setUltracode(e.target.checked)}
                />
                <span className="toggle-slider"></span>
              </label>
            </div>
          </div>
          {local && (
            <div className="cg-row">
              <div className="cg-row-label"><b>Context</b><small>memory it reads</small></div>
              <LocalContextWindowSlider />
            </div>
          )}
          {/* This chat's tokens, context and cost (renders nothing before the
           *  first turn, and the section hides with it). */}
          <div className="cg-usage">
            <div className="cg-row-label"><b>This chat</b><small>tokens and cost so far</small></div>
            <TokenCounter />
          </div>
        </div>
      )}
    </div>
  );
};

const baseName = (p: string): string => p.split('/').filter(Boolean).pop() || p;

interface PermissionGroupProps {
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  permissionMode: string;
  onSelectMode: (mode: string) => void;
}

export const PermissionGroup: React.FC<PermissionGroupProps> = ({
  open, onToggle, onClose, permissionMode, onSelectMode,
}) => {
  const ref = useRef<HTMLDivElement>(null);
  useDismiss(ref, onClose, { enabled: open });
  const panelRef = useRef<HTMLDivElement>(null);
  usePanelRoom(panelRef, open);
  const current = PERMISSION_MODES.find((m) => m.value === permissionMode);
  const modeLabel = current?.label ?? permissionMode;

  return (
    <div className="cg-wrap" ref={ref}>
      <button
        type="button"
        className={`cg-group${open ? ' open' : ''}`}
        id="permGroup"
        aria-expanded={open}
        aria-label={`Permissions: ${modeLabel}`}
        onClick={onToggle}
      >
        <span className={`cg-seg cg-perm tone-${modeTone(permissionMode)}`} title={`Permission mode: ${modeLabel}`}>{Icon.shield}<span className="cg-t">{modeLabel}</span></span>
      </button>
      {open && (
        <div ref={panelRef} className="cg-panel" role="group" aria-label="Permissions" data-testid="perm-panel">
          <div className="cg-panel-title">Permissions</div>
          <div className="cg-row cg-row-stack">
            <div className="cg-row-label"><b>What runs without asking</b><small>applies to every chat</small></div>
            <div className="cg-modes">
              {PERMISSION_MODES.map((m) => (
                <button
                  type="button"
                  key={m.value}
                  className={`cg-opt cg-mode tone-${modeTone(m.value)}${permissionMode === m.value ? ' on' : ''}`}
                  data-testid={`mode-option-${m.value}`}
                  aria-pressed={permissionMode === m.value}
                  onClick={() => void onSelectMode(m.value)}
                >
                  <span className="cg-mode-icon">{Icon.shield}</span>
                  <span><b>{m.label}</b><small>{m.help}</small></span>
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};

interface WorkspaceGroupProps {
  open: boolean;
  onToggle: () => void;
  onClose: () => void;
  connected: boolean;
  wsPath: string;
  recentPaths: string[];
  onBrowse: () => void;
  onConnect: (path: string) => void;
}

export const WorkspaceGroup: React.FC<WorkspaceGroupProps> = ({
  open, onToggle, onClose, connected, wsPath, recentPaths, onBrowse, onConnect,
}) => {
  const ref = useRef<HTMLDivElement>(null);
  useDismiss(ref, onClose, { enabled: open });
  const panelRef = useRef<HTMLDivElement>(null);
  usePanelRoom(panelRef, open);
  const wsName = connected && wsPath ? baseName(wsPath) : 'No workspace';

  return (
    <div className="cg-wrap" ref={ref}>
      <button
        type="button"
        className={`cg-group${open ? ' open' : ''}`}
        id="workspaceGroup"
        aria-expanded={open}
        aria-label={`Workspace: ${wsName}`}
        onClick={onToggle}
      >
        <span className={`cg-seg cg-ws${connected ? ' on' : ''}`} title={connected ? wsPath : 'No workspace connected'}>{Icon.folder}<span className="cg-t">{wsName}</span></span>
      </button>
      {open && (
        <div ref={panelRef} className="cg-panel" role="group" aria-label="Workspace" data-testid="workspace-panel">
          <div className="cg-panel-title">Workspace</div>
          <div className="cg-row cg-row-stack">
            <div className="cg-row-label"><b>Files it can see</b><small>{connected ? 'connected folder' : 'no folder connected'}</small></div>
            {connected && <div className="cg-ws-current" title={wsPath}>{wsPath}</div>}
            <div className="cg-ws-list">
              <button type="button" className="cg-opt" data-testid="workspace-option-browse" onClick={onBrowse}>
                <b>Browse…</b><small>Folder browser with recents and sorting</small>
              </button>
              {recentPaths.filter((p) => p !== wsPath).map((p) => (
                <button type="button" key={p} className="cg-opt" title={p} data-testid={`workspace-option-${p}`} onClick={() => onConnect(p)}>
                  <b>{baseName(p)}</b><small>{p}</small>
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
