import React from 'react';
import { activeEffortLevel, activeUltracode, useSettingsStore } from '@/stores/settingsStore';
import { useSessionStore } from '@/stores/sessionStore';
import { useSessionModelSettings } from '@/stores/sessionModelSettings';
import { useUIStore } from '@/stores/uiStore';
import { useBackgroundTaskStore } from '@/stores/backgroundTaskStore';
import { useGitStatusBar } from '@/hooks/useGitStatusBar';
import { permissionModeLabel } from '@/utils/permissionModes';

/**
 * Persistent bottom status strip for the workspace column — the glanceable
 * state a CLI status line shows: model, effort/mode, Ultracode when it is
 * on, git branch + dirty + sync, and a running background-task count that
 * opens the tasks panel.
 *
 * Tokens, cost and the context meter deliberately live in ONE place, the
 * composer's TokenCounter, which is where the eye already is while typing.
 *
 * Every datum is read from an existing store (no new plumbing): the model
 * settings of the session in view (the latest pick on the welcome screen),
 * git from the shared /api/git status + events, tasks
 * from the background-task store. Primitive selects only (zustand v5 safe).
 */
export const AppStatusBar: React.FC = () => {
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const view = useSessionModelSettings(sessionId);
  const { selectedModel, models } = view;
  // The level the session's model runs at: Thinking on an on-device model.
  const effortLevel = activeEffortLevel(view);
  const isLocal = !!models.find((m) => m.key === selectedModel)?.is_local;
  // The switch as a turn in this session would send it.
  const ultracodeOn = activeUltracode(view);
  const permissionMode = useSettingsStore((s) => s.config.permissionMode);
  const wsConnected = useUIStore((s) => s.wsConnected);

  const runningTaskCount = useBackgroundTaskStore((s) => s.runningCount);
  const setTaskPanelOpen = useBackgroundTaskStore((s) => s.setPanelOpen);
  const taskPanelOpen = useBackgroundTaskStore((s) => s.panelOpen);

  const { status: git, error: gitError } = useGitStatusBar(wsConnected);

  const modelLabel = models.find((m) => m.key === selectedModel)?.name ?? selectedModel;

  return (
    <div className="app-status-bar" id="appStatusBar" role="status">
      <span className="asb-seg asb-model" title="Active model">
        {modelLabel}
      </span>

      {effortLevel && effortLevel !== 'none' && (
        <span className="asb-seg asb-effort" title={isLocal ? 'Thinking level' : 'Reasoning effort'}>
          {effortLevel}
        </span>
      )}

      {ultracodeOn && (
        <span className="asb-seg asb-ultracode" title="Ultracode is on: the work is split across parallel agents">
          Ultracode
        </span>
      )}

      {permissionMode && permissionMode !== 'default' && (
        <span className="asb-seg asb-mode" title="Permission mode">
          {permissionModeLabel(permissionMode)}
        </span>
      )}

      {gitError && (
        <span className="asb-seg asb-git asb-git-error" title={gitError}>
          <span className="asb-git-icon">⎇</span>
          git status failed
        </span>
      )}

      {!gitError && git?.branch && (
        <span
          className={`asb-seg asb-git${git.clean ? '' : ' dirty'}`}
          title={
            git.clean
              ? 'Working tree clean'
              : `${git.changed} changed, ${git.untracked} untracked`
          }
        >
          <span className="asb-git-icon">⎇</span>
          {git.branch}
          {!git.clean && <span className="asb-git-count">±{git.changed + git.untracked}</span>}
          {git.ahead > 0 && <span className="asb-ahead">↑{git.ahead}</span>}
          {git.behind > 0 && <span className="asb-behind">↓{git.behind}</span>}
        </span>
      )}

      <span className="asb-spacer" />

      {runningTaskCount > 0 && (
        <button
          className="asb-seg asb-tasks"
          type="button"
          title="Background tasks running — click to view"
          onClick={() => setTaskPanelOpen(!taskPanelOpen)}
          aria-expanded={taskPanelOpen}
        >
          <span className="asb-pulse" />
          {runningTaskCount} task{runningTaskCount === 1 ? '' : 's'}
        </button>
      )}
    </div>
  );
};
