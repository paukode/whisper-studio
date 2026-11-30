import React, { useCallback, useEffect, useRef } from 'react';
import { useWorkspaceStore } from '@/stores/workspaceStore';
import { getFileIcon } from '@/utils/fileIcons';
import { useSlidingIndicator } from '@/hooks/useSlidingIndicator';
import { trackSheen } from '@/utils/sheen';

/** Room kept beside the open tab when the strip scrolls to it, so the curved
 *  join at its foot stays in view. */
const TAB_SCROLL_MARGIN = 14;

/**
 * Tab bar:
 *   icon | name | dirty dot | diff/src toggle (if dirty) | close button
 * Plus Ctrl+Tab cycling.
 */
export const EditorTabs: React.FC = () => {
  const editorTabs = useWorkspaceStore((s) => s.editorTabs);
  const activeTabPath = useWorkspaceStore((s) => s.activeTabPath);
  const setActiveTab = useWorkspaceStore((s) => s.setActiveTab);
  const confirmCloseTab = useWorkspaceStore((s) => s.confirmCloseTab);
  const toggleDiffMode = useWorkspaceStore((s) => s.toggleDiffMode);

  const handleTabClick = useCallback(
    (path: string) => {
      setActiveTab(path);
    },
    [setActiveTab],
  );

  const handleTabClose = useCallback(
    (e: React.MouseEvent, path: string) => {
      e.stopPropagation();
      // Prompts to discard first when the tab has unsaved edits.
      void confirmCloseTab(path);
    },
    [confirmCloseTab],
  );

  const handleDiffToggle = useCallback(
    (e: React.MouseEvent, path: string) => {
      e.stopPropagation();
      toggleDiffMode(path);
    },
    [toggleDiffMode],
  );

  // Ctrl+Tab cycling through open tabs
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.ctrlKey && e.key === 'Tab') {
        e.preventDefault();
        if (editorTabs.length <= 1) return;

        const currentIndex = editorTabs.findIndex((t) => t.path === activeTabPath);
        const nextIndex = e.shiftKey
          ? (currentIndex - 1 + editorTabs.length) % editorTabs.length
          : (currentIndex + 1) % editorTabs.length;
        setActiveTab(editorTabs[nextIndex].path);
      }
    };

    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [editorTabs, activeTabPath, setActiveTab]);

  // One pill under the open tab; it slides when another tab opens.
  const barRef = useRef<HTMLDivElement>(null);
  useSlidingIndicator(barRef, '.ws-tab.active', [activeTabPath, editorTabs.length]);

  // Keep the open tab in view: a tab opened from the file tree or reached with
  // Ctrl+Tab can sit past either end of a crowded strip. The strip scrolls
  // itself (never scrollIntoView, which may also move an ancestor).
  useEffect(() => {
    const bar = barRef.current;
    const tab = bar?.querySelector<HTMLElement>('.ws-tab.active');
    if (!bar || !tab) return;
    const start = tab.offsetLeft - TAB_SCROLL_MARGIN;
    const end = tab.offsetLeft + tab.offsetWidth + TAB_SCROLL_MARGIN;
    if (start < bar.scrollLeft) bar.scrollLeft = Math.max(0, start);
    else if (end > bar.scrollLeft + bar.clientWidth) bar.scrollLeft = end - bar.clientWidth;
  }, [activeTabPath, editorTabs.length]);

  if (editorTabs.length === 0) return null;

  return (
    <div
      className="ws-tab-bar"
      id="wsTabBar"
      role="tablist"
      aria-label="Open files"
      ref={barRef}
      onMouseMove={(e) => trackSheen(e, '.ws-tab')}
    >
      <div className="ws-tab-pill" aria-hidden="true" />
      {editorTabs.map((tab) => {
        // Diff tabs use a synthetic "<left> ↔ <right>" path key — label them
        // with both basenames; everything else is a real file path.
        const baseName = (p: string) => p.split('/').pop() || p;
        const fileName = tab.viewerType === 'diff' && tab.comparePath
          ? `${baseName(tab.path.split(' ↔ ')[0])} ↔ ${baseName(tab.comparePath)}`
          : tab.path.split('/').pop() ?? tab.path;
        const isActive = tab.path === activeTabPath;
        const icon = tab.viewerType === 'diff' ? '↔' : getFileIcon(tab.path);

        return (
          <div
            key={tab.path}
            className={`ws-tab${isActive ? ' active' : ''}`}
            role="tab"
            aria-selected={isActive}
            tabIndex={isActive ? 0 : -1}
            data-path={tab.path}
            onClick={() => handleTabClick(tab.path)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                handleTabClick(tab.path);
              }
            }}
            title={tab.path}
          >
            <span className="ws-tab-icon">{icon}</span>
            <span className="ws-tab-name">{fileName}</span>
            {tab.isDirty && (
              <>
                <span className="ws-tab-dirty" title="Modified" />
                <button
                  className="ws-tab-diff-btn"
                  onClick={(e) => handleDiffToggle(e, tab.path)}
                  title={tab.diffMode ? 'Show source' : 'Show diff'}
                  type="button"
                >
                  {tab.diffMode ? 'src' : 'diff'}
                </button>
              </>
            )}
            <button
              className="ws-tab-close"
              onClick={(e) => handleTabClose(e, tab.path)}
              aria-label={`Close ${fileName}`}
              type="button"
            >
              ×
            </button>
          </div>
        );
      })}
    </div>
  );
};
