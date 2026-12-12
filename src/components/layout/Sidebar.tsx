import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { openFolder, useSessionStore } from '@/stores/sessionStore';
import { useSessionActivity } from '@/stores/sessionRuntimes';
import { useCronUnreadStore, useCronUnreadFor } from '@/stores/cronUnreadStore';
import { useUIStore, dialogConfirm } from '@/stores/uiStore';
import { ContextMenu, type MenuItem } from '@/components/common/ContextMenu';
import * as sessionsApi from '@/api/sessions';
import { toError } from '@/utils/toError';
import { fetchRecentRuns } from '@/api/cron';
import { formatMessageTimestamp, formatSegmentTimestamp } from '@/utils/formatTimestamp';
import { stripMarkdownTitle } from '@/utils/stripMarkdownTitle';
import { downloadFile, downloadUrl } from '@/utils/downloadFile';
import { useLocalStorage } from '@/hooks/useLocalStorage';
import { trackSheen } from '@/utils/sheen';
import { useHiddenFoldersStore } from '@/stores/hiddenFoldersStore';
import { pickFolder } from '@/services/workspaceConnection';
import { knownFolders, type SessionGroup } from './sessionGroups';
import { arrangeSessions, folderGroupKey, folderKey, isCollapsed, sectionKey, type PaneEntry, type PaneFolder } from './sessionSort';
import { SessionSortMenu } from './SessionSortMenu';
import { useSessionPaneStore, type SessionSortKey } from '@/stores/sessionPaneStore';
import { formatSessionTime } from '@/utils/sessionDates';
import { NewSessionButton } from './NewSessionButton';
import { useRevealCurrentSession } from './useRevealCurrentSession';
import { SessionFolderHeader, folderMenuItems, moveToItems } from './SessionFolderHeader';
import { SessionIcon, VerticalDots } from './SessionIcon';
import { onAppMenuAction } from '@/services/appMenuBridge';

type ExportFormat = 'conversation-txt' | 'transcript-txt' | 'combined-md';
const EXPORT_FORMATS: readonly string[] = ['conversation-txt', 'transcript-txt', 'combined-md'];

export interface SidebarProps {
  collapsed: boolean;
}

/** The two dates of a session row: Last message (with the message count)
 *  and Created. The date the list sorts by is in the normal text color, the
 *  other one muted. A session with no user or assistant message (for example
 *  the cron inbox, which holds only run events) still shows the Last message
 *  part. */
const SessionRowDates: React.FC<{
  session: { id: string; date: string; createdAt?: string; lastMessageAt?: string; chatCount: number; pinned: boolean; archived: boolean };
  sortKey: SessionSortKey;
}> = ({ session, sortKey }) => {
  const last = session.lastMessageAt
    ? `Last message ${formatSessionTime(session.lastMessageAt)}`
    : session.chatCount === 0 ? 'No messages yet' : 'No chat messages yet';
  const lead = [session.pinned && !session.archived ? 'Pinned' : '', last].filter(Boolean);
  // The count sits on the shorter Created line, so the Last message line
  // fits a narrow sidebar on one line.
  const count = session.chatCount > 0
    ? ` · ${session.chatCount} ${session.chatCount === 1 ? 'message' : 'messages'}`
    : '';
  return (
    <>
      <div className="session-item-meta session-item-dates" style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
        {/* Pin marker so pinned rows stay recognizable when search
          * force-expands all groups and mixes them together. */}
        <span>
          {lead.map((part, i) => (
            <React.Fragment key={part}>
              {i > 0 && ' · '}
              {part === last
                ? <span className={`session-item-date${sortKey === 'lastMessage' ? ' is-key' : ''}`}>{part}</span>
                : part}
            </React.Fragment>
          ))}
        </span>
        <SessionCronBadge sessionId={session.id} />
      </div>
      <div className="session-item-meta session-item-dates">
        <span className={`session-item-date${sortKey === 'created' ? ' is-key' : ''}`}>
          Created {formatSessionTime(session.createdAt || session.date)}
        </span>
        {count && <span className="session-item-count">{count}</span>}
      </div>
    </>
  );
};

/** A collapsible group header: Pinned, a date window or Archived. */
const GroupHeader: React.FC<{ label: SessionGroup; count: number; collapsed: boolean; onToggle: () => void }> = ({
  label, count, collapsed, onToggle,
}) => (
  <button
    type="button"
    className={`session-group-header${collapsed ? ' collapsed' : ''}`}
    onClick={onToggle}
    aria-expanded={!collapsed}
  >
    <svg
      className="session-group-chevron"
      width="10" height="10" viewBox="0 0 24 24" fill="none"
      stroke="currentColor" strokeWidth="2.5" strokeLinecap="round"
      strokeLinejoin="round" aria-hidden="true"
    >
      <polyline points="6 9 12 15 18 9" />
    </svg>
    <span>{label}</span>
    <span className="session-group-count">{count}</span>
  </button>
);

/** Live-activity badge for one session row: red pulse while it owns the
 *  recording, spinner while its chat streams in the background, amber
 *  pause mark while it waits on an approval. */
const SessionActivityBadge: React.FC<{ sessionId: string }> = ({ sessionId }) => {
  const activity = useSessionActivity(sessionId);
  if (!activity) return null;
  return (
    <span className="session-activity" aria-label={`Session is ${activity}`}>
      {activity === 'recording' && <span className="pulse-dot" title="Recording" />}
      {activity === 'streaming' && <span className="session-activity-spinner" title="Responding…" />}
      {activity === 'approval' && <span className="session-activity-approval" title="Waiting for your approval">⏸</span>}
    </span>
  );
};

/** Unread-scheduled-runs badge: "⏱ N" on a session that received cron
 *  results while it wasn't focused; red when any of those runs failed.
 *  Clears when the session is opened (sessionStore.switchSession → markSeen). */
const SessionCronBadge: React.FC<{ sessionId: string }> = ({ sessionId }) => {
  const { count, hasFailure } = useCronUnreadFor(sessionId);
  if (count <= 0) return null;
  const label = `${count} new scheduled ${count === 1 ? 'result' : 'results'}${
    hasFailure ? ' — a run failed' : ''
  }`;
  return (
    <span
      className="session-cron-badge"
      title={label}
      aria-label={label}
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 3,
        fontSize: 11,
        fontFamily: 'var(--font-mono)',
        fontWeight: 700,
        padding: '1px 7px',
        borderRadius: 20,
        lineHeight: 1.7,
        color: hasFailure ? '#fff' : 'var(--on-accent)',
        background: hasFailure ? 'var(--accent-record)' : 'var(--accent)',
      }}
    >
      ⏱ {count}
    </span>
  );
};

/**
 * Sidebar.
 *
 * Structure:
 *   aside.sidebar.collapsed
 *     div.sidebar-header
 *       div.sidebar-brand (svg + h2)
 *     div.session-list#sessionList
 *       div.session-item (for each session)
 *     div.sidebar-resize-handle#sidebarResizeHandle
 */
export const Sidebar: React.FC<SidebarProps> = ({ collapsed }) => {
  const sessions = useSessionStore((s) => s.sessions);
  const currentSessionId = useSessionStore((s) => s.currentSessionId);
  const switchSession = useSessionStore((s) => s.switchSession);
  const deleteSession = useSessionStore((s) => s.deleteSession);
  const bulkDeleteSessions = useSessionStore((s) => s.bulkDeleteSessions);
  const bulkExportSessions = useSessionStore((s) => s.bulkExportSessions);
  const setSessionFlags = useSessionStore((s) => s.setSessionFlags);
  const branchSession = useSessionStore((s) => s.branchSession);
  const importSession = useSessionStore((s) => s.importSession);
  const importSessions = useSessionStore((s) => s.importSessions);
  const createSession = useSessionStore((s) => s.createSession);
  const moveSession = useSessionStore((s) => s.moveSession);
  const hiddenFolders = useHiddenFoldersStore((s) => s.hidden);
  const hideFolder = useHiddenFoldersStore((s) => s.hide);
  const addToast = useUIStore((s) => s.addToast);
  const groupsCollapsed = useUIStore((s) => s.sessionGroupsCollapsed);
  const sortKey = useSessionPaneStore((s) => s.sortKey);
  const sortDirection = useSessionPaneStore((s) => s.directions[s.sortKey]);
  const groupByDate = useSessionPaneStore((s) => s.groupByDate);
  const pinnedFolders = useSessionPaneStore((s) => s.pinnedFolders);
  const setFolderPinned = useSessionPaneStore((s) => s.setFolderPinned);
  const setSessionGroupCollapsed = useUIStore((s) => s.setSessionGroupCollapsed);
  const [resizing, setResizing] = useState(false);
  const sidebarRef = useRef<HTMLElement>(null);
  const importInputRef = useRef<HTMLInputElement>(null);
  const selectAllCheckboxRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  useRevealCurrentSession(listRef);
  // Remember the user's chosen width across collapse/expand cycles.
  // Without this, expanding after a collapse would reset to the CSS
  // default (272px) instead of returning to whatever the user dragged
  // to. ``null`` means the user hasn't resized yet — use CSS default.
  const resizedWidthRef = useRef<number | null>(null);

  // Inline rename state
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState('');

  // Session search filter. Titles always match locally; the optional
  // content scope asks the server which sessions also match by message
  // or transcript text (full content never lives client-side).
  const [query, setQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [searchContent, setSearchContent] = useLocalStorage<boolean>('whisper_search_content', false);

  // Debounce the raw input by 300ms so the content toggle doesn't turn
  // every keystroke into an HTTP request (WorkspacePanel pattern).
  useEffect(() => {
    const t = setTimeout(() => setDebouncedQuery(query.trim()), 300);
    return () => clearTimeout(t);
  }, [query]);

  // Authoritative unread-cron feed: poll recent runs and merge into the badge
  // store. Works for every session (not just the ≤3 with a live runtime); the
  // SSE live-bump makes badges appear instantly, this keeps them correct.
  const setCronRuns = useCronUnreadStore((s) => s.setRuns);
  const recentRuns = useQuery({
    queryKey: ['cron-recent-runs'],
    queryFn: () => fetchRecentRuns(200),
    refetchInterval: 30_000,
    staleTime: 15_000,
  });
  useEffect(() => {
    if (recentRuns.data?.runs) setCronRuns(recentRuns.data.runs);
  }, [recentRuns.data, setCronRuns]);

  const contentSearch = useQuery({
    queryKey: ['session-content-search', debouncedQuery],
    queryFn: () => sessionsApi.searchSessions(debouncedQuery),
    enabled: searchContent && debouncedQuery.length > 0,
    staleTime: 15_000,
    // Keep the previous query's results while the next one settles so
    // content-matched rows don't blink out on every keystroke.
    placeholderData: (prev) => prev,
  });
  // id -> snippet for the current results; empty when the toggle is off.
  const contentMatches = useMemo(
    () => new Map((searchContent ? contentSearch.data?.results ?? [] : []).map((r) => [r.id, r.snippet])),
    [searchContent, contentSearch.data],
  );

  // Multi-select delete mode. Selection is transient component state:
  // leaving select mode (or deleting) always clears it.
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());

  // Row menu: the session (id) or folder (path) whose menu is open, and
  // where to render the popup.
  const [menuFor, setMenuFor] = useState<{ id: string; x: number; y: number } | null>(null);
  const [folderMenu, setFolderMenu] = useState<{ path: string; x: number; y: number } | null>(null);

  const handleSwitchSession = useCallback(
    (id: string) => {
      void switchSession(id);
    },
    [switchSession],
  );

  const startRename = useCallback((id: string, title: string) => {
    setRenamingId(id);
    setRenameValue(title);
  }, []);

  const handleRenameCommit = useCallback(() => {
    if (renamingId && renameValue.trim()) {
      const id = renamingId;
      const newTitle = renameValue.trim();
      // Same path as /rename: the server stores the title first, so a failed
      // rename never shows a title that reverts on the next load.
      sessionsApi.renameSession(id, newTitle)
        .then(() => {
          useSessionStore.getState().updateSessionTitle(id, newTitle, true);
          addToast({ type: 'success', message: `Session renamed to "${newTitle}"`, duration: 2000, persist: false });
        })
        .catch((err: unknown) => {
          addToast({ type: 'error', message: `Could not rename the session: ${toError(err).message}` });
        });
    }
    setRenamingId(null);
  }, [renamingId, renameValue, addToast]);

  // Export this session in one of three formats. Each format mirrors an
  // existing entry point so users get identical output regardless of where
  // they trigger the export from:
  //   conversation-txt → matches the /export slash command
  //   transcript-txt   → matches TranscriptionPanel "Export" button
  //   combined-md      → matches ChatPanel header "Export" button (.md)
  const handleExport = useCallback(
    async (id: string, title: string, format: ExportFormat) => {
      try {
        const session = await sessionsApi.getSession(id);
        const messages = session.chatHistory ?? [];
        const segments = session.segments ?? [];
        const speakerNames = session.speakerNames ?? {};
        const slug =
          (title || 'session').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') ||
          'session';

        let blob: Blob;
        let filename: string;

        if (format === 'conversation-txt') {
          if (messages.length === 0) {
            addToast({ type: 'info', message: 'No chat messages to export.', duration: 2500, persist: false });
            return;
          }
          const text = messages.map((m) => `[${m.role}] ${m.content}`).join('\n\n---\n\n');
          blob = new Blob([text], { type: 'text/plain' });
          filename = `chat-export-${slug}-${Date.now()}.txt`;
        } else if (format === 'transcript-txt') {
          if (segments.length === 0) {
            addToast({ type: 'info', message: 'No transcript to export.', duration: 2500, persist: false });
            return;
          }
          const text = segments
            .map((s) => `[${speakerNames[s.speaker] ?? s.speaker}] ${s.text}`)
            .join('\n');
          blob = new Blob([text], { type: 'text/plain' });
          filename = `transcript-${slug}-${Date.now()}.txt`;
        } else {
          // combined-md — chat + transcript in one Markdown file. Bail
          // if both are empty; otherwise include whichever sections exist.
          if (messages.length === 0 && segments.length === 0) {
            addToast({ type: 'info', message: 'Nothing to export.', duration: 2500, persist: false });
            return;
          }
          let md = `# Conversation Export\n\n`;
          md += `**Session:** ${title}\n`;
          md += `**Exported:** ${new Date().toISOString()}\n\n---\n\n`;
          for (const msg of messages) {
            const time = formatMessageTimestamp(msg.timestamp);
            if (msg.role === 'user') {
              md += `## You (${time})\n\n${msg.content}\n\n`;
            } else {
              md += `## Assistant (${time})\n\n${msg.content ?? ''}\n\n`;
            }
            md += `---\n\n`;
          }
          if (segments.length > 0) {
            md += `\n# Transcription\n\n`;
            for (const seg of segments) {
              const speaker = speakerNames[seg.speaker] ?? seg.speaker;
              const time = formatSegmentTimestamp(seg.timestamp);
              md += `**[${time}] ${speaker}:** ${seg.text}\n\n`;
            }
          }
          blob = new Blob([md], { type: 'text/markdown' });
          filename = `conversation-${slug}-${Date.now()}.md`;
        }

        downloadFile(blob, filename);
        addToast({ type: 'success', message: 'Exported.', duration: 2000, persist: false });
      } catch {
        addToast({ type: 'error', message: 'Failed to export session.', duration: 3000 });
      }
    },
    [addToast],
  );

  // Portable backup: streams straight from the server (full chatHistory +
  // segments + speakerNames as JSONL) rather than reshaping client-side like
  // the three formats above — this is the one round-trippable via Import,
  // meant for bug reports/archival rather than human reading.
  const handleExportPortable = useCallback((id: string, title: string) => {
    const slug =
      (title || 'session').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') ||
      'session';
    downloadUrl(sessionsApi.exportSessionUrl(id), `session-export-${slug}.jsonl`);
  }, []);

  // File > Import Sessions, Export Session and Rename Session in the Mac
  // app's menu bar act here, on the session in view, as the pane's own
  // controls do (macapp/shell/AppMenu.swift).
  useEffect(
    () =>
      onAppMenuAction((action, arg) => {
        if (action === 'import-sessions') {
          importInputRef.current?.click();
          return;
        }
        const { sessions: all, currentSessionId } = useSessionStore.getState();
        const current = all.find((s) => s.id === currentSessionId);
        if (!current) return;
        if (action === 'export-session') {
          if (arg === 'portable') handleExportPortable(current.id, current.title);
          else if (EXPORT_FORMATS.includes(arg)) void handleExport(current.id, current.title, arg as ExportFormat);
        } else if (action === 'rename-session') {
          if (useUIStore.getState().sidebarCollapsed) useUIStore.getState().toggleSidebar();
          startRename(current.id, current.title);
        }
      }),
    [handleExport, handleExportPortable, startRename],
  );

  const handleDelete = useCallback(
    (id: string, title: string) => {
      void (async () => {
        const ok = await dialogConfirm({
          title: 'Delete session?',
          message: `Delete session "${title}"? This cannot be undone.`,
          danger: true,
          confirmText: 'Delete',
        });
        if (ok === true) void deleteSession(id);
      })();
    },
    [deleteSession],
  );

  // Open the kebab menu anchored just below the trigger button.
  const openMenu = useCallback((e: React.MouseEvent, id: string) => {
    e.stopPropagation();
    const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
    setFolderMenu(null);
    setMenuFor({ id, x: rect.right - 4, y: rect.bottom + 4 });
  }, []);

  const openFolderMenu = useCallback((e: React.MouseEvent, path: string) => {
    const rect = (e.currentTarget as HTMLElement).getBoundingClientRect();
    setMenuFor(null);
    setFolderMenu((open) => (open?.path === path ? null : { path, x: rect.right - 4, y: rect.bottom + 4 }));
  }, []);

  // Open a folder in an external app, through one of its sessions: the
  // server resolves the path from the index; failures (app not installed,
  // folder moved) come back as a message we surface verbatim.
  const handleOpenFolderIn = useCallback(
    (path: string, app: sessionsApi.WorkspaceApp) => {
      const owner = useSessionStore.getState().sessions.find((s) => s.workspacePath === path);
      if (!owner) return;
      void sessionsApi.openSessionWorkspace(owner.id, app).catch((err: unknown) => {
        const message = err instanceof Error && err.message ? err.message : 'Could not open the folder';
        addToast({ type: 'error', message, duration: 3000 });
      });
    },
    [addToast],
  );

  // Remove from list: the pane forgets the folder; its sessions stay on disk
  // and come back when a session starts in the folder again.
  const handleRemoveFolder = useCallback(
    (path: string) => {
      hideFolder(path);
      const name = path.split('/').pop() || path;
      addToast({
        type: 'info',
        message: `${name} removed from the list. Its sessions stay on disk: choose the folder again to bring them back.`,
        duration: 5000,
      });
    },
    [hideFolder, addToast],
  );

  const handleMoveToChosen = useCallback(
    async (id: string) => {
      const folder = await pickFolder();
      if (folder) await moveSession(id, folder);
    },
    [moveSession],
  );

  // ── Multi-select delete ──
  const exitSelectMode = useCallback(() => {
    setSelectMode(false);
    setSelected(new Set());
  }, []);

  const toggleSelected = useCallback((id: string) => {
    setSelected((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const handleBulkDelete = useCallback(() => {
    const ids = [...selected];
    if (ids.length === 0) return;
    void (async () => {
      const ok = await dialogConfirm({
        title: ids.length === 1 ? 'Delete session?' : `Delete ${ids.length} sessions?`,
        message:
          ids.length === 1
            ? 'Delete the selected session? This cannot be undone.'
            : `Delete ${ids.length} selected sessions? This cannot be undone.`,
        danger: true,
        confirmText: 'Delete',
      });
      if (ok !== true) return;
      await bulkDeleteSessions(ids);
      exitSelectMode();
      addToast({
        type: 'success',
        message: ids.length === 1 ? 'Session deleted' : `${ids.length} sessions deleted`,
        duration: 2500,
      });
    })();
  }, [selected, bulkDeleteSessions, exitSelectMode, addToast]);

  // Multi-select 'Export': same selection, a zip download instead of a
  // destructive confirm. No confirmation needed (nothing is changed), so
  // this is a straight call-through rather than a dialogConfirm wrapper.
  const handleBulkExport = useCallback(() => {
    const ids = [...selected];
    if (ids.length === 0) return;
    void (async () => {
      await bulkExportSessions(ids);
      exitSelectMode();
    })();
  }, [selected, bulkExportSessions, exitSelectMode]);

  // Import: file picker -> hand the picked file(s) straight to the store,
  // which posts them to /api/sessions/import-transcript (one) or
  // /api/sessions/bulk-import (many, or a bulk-export .zip) and switches to
  // the last imported session. Not tied to any particular row (unlike
  // Export/Branch), so it lives in the header rather than the per-session
  // context menu.
  const handleImportFileChosen = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      const files = Array.from(e.target.files ?? []);
      e.target.value = ''; // allow re-picking the same file(s) later
      if (files.length === 0) return;
      if (files.length === 1) void importSession(files[0]);
      else void importSessions(files);
    },
    [importSession, importSessions],
  );

  // Sidebar resize handle. Writes the chosen width as an inline style
  // for immediate effect and also stashes it in a ref so we can
  // restore it after a collapse/expand cycle.
  useEffect(() => {
    if (!resizing) return;
    const handleMouseMove = (e: MouseEvent) => {
      if (sidebarRef.current) {
        const width = Math.max(200, Math.min(500, e.clientX));
        sidebarRef.current.style.width = `${width}px`;
        resizedWidthRef.current = width;
      }
    };
    const handleMouseUp = () => setResizing(false);
    document.addEventListener('mousemove', handleMouseMove);
    document.addEventListener('mouseup', handleMouseUp);
    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [resizing]);

  // Reconcile inline width with the collapsed state. Critical because
  // an inline ``style.width`` from a previous drag beats the
  // ``.sidebar.collapsed { width: 0 }`` CSS selector — without this
  // effect the sidebar's content fades out but the container stays at
  // its dragged width. useLayoutEffect runs before the browser paints
  // so the CSS transition animates in a single step instead of two.
  useLayoutEffect(() => {
    const el = sidebarRef.current;
    if (!el) return;
    if (collapsed) {
      // Drop the inline override so ``.sidebar.collapsed`` can win.
      el.style.width = '';
    } else if (resizedWidthRef.current !== null) {
      // Restore the user's chosen width on expand.
      el.style.width = `${resizedWidthRef.current}px`;
    }
    // else: no remembered width — leave the inline style empty so the
    // CSS default (272px) applies.
  }, [collapsed]);

  // Search filter, shared by the list rendering and Select-all (which
  // operates on what the user can currently see, not the whole store).
  // Content matches are merged by id so `filtered` stays a subset of the
  // store's sessions and bucket grouping / bulk actions work unchanged.
  const q = query.trim().toLowerCase();
  const filtered = q
    ? sessions.filter((s) => s.title.toLowerCase().includes(q) || contentMatches.has(s.id))
    : sessions;
  const allSelected = filtered.length > 0 && filtered.every((s) => selected.has(s.id));
  const handleSelectAll = useCallback(() => {
    setSelected(allSelected ? new Set() : new Set(filtered.map((s) => s.id)));
  }, [allSelected, filtered]);

  // `indeterminate` (the visual dash-in-a-box for "some but not all
  // selected") has no controlled-checkbox JSX prop — it's a DOM-only
  // property, set imperatively.
  useEffect(() => {
    if (selectAllCheckboxRef.current) {
      selectAllCheckboxRef.current.indeterminate = selected.size > 0 && !allSelected;
    }
  }, [selected, allSelected]);

  const menuSession = menuFor ? sessions.find((s) => s.id === menuFor.id) : null;
  // Export always offers all three formats, with the combined file FIRST so
  // "conversation + transcript together" is the default one-click choice —
  // mirroring how the DB persists both together. The submenu shows even
  // when there's no transcript yet: combined-md falls back to just the
  // conversation, and transcript-only no-ops with a toast if empty.
  const paneFolders = useMemo(
    () => knownFolders(sessions, new Set(hiddenFolders)),
    [sessions, hiddenFolders],
  );
  const exportItem: MenuItem = menuSession
    ? {
        label: 'Export',
        icon: <SessionIcon name="download" />,
        children: [
          {
            label: 'Conversation + transcript (.md)',
            onClick: () => {
              void handleExport(menuSession.id, menuSession.title, 'combined-md');
            },
          },
          {
            label: 'Conversation (.txt)',
            onClick: () => {
              void handleExport(menuSession.id, menuSession.title, 'conversation-txt');
            },
          },
          {
            label: 'Transcript (.txt)',
            onClick: () => {
              void handleExport(menuSession.id, menuSession.title, 'transcript-txt');
            },
          },
          {
            label: 'Portable backup (.jsonl)',
            onClick: () => handleExportPortable(menuSession.id, menuSession.title),
          },
        ],
      }
    : { label: '' };

  // The menu derives each item's keycap from its label's first letter
  // (letterShortcuts): Pin -> P, Rename -> R, … On a first-letter collision
  // the earlier item wins, so keep the most-used actions first.
  const menuItems: MenuItem[] = menuSession
    ? [
        {
          label: menuSession.pinned ? 'Unpin' : 'Pin',
          icon: <SessionIcon name="pin" />,
          onClick: () => setSessionFlags(menuSession.id, { pinned: !menuSession.pinned }),
        },
        {
          label: 'Rename',
          icon: <SessionIcon name="pencil" />,
          onClick: () => startRename(menuSession.id, menuSession.title),
        },
        {
          label: 'Branch',
          icon: <SessionIcon name="branch" />,
          onClick: () => void branchSession(menuSession.id),
        },
        {
          label: 'Move to',
          icon: <SessionIcon name="move" />,
          children: moveToItems(
            menuSession.workspacePath,
            paneFolders,
            (folder) => void moveSession(menuSession.id, folder),
            () => void handleMoveToChosen(menuSession.id),
          ),
        },
        exportItem,
        { separator: true, label: '' },
        {
          label: menuSession.archived ? 'Unarchive' : 'Archive',
          icon: <SessionIcon name="archive" />,
          onClick: () => setSessionFlags(menuSession.id, { archived: !menuSession.archived }),
        },
        {
          label: 'Delete',
          icon: <SessionIcon name="trash" />,
          danger: true,
          onClick: () => handleDelete(menuSession.id, menuSession.title),
        },
      ]
    : [];

  return (
    <aside
      ref={sidebarRef}
      className={`sidebar${collapsed ? ' collapsed' : ''}${resizing ? ' dragging' : ''}`}
      id="sidebar"
    >
      <div className="sidebar-header">
        <div className="sidebar-brand">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="var(--accent)" strokeWidth="2" strokeLinecap="round">
            <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"/>
            <path d="M19 10v2a7 7 0 0 1-14 0v-2"/>
            <line x1="12" y1="19" x2="12" y2="23"/>
          </svg>
          <h2>Conversations</h2>
        </div>
        {sessions.length > 0 && <SessionSortMenu />}
      </div>
      <NewSessionButton />

      {/* Hidden regardless of mode — Import lives in the toolbar below so
          it's grouped with Export/Delete instead of stranded up here. */}
      <input
        ref={importInputRef}
        type="file"
        multiple
        accept=".jsonl,.zip,application/x-ndjson,application/zip,text/plain"
        style={{ display: 'none' }}
        aria-label="Import session file(s)"
        onChange={handleImportFileChosen}
      />

      {sessions.length > 0 && (
        <div className="session-toolbar">
          {selectMode ? (
            // One row, right above the list: a real tri-state checkbox for
            // select-all/none (not a text button), plus every action that
            // needs a selection — Import stays here too since Export lives
            // here, rather than splitting the two across the header and a
            // separate bar further down.
            <div className="session-select-bar">
              <input
                ref={selectAllCheckboxRef}
                type="checkbox"
                className="session-select-all-checkbox"
                checked={allSelected}
                onChange={handleSelectAll}
                aria-label={allSelected ? 'Deselect all sessions' : 'Select all sessions'}
              />
              <span className="session-select-count">{selected.size} selected</span>
              <div className="session-select-actions">
                <button
                  type="button"
                  className="btn btn-sm"
                  title="Import sessions from portable backups or Claude Code transcripts (.jsonl or .zip)"
                  onClick={() => importInputRef.current?.click()}
                >
                  Import
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={selected.size === 0}
                  onClick={handleBulkExport}
                >
                  Export
                </button>
                <button
                  type="button"
                  className="btn btn-sm session-select-delete"
                  disabled={selected.size === 0}
                  onClick={handleBulkDelete}
                >
                  Delete
                </button>
                <button type="button" className="session-select-toggle active" onClick={exitSelectMode}>
                  Done
                </button>
              </div>
            </div>
          ) : (
            <>
              <label className={`session-search${query ? ' has-query' : ''}`}>
                <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
                  <circle cx="11" cy="11" r="7" /><line x1="21" y1="21" x2="16.5" y2="16.5" />
                </svg>
                <input
                  type="text"
                  className="session-search-input"
                  placeholder="Search conversations…"
                  aria-label="Search conversations"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
                {query && (
                  <button type="button" className="session-search-clear" onClick={() => setQuery('')} aria-label="Clear search">×</button>
                )}
              </label>
              <button
                type="button"
                className="session-select-toggle"
                title="Import sessions from portable backups or Claude Code transcripts (.jsonl or .zip), one or several"
                onClick={() => importInputRef.current?.click()}
              >
                Import
              </button>
              <button
                type="button"
                className="session-select-toggle"
                title="Select multiple sessions"
                aria-pressed={selectMode}
                onClick={() => setSelectMode(true)}
              >
                Select
              </button>
            </>
          )}
        </div>
      )}
      {sessions.length > 0 && !selectMode && query.trim() !== '' && (
        <label className="session-search-scope" title="Also match message and transcript text, not just titles">
          <input
            type="checkbox"
            checked={searchContent}
            onChange={(e) => setSearchContent(e.target.checked)}
          />
          <span>Search message content</span>
          {searchContent && contentSearch.isFetching && <span className="session-activity-spinner" />}
          {searchContent && !contentSearch.isFetching && contentSearch.isError && (
            <span className="session-search-scope-note error">search failed</span>
          )}
          {searchContent && !contentSearch.isError && contentSearch.data?.truncated && (
            <span className="session-search-scope-note">not all matches shown</span>
          )}
        </label>
      )}

      <div
        ref={listRef}
        className="session-list"
        id="sessionList"
        onMouseMove={(e) => trackSheen(e, '.session-item')}
      >
        {sessions.length === 0 && (
          <div className="session-list-empty">
            <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round">
              <path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z" />
              <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
              <line x1="12" y1="19" x2="12" y2="23" />
            </svg>
            <p>No conversations yet</p>
            <span>Hit Record or just start typing below</span>
          </div>
        )}
        {(() => {
          if (sessions.length > 0 && filtered.length === 0) {
            // With the content scope on: don't declare "no match" while the
            // debounce or the request is still settling, and never claim it
            // when the search itself failed (a silent false negative).
            const contentPending =
              searchContent && q !== '' &&
              (contentSearch.isFetching || debouncedQuery !== query.trim());
            const contentFailed = searchContent && q !== '' && contentSearch.isError;
            return (
              <div className="session-list-empty">
                <span>
                  {contentPending
                    ? 'Searching message content…'
                    : contentFailed
                      ? 'Content search failed. Only titles were searched.'
                      : `No conversations match “${query}”.`}
                </span>
              </div>
            );
          }

          const renderRow = (session: typeof sessions[number], inFolder = false) => (
            <div
              key={session.id}
              className={`session-item${inFolder ? ' in-folder' : ''}${session.archived ? ' archived' : ''}${
                session.id === currentSessionId ? ' active' : ''
              }${selectMode && selected.has(session.id) ? ' selected' : ''}`}
              onClick={() =>
                selectMode ? toggleSelected(session.id) : handleSwitchSession(session.id)
              }
            >
              {selectMode && (
                <input
                  type="checkbox"
                  className="session-select-checkbox"
                  checked={selected.has(session.id)}
                  onChange={() => toggleSelected(session.id)}
                  onClick={(e) => e.stopPropagation()}
                  aria-label={`Select session ${session.title}`}
                />
              )}
              {renamingId === session.id ? (
                <input
                  className="session-rename-input"
                  value={renameValue}
                  onChange={(e) => setRenameValue(e.target.value)}
                  onBlur={handleRenameCommit}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') handleRenameCommit();
                    if (e.key === 'Escape') { e.preventDefault(); setRenamingId(null); }
                  }}
                  autoFocus
                  onClick={(e) => e.stopPropagation()}
                />
              ) : (
                <div
                  className="session-item-title"
                  onDoubleClick={() => startRename(session.id, session.title)}
                >
                  {/* Display-only markdown strip: auto-derived titles are the
                    * first message text, so leaked "#" / "**" tokens show up
                    * literally. Rename still edits the raw stored title. */}
                  {stripMarkdownTitle(session.title)}
                </div>
              )}
              <SessionRowDates session={session} sortKey={sortKey} />
              {q !== '' && contentMatches.has(session.id) && (
                <div className="session-item-snippet">{contentMatches.get(session.id)}</div>
              )}
              <SessionActivityBadge sessionId={session.id} />
              {!selectMode && (
                <button
                  className={`session-menu-btn${menuFor?.id === session.id ? ' active' : ''}`}
                  onClick={(e) => openMenu(e, session.id)}
                  title="Session options"
                  type="button"
                  aria-label="Session options"
                  aria-haspopup="menu"
                  aria-expanded={menuFor?.id === session.id}
                >
                  <VerticalDots />
                </button>
              )}
            </div>
          );

          // One list: sessions with no folder and folders, sorted by the
          // sort menu's choice, pinned first (sessionSort.ts). Group by date
          // adds the date headers. A search query force-expands every group
          // so matches can never hide behind a collapsed header. Archived
          // defaults collapsed (out of the way until asked for); an explicit
          // toggle persists.
          const sections = arrangeSessions(filtered, {
            hidden: new Set(hiddenFolders),
            pinnedFolders: new Set(pinnedFolders),
            prefs: { key: sortKey, direction: sortDirection, groupByDate },
          });
          const current = sessions.find((s) => s.id === currentSessionId);
          const renderFolder = (folder: PaneFolder<typeof sessions[number]>) => {
            const key = folderKey(folder.path);
            const folderCollapsed = !q && (groupsCollapsed[key] ?? false);
            return (
              <div key={key} className="session-folder-group">
                <SessionFolderHeader
                  name={folder.name}
                  path={folder.path}
                  count={folder.count}
                  missing={folder.missing}
                  pinned={folder.pinned}
                  collapsed={folderCollapsed}
                  active={current?.workspacePath === folder.path}
                  menuOpen={folderMenu?.path === folder.path}
                  onToggle={() => setSessionGroupCollapsed(key, !folderCollapsed)}
                  onNewSession={() => createSession(folder.path)}
                  onMenu={(e) => openFolderMenu(e, folder.path)}
                />
                {!folderCollapsed && folder.groups.map(({ label, rows }) => {
                  if (!label) return rows.map((s) => renderRow(s, true));
                  const groupKey = folderGroupKey(folder.path, label);
                  const groupCollapsed = !q && isCollapsed(groupsCollapsed, groupKey, label);
                  return (
                    <div key={label} className="session-group in-folder">
                      <GroupHeader
                        label={label}
                        count={rows.length}
                        collapsed={groupCollapsed}
                        onToggle={() => setSessionGroupCollapsed(groupKey, !groupCollapsed)}
                      />
                      {!groupCollapsed && rows.map((s) => renderRow(s, true))}
                    </div>
                  );
                })}
              </div>
            );
          };
          const renderEntry = (entry: PaneEntry<typeof sessions[number]>) =>
            entry.kind === 'session' ? renderRow(entry.session) : renderFolder(entry.folder);
          return sections.map((section, i) => {
            if (!section.label) {
              return (
                <React.Fragment key={`part-${i}`}>
                  {i > 0 && <div className="session-folders-divider" />}
                  {section.entries.map(renderEntry)}
                </React.Fragment>
              );
            }
            const key = sectionKey(section.label);
            const sectionCollapsed = !q && isCollapsed(groupsCollapsed, key, section.label);
            return (
              <div key={key} className="session-group">
                <GroupHeader
                  label={section.label}
                  count={section.entries.length}
                  collapsed={sectionCollapsed}
                  onToggle={() => setSessionGroupCollapsed(key, !sectionCollapsed)}
                />
                {!sectionCollapsed && section.entries.map(renderEntry)}
              </div>
            );
          });
        })()}
      </div>


      {menuFor && menuSession && (
        <ContextMenu
          items={menuItems}
          position={{ x: menuFor.x, y: menuFor.y }}
          onClose={() => setMenuFor(null)}
          className="ws-context-menu--compact ws-context-menu--icons"
          letterShortcuts
        />
      )}

      {folderMenu && (
        <ContextMenu
          items={folderMenuItems(
            {
              missing: sessions.some((s) => s.workspacePath === folderMenu.path && s.folderMissing),
              pinned: pinnedFolders.includes(folderMenu.path),
            },
            {
              togglePin: () => setFolderPinned(folderMenu.path, !pinnedFolders.includes(folderMenu.path)),
              newSession: () => createSession(folderMenu.path),
              openWorkspace: () => openFolder(folderMenu.path),
              openIn: (app) => handleOpenFolderIn(folderMenu.path, app),
              remove: () => handleRemoveFolder(folderMenu.path),
            },
          )}
          position={{ x: folderMenu.x, y: folderMenu.y }}
          onClose={() => setFolderMenu(null)}
          className="ws-context-menu--compact ws-context-menu--icons"
        />
      )}

      <div
        className="sidebar-resize-handle"
        id="sidebarResizeHandle"
        onMouseDown={() => setResizing(true)}
      ></div>
    </aside>
  );
};
