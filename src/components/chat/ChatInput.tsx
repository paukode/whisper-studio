import React, { useState, useRef, useCallback, useEffect, useMemo } from 'react';
import { useActiveChatStore, getActiveChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { connectedPrompts, connectedResources, useMcpStore } from '@/stores/mcpStore';
import { chatModelBlockReason, useSettingsStore } from '@/stores/settingsStore';
import { useUIStore } from '@/stores/uiStore';
import { ICON } from '@/components/chat/activityIcons';
import { useChatStream } from '@/hooks/useChatStream';
import { useChatAutocomplete } from '@/hooks/useChatAutocomplete';
import { useSlashCommands } from '@/hooks/useSlashCommands';
import { useComposerDragDrop } from '@/hooks/useComposerDragDrop';
import { useDictationInput } from '@/hooks/useDictationInput';
import { useComposerAttachments } from '@/hooks/useComposerAttachments';
import { useComposerDraft } from '@/hooks/useComposerDraft';
import { requestModelChange } from './dataRetentionConsent';
import { post } from '@/api/client';
import { useRecentWorkspaces } from '@/hooks/useRecentWorkspaces';
import { useQuery } from '@tanstack/react-query';
import { listIndexes, type IndexInfo } from '@/api/workspace';
import { useIndexSearchStore } from '@/stores/indexSearchStore';
import { toError } from '@/utils/toError';
import { CHAT_INSERT_EVENT } from '@/utils/uiEvents';
import { PermissionGroup, ThinkGroup, WorkspaceGroup } from './ComposerGroups';
import {
  BASE_SLASH_COMMANDS,
  SUPPORTED_ATTACHMENT_SUMMARY,
  VOICE_SUBMIT_TRIGGERS,
  type SlashCommand,
} from './chatInputConstants';
import { parseSlashSend, SKILL_COMMAND_PLACEHOLDER } from './composerMenus';
import { fetchAgentTypes, type AgentTypeInfo } from '@/api/agents';
import { runMcpPrompt } from '@/api/mcp';
import { sendWithWorkspaceRefs } from '@/hooks/chatStream/workspaceFileTurn';
import { MoreMenu, type MoreSection } from './MoreMenu';
import { reportConnectWarnings, settleWorkspaceOps } from '@/services/workspaceConnection';

export interface ChatInputProps {
  sessionId: string | null;
}

/**
 * Chat input form with slash-command and @-mention autocomplete
 * (skill-autocomplete CSS classes).
 */
export const ChatInput: React.FC<ChatInputProps> = ({ sessionId }) => {
  // Per-session draft: the composer is never remounted on a session switch.
  const [text, setText] = useComposerDraft(sessionId);
  const {
    attachments,
    setAttachments,
    attachmentsRef,
    uploadFilesAsChips,
    attachWorkspacePath,
    removeAttachment,
    waitForUploads,
  } = useComposerAttachments(sessionId);
  // The composer's panels ("How it thinks", permissions, workspace), the
  // model list inside the first, and the More popover: one open at a time.
  const [thinkOpen, setThinkOpen] = useState(false);
  const [permOpen, setPermOpen] = useState(false);
  const [workOpen, setWorkOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  // More popover and which section inside it is expanded.
  const [moreOpen, setMoreOpen] = useState(false);
  const [moreSection, setMoreSection] = useState<MoreSection>(null);

  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const acRef = useRef<HTMLDivElement>(null);

  const chatStream = useChatStream();
  const { mic, handleMicClick, inputTextRef, submitRef, stopMic } = useDictationInput({
    text,
    setText,
    textareaRef,
    sessionId,
  });
  const {
    fileInputRef,
    isDragOver,
    handleFileSelect,
    handleDragOver,
    handleDragLeave,
    handleDrop,
    handlePaste,
  } = useComposerDragDrop(uploadFilesAsChips);

  /* ── Workspace dropdown helpers ── */
  // Every saved recent (the backend keeps ten); the panel scrolls within the window.
  const recentPaths = useRecentWorkspaces(workOpen);

  const connectToWorkspace = useCallback(async (wsPath: string) => {
    try {
      // Backend returns {path, entries, writable}. `writable` is a soft
      // hint from os.access — when it's false we surface an info toast
      // so the user gets early warning that writes may fail, without
      // blocking the connection (os.access lies on network mounts /
      // root / macOS extended ACLs, so we never refuse based on it).
      // A disconnect clicked just before must reach the server first.
      await settleWorkspaceOps();
      const data = await post<{ path: string; writable?: boolean; warnings?: string[] }>(
        '/api/workspace/connect',
        { path: wsPath },
      );
      // Store the CANONICAL path the server resolved (~ expanded, symlinks
      // and relative segments collapsed), not the raw input — everything
      // downstream compares against the server's own notion of the
      // workspace root, and an unexpanded "~/..." never matches it.
      const connectedPath = data.path;
      useUIStore.getState().setWsConnected(true, connectedPath);
      reportConnectWarnings(data.warnings);
      setWorkOpen(false);
      const name = connectedPath.split('/').pop();
      if (data.writable === false) {
        useUIStore.getState().addToast({
          type: 'info',
          message: `Connected to ${name}. Folder may be read-only. Writes will be confirmed on first attempt.`,
          duration: 5000,
        });
      } else {
        useUIStore.getState().addToast({
          type: 'success',
          message: `Connected to ${name}`,
          duration: 2000,
        });
      }
    } catch (err) {
      useUIStore.getState().addToast({ type: 'error', message: toError(err).message || 'Connection failed' });
    }
  }, []);

  // Close the composer's panels and popovers on a click outside all of them.
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      const target = e.target as HTMLElement;
      if (!target.closest('.toolbar-dropdown-wrap, .cg-wrap')) {
        setThinkOpen(false);
        setPermOpen(false);
        setWorkOpen(false);
        setModelOpen(false);
        setMoreOpen(false);
      }
    };
    document.addEventListener('mousedown', handler);
    return () => document.removeEventListener('mousedown', handler);
  }, []);

  // Close the composer's panels and popovers on Escape.
  // Acts — and consumes the key via preventDefault — only when a dropdown is
  // actually open, so an idle ESC still reaches global shortcuts (the stream
  // kill switch). Open flags are deps so the handler sees current state.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (!(thinkOpen || permOpen || workOpen || modelOpen || moreOpen)) return;
      e.preventDefault();
      setThinkOpen(false);
      setPermOpen(false);
      setWorkOpen(false);
      setModelOpen(false);
      setMoreOpen(false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [thinkOpen, permOpen, workOpen, modelOpen, moreOpen]);

  // Approve a saved plan: read its markdown, leave plan mode so writes are
  // allowed, and send an implementation turn. The full plan goes to the model;
  // the chat bubble stays short via displayText. Shared by the PlanCard button
  // and the "plan approved" phrase. planId omitted → the session's latest plan.
  const approvePlan = useCallback(async (planId?: string) => {
    try {
      let id = planId;
      if (!id) {
        const resp = await fetch(`/api/plans?session=${encodeURIComponent(sessionId ?? '')}`);
        if (!resp.ok) throw new Error(`Could not list the plans (HTTP ${resp.status})`);
        const list = await resp.json();
        id = list.plans?.[0]?.id as string | undefined;
      }
      if (!id) {
        useUIStore.getState().addToast({ type: 'info', message: 'No plan to approve yet.', persist: false });
        return;
      }
      const md = await fetch(`/api/plans/${encodeURIComponent(id)}`).then((r) => (r.ok ? r.text() : null));
      if (md == null) {
        useUIStore.getState().addToast({ type: 'error', message: 'Could not load the plan to implement.' });
        return;
      }
      const s = useSettingsStore.getState();
      if (s.config.permissionMode === 'plan') await s.setPermissionMode('auto');
      await chatStream.send(
        `The plan below is approved. Implement it now, step by step, and verify each step as you go.\n\n---\n\n${md}`,
        { displayText: 'Approved — implement the plan.' },
      );
    } catch (err) {
      useUIStore.getState().addToast({
        type: 'error',
        message: `Could not start the plan implementation: ${toError(err).message}`,
      });
    }
  }, [chatStream, sessionId]);

  // Approve button on a PlanCard dispatches this.
  useEffect(() => {
    const handler = (e: Event) => {
      const detail = (e as CustomEvent).detail as { planId?: string } | undefined;
      void approvePlan(detail?.planId);
    };
    window.addEventListener('whisper-approve-plan', handler);
    return () => window.removeEventListener('whisper-approve-plan', handler);
  }, [approvePlan]);

  // Listen for transcript right-click → "Quote in chat input" so a transcript
  // selection can be dropped into the composer without auto-sending.
  useEffect(() => {
    const handler = (e: Event) => {
      const detail = (e as CustomEvent<{ text?: string }>).detail;
      const insert = detail?.text;
      if (!insert) return;
      setText((prev) => (prev ? prev + (prev.endsWith('\n') ? '' : '\n') + insert : insert));
      // Bring focus to the composer so the user can immediately keep typing.
      requestAnimationFrame(() => {
        textareaRef.current?.focus();
        const el = textareaRef.current;
        if (el) {
          const len = el.value.length;
          el.setSelectionRange(len, len);
        }
      });
    };
    window.addEventListener(CHAT_INSERT_EVENT, handler);
    return () => window.removeEventListener(CHAT_INSERT_EVENT, handler);
  }, [setText]);

  // "Add to Chat" from the workspace tree: the same path chip as a file or
  // folder picked from the @ menu.
  useEffect(() => {
    const handler = (e: Event) => {
      const detail = (e as CustomEvent).detail as { path?: string; folder?: boolean } | undefined;
      if (!detail?.path) return;
      attachWorkspacePath(detail.path, !!detail.folder);
    };
    window.addEventListener('whisper-add-to-chat', handler);
    return () => window.removeEventListener('whisper-add-to-chat', handler);
  }, [attachWorkspacePath]);

  const isStreaming = useActiveChatStore((s) => s.isStreaming);

  const wsConnected = useUIStore((s) => s.wsConnected);
  const wsPath = useUIStore((s) => s.wsPath);

  // Other sessions mentionable via @<slug> for the autocomplete popup. The
  // actual context injection is resolved server-side (cross_session.py);
  // this is purely the typeahead list, so a light client-side filter is fine.
  const allSessions = useSessionStore((s) => s.sessions);
  const mentionableSessions = useMemo(
    () => allSessions.filter((s) => s.id !== sessionId && !s.archived),
    [allSessions, sessionId],
  );

  // Index search picker: which indexed workspaces this session
  // searches. Default = all indexed when no workspace is connected; empty (off)
  // when one is. Sent as selected_search_indexes per turn.
  const { data: indexListData } = useQuery({
    queryKey: ['indexed-workspaces'],
    queryFn: async () => (await listIndexes()).indexes,
    staleTime: 30_000,
  });
  const indexes: IndexInfo[] = useMemo(() => indexListData ?? [], [indexListData]);
  const indexSelection = useIndexSearchStore((s) => s.selectionBySession);
  const setIndexSelection = useIndexSearchStore((s) => s.setSelection);
  const allIndexPaths = useMemo(() => indexes.map((i) => i.path), [indexes]);
  // When a workspace is connected, deprioritize the index: default to an empty
  // selection so the model answers from the workspace and only searches the
  // index on demand (SemanticSearch stays available). With no
  // workspace, keep the RAG default of searching every index. `?? default` so
  // an explicit deselect-all is still honored.
  const defaultIndexSel = useMemo(() => (wsConnected ? [] : allIndexPaths), [wsConnected, allIndexPaths]);
  const selectedIndexes = sessionId ? (indexSelection[sessionId] ?? defaultIndexSel) : defaultIndexSel;
  useEffect(() => {
    // Seed the picker to "all" only when NOT connected to a workspace; connected
    // sessions stay empty (index off) until the user opts in.
    if (!wsConnected && sessionId && indexes.length && indexSelection[sessionId] === undefined) {
      setIndexSelection(sessionId, indexes.map((i) => i.path));
    }
  }, [wsConnected, sessionId, indexes, indexSelection, setIndexSelection]);
  const toggleIndex = useCallback((path: string) => {
    if (!sessionId) return;
    const cur = indexSelection[sessionId] ?? indexes.map((i) => i.path);
    setIndexSelection(sessionId, cur.includes(path) ? cur.filter((p) => p !== path) : [...cur, path]);
  }, [sessionId, indexSelection, indexes, setIndexSelection]);

  const models = useSettingsStore((s) => s.models);
  const selectedModel = useSettingsStore((s) => s.selectedModel);

  // Hydrate the slash-command list with the live model keys so /model
  // autocompletes against whatever's defined in the config.
  const SLASH_COMMANDS: SlashCommand[] = useMemo(
    () =>
      BASE_SLASH_COMMANDS.map((c) =>
        c.cmd === 'model '
          // Show the version label ("Sonnet 5.5") in the picker but insert the
          // model key ("sonnet5.5") the /model handler validates against, so the
          // autocomplete matches the model box under the composer.
          ? { ...c, options: models.map((m) => ({ label: m.name, value: m.key })) }
          : c,
      ),
    [models],
  );
  const setEffortLevel = useSettingsStore((s) => s.setEffortLevel);
  const setPermissionMode = useSettingsStore((s) => s.setPermissionMode);
  // Live permission mode for the Mode dropdown's current-state badge.
  // Falls back to 'default' to match the backend's initial value.
  const permissionMode = useSettingsStore((s) => s.config.permissionMode ?? 'default');
  const memoryOn = useSettingsStore((s) => s.memoryOn);
  const setMemoryOn = useSettingsStore((s) => s.setMemoryOn);
  const skills = useSettingsStore((s) => s.skills);
  const mcpServers = useMcpStore((s) => s.servers);
  // What the connected MCP servers offer the menus: prompts for `/`,
  // resources for `@`.
  const mcpPrompts = useMemo(() => connectedPrompts(mcpServers), [mcpServers]);
  const mcpResources = useMemo(() => connectedResources(mcpServers), [mcpServers]);
  // The agent types `@agent-<type>` can name: the built-in presets and the
  // workspace's own (.whisper/agents/), so they follow the connected folder.
  const [agentTypes, setAgentTypes] = useState<AgentTypeInfo[]>([]);
  useEffect(() => {
    let current = true;
    fetchAgentTypes()
      .then((types) => { if (current) setAgentTypes(types); })
      .catch((err: unknown) => console.warn('Failed to load agent types:', err));
    return () => { current = false; };
  }, [wsPath]);

  const openWorkspaceConnect = useUIStore((s) => s.openWorkspaceConnect);
  const openSettings = useUIStore((s) => s.openSettings);
  const addToast = useUIStore((s) => s.addToast);
  // wsConnected is declared earlier (used by the index-search default).

  // One canonical connect flow: the in-page browser dialog (it has recents,
  // sorting, and a native-picker fallback inside it). The `handleNativeBrowse`
  // name is what the /browse slash-command wiring binds to.
  const handleNativeBrowse = useCallback(() => {
    setWorkOpen(false);
    openWorkspaceConnect();
  }, [openWorkspaceConnect]);

  /** Switch the permission mode. The server write goes first; a refused or
   *  failed write keeps the old mode on screen and says why. */
  const switchMode = useCallback(async (target: string) => {
    try {
      await setPermissionMode(target);
    } catch (err) {
      addToast({ type: 'error', message: `Could not switch the permission mode: ${toError(err).message}` });
    }
  }, [setPermissionMode, addToast]);

  const handlePlanToggle = useCallback(async () => {
    await switchMode(permissionMode === 'plan' ? 'auto' : 'plan');
  }, [permissionMode, switchMode]);

  /** Switch the permission mode from the permissions panel. */
  const handleSelectMode = useCallback(async (target: string) => {
    setPermOpen(false);
    if (target === permissionMode) return;
    await switchMode(target);
  }, [permissionMode, switchMode]);

  // Autocomplete state machine (slash + @ mention). Destructured into the
  // same local names the component used before the extraction so the
  // submit/keydown/render code below stays unchanged.
  const {
    acItems,
    acVisible,
    acIndex,
    acHeading,
    acRect,
    setAcIndex,
    closeAc,
    selectAcItem,
    computeAutocomplete,
  } = useChatAutocomplete({
    text,
    setText,
    textareaRef,
    slashCommands: SLASH_COMMANDS,
    skills,
    mcpPrompts,
    mcpResources,
    sessions: mentionableSessions,
    agents: agentTypes,
    workspace: wsConnected,
    onAttachWorkspacePath: attachWorkspacePath,
  });

  // Slash-command dispatcher (/effort, /model, /doctor, /help, …).
  const { handleSlashCommand } = useSlashCommands({
    models,
    setEffortLevel,
    selectedModel,
    memoryOn,
    setMemoryOn,
    openSettings,
    addToast,
    sessionId,
    handleNativeBrowse,
    handlePlanToggle,
    chatStream,
    slashCommands: SLASH_COMMANDS,
  });

  // Core send logic, parameterized by the raw message text. Both the form
  // (Enter / Send button, which pass the current input) and the dictation path
  // (which passes the accumulated dictation directly) funnel through here, so
  // every submit path shares the same guards and skill-prefix handling.
  const submitMessage = useCallback(
    async (raw: string) => {
      const trimmed = raw.trim();
      // Attached files send with no text: the files are the message.
      if (!trimmed && attachmentsRef.current.length === 0) return;

      // Close autocomplete on submit
      closeAc();

      // Check for slash commands first — these work even during streaming
      if (trimmed.startsWith('/')) {
        const handled = handleSlashCommand(trimmed);
        if (handled) {
          inputTextRef.current = '';
          setText('');
          return;
        }
      }

      // "plan approved" (and close variants) → implement the session's latest
      // plan instead of sending the literal text to the model.
      if (/^(plan approved|approve (the )?plan)\.?$/i.test(trimmed)) {
        inputTextRef.current = '';
        setText('');
        void approvePlan();
        return;
      }

      // A message sent while the model is already working gets folded into
      // the SAME running turn instead of being blocked — mirrors how a
      // message sent mid-turn gets taken into account rather than refused
      // or starting a second, separate turn. Attachments and the on-device
      // load / upload waits below are for STARTING a fresh turn and don't
      // apply to steering one already in flight. Strictly binary: only
      // clear the composer once delivery is CONFIRMED — on failure the
      // text stays put (nothing was sent) so it's obvious and easy to retry.
      if (getActiveChatStore().getState().isStreaming) {
        // Files alone cannot join a running turn: they stay in the composer.
        if (!trimmed) return;
        const delivered = await chatStream.sendMidTurn(trimmed);
        if (delivered) {
          inputTextRef.current = '';
          setText('');
          setAttachments([]);
        }
        return;
      }

      // No usable chat model (Local mode before an on-device model is installed):
      // refuse with the reason, keeping the typed text, instead of sending.
      {
        const blocked = chatModelBlockReason(useSettingsStore.getState());
        if (blocked) {
          useUIStore.getState().addToast({ type: 'error', message: blocked, duration: 6000 });
          return;
        }
      }

      // Lazy on-device load: in local/hybrid mode a selected model isn't loaded
      // until the session starts. If the chosen model is on-device and not yet
      // resident, load it (behind the banner) before sending so the first turn
      // shows progress instead of a silent multi-second freeze. Abort the send
      // (keeping the typed text) if the load fails. Cloud models skip this.
      {
        const s = useSettingsStore.getState();
        const sel = s.models.find((m) => m.key === s.selectedModel);
        if (sel?.is_local && s.loadedLocalModel !== sel.key) {
          const { loadLocalModel } = await import('@/api/localModel');
          const ready = await loadLocalModel(sel.key, sel.name, s.localContextWindow);
          if (!ready) {
            useUIStore.getState().addToast({
              type: 'error',
              message: `Couldn't load ${sel.name}. Pick a model to start a session.`,
              duration: 5000,
            });
            return;
          }
        }
      }

      // Placeholder chips (id prefixed `_uploading_`) are still mid-upload
      // and have no real backend record. Sending them anyway makes the
      // backend's attachments.get() miss every one, the model receives the
      // bare question with no file context, and replies "I don't see a
      // file". Since uploads now start at attach time (paperclip, drag-drop),
      // wait for them to settle instead of dropping the send — the
      // conversation starts the moment the upload finishes.
      if (attachments.some(a => a.id.startsWith('_uploading_'))) {
        const cleared = await waitForUploads();
        if (!cleared) {
          useUIStore.getState().addToast({
            type: 'info',
            message: 'Still uploading your file. Try again in a moment.',
            duration: 3000,
          });
          return;
        }
      }

      // `/skill-name`, at the start or inside the sentence, and a leading
      // `/server:prompt` (composerMenus.parseSlashSend). An
      // MCP prompt runs first: its text becomes an attachment of the message,
      // and a prompt that cannot run keeps the text in the composer.
      const slashSend = parseSlashSend(trimmed, { skills, prompts: mcpPrompts });
      let promptAttachment: { id: string; filename: string } | null = null;
      if (slashSend?.kind === 'prompt') {
        try {
          promptAttachment = await runMcpPrompt(slashSend.command, slashSend.args);
        } catch (err) {
          useUIStore.getState().addToast({ type: 'error', message: toError(err).message, duration: 6000 });
          return;
        }
      }

      // Read the freshest attachments (uploads may have resolved during the
      // wait above) and drop any that still failed to settle. A workspace
      // file or folder chip holds only its path: it uploads with the message.
      const settled = attachmentsRef.current.filter(a => !a.id.startsWith('_uploading_'));
      const uploaded = [...settled.filter(a => !a.workspacePath), ...(promptAttachment ? [promptAttachment] : [])];
      const refs = settled.flatMap(a => (a.workspacePath ? [{ path: a.workspacePath, folder: a.folder }] : []));
      const currentAttachmentIds = uploaded.map(a => a.id);
      const currentAttachmentNames = uploaded.map(a => a.filename);
      // No text and every upload failed to settle: there is nothing to send.
      if (!trimmed && uploaded.length === 0 && refs.length === 0) return;
      inputTextRef.current = '';
      setText('');
      setAttachments([]);

      stopMic();
      // Stop the dictation mic if it's running — covers every submit
      // path uniformly: voice command, Enter key, click on the Send button.
      // Slash commands and the early-return guards (empty/streaming/uploading)
      // skip this on purpose so the mic stays on through ephemeral states.

      // A `/skill-name` message goes as force_skill: the server activates
      // that skill's tool and asks the model plainly to call it (no provider
      // is sent a forced tool_choice; several models reject one). The bubble
      // shows the command and the user's own text.
      const skill = slashSend?.kind === 'skill' ? slashSend : null;
      const messageToSend = skill ? skill.text || SKILL_COMMAND_PLACEHOLDER : trimmed;
      const send = {
        attachmentIds: currentAttachmentIds,
        attachmentNames: currentAttachmentNames,
        forceSkill: skill?.name,
        displayText: skill ? trimmed : undefined,
      };
      if (refs.length > 0) {
        sendWithWorkspaceRefs(sessionId, messageToSend, { refs, ...send });
      } else {
        await chatStream.send(messageToSend, send);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps -- inputTextRef/stopMic are stable (refs/callback from useDictationInput)
    [handleSlashCommand, closeAc, attachments, chatStream, waitForUploads, attachmentsRef, setAttachments, approvePlan, skills, mcpPrompts, sessionId, setText],
  );

  const handleSubmit = useCallback(
    async (e: React.FormEvent) => {
      e.preventDefault();
      await submitMessage(text);
    },
    [submitMessage, text],
  );

  // Point submitRef at the live submitMessage so the dictation handler (deps [])
  // can submit without depending on it directly.
  useEffect(() => {
    submitRef.current = submitMessage;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- submitRef is a stable ref from useDictationInput
  }, [submitMessage]);

  const handleTextChange = useCallback((e: React.ChangeEvent<HTMLTextAreaElement>) => {
    const val = e.target.value;
    setText(val);
    const cursorPos = e.target.selectionStart;
    computeAutocomplete(val, cursorPos);
  }, [computeAutocomplete, setText]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
      // Cmd+Enter always sends, even while the autocomplete popup is up: an
      // explicit "send now" that never gets captured as an item selection.
      if (e.key === 'Enter' && e.metaKey) {
        e.preventDefault();
        void handleSubmit(e as unknown as React.FormEvent);
        return;
      }

      if (acVisible && acItems.length > 0) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          setAcIndex((prev) => (prev + 1) % acItems.length);
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          setAcIndex((prev) => (prev - 1 + acItems.length) % acItems.length);
          return;
        }
        // Enter runs an item that needs no more text; Tab only completes it.
        if (e.key === 'Enter') {
          e.preventDefault();
          const send = selectAcItem(acItems[acIndex], 'run');
          if (send) void submitMessage(send);
          return;
        }
        if (e.key === 'Tab') {
          e.preventDefault();
          selectAcItem(acItems[acIndex]);
          return;
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          closeAc();
          return;
        }
      }

      // Plain Enter sends; Shift+Enter inserts a newline. Enter that confirms
      // an IME composition (CJK input) must not submit.
      if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
        e.preventDefault();
        void handleSubmit(e as unknown as React.FormEvent);
      }
    },
    [acVisible, acItems, acIndex, setAcIndex, selectAcItem, closeAc, handleSubmit, submitMessage],
  );

  /* ── Scroll selected item into view ── */
  useEffect(() => {
    if (!acVisible || !acRef.current) return;
    const selected = acRef.current.children[acIndex] as HTMLElement | undefined;
    selected?.scrollIntoView({ block: 'nearest' });
  }, [acIndex, acVisible]);

  /* ── Auto-grow the composer with its content: expand up to ~2.5x the
        resting two-row height (the CSS max-height clamps the growth), after
        which the textarea scrolls as before. Keyed on `text` so programmatic
        inserts (quote-to-chat, skill mentions) resize too. Looked up by id
        rather than through textareaRef: that ref is owned by
        useChatAutocomplete, and hook arguments must stay unmutated.

        Deferred one frame via requestAnimationFrame: index.html loads
        static/style.css as a render-blocking <link>, but that's a real
        network fetch (proxied through Vite in dev) that can still be
        in flight when this effect's mount run fires. Measuring synchronously
        then can read the textarea before min-height/max-height/padding are
        applied, computing a wrong (often huge) scrollHeight that gets baked
        into the inline height — and since this effect only re-runs on `text`
        changes, that bad value never self-corrects until the user types.
        rAF runs just before the next paint, by which point a render-blocking
        stylesheet is guaranteed to have resolved. ── */
  useEffect(() => {
    const raf = requestAnimationFrame(() => {
      const ta = document.getElementById('chatInput');
      if (!(ta instanceof HTMLTextAreaElement)) return;
      ta.style.height = 'auto'; // reset so deletions shrink it back
      // +2 for the top/bottom borders: scrollHeight excludes them but the
      // element is border-box, so without it the content gets a scrollbar one
      // line early. Clamp to the CSS resting floor (min-height) so an empty
      // composer never collapses below two rows — otherwise scrollHeight of
      // the empty textarea sets a one-line height on first mount and clips
      // the placeholder until the user focuses or types.
      const resting = parseFloat(getComputedStyle(ta).minHeight) || 0;
      ta.style.height = `${Math.max(ta.scrollHeight + 2, resting)}px`;
    });
    return () => cancelAnimationFrame(raf);
  }, [text]);

  // Abort handler for stop button
  const handleAbort = useCallback(() => {
    chatStream.abort();
  }, [chatStream]);

  return (
    <form className={`chat-input-area${isDragOver ? ' drag-over' : ''}`} id="chatForm" onSubmit={handleSubmit} onDragOver={handleDragOver} onDragLeave={handleDragLeave} onDrop={(e) => void handleDrop(e)}>
      <input
        ref={fileInputRef}
        type="file"
        id="fileInput"
        multiple
        hidden
        accept="image/png,image/jpeg,image/gif,image/webp,audio/*,video/*,.pdf,.docx,.doc,.pptx,.ppt,.xlsx,.xls,.csv,.txt,.md,.json,.xml,.html,.epub,.zip,.py,.js,.ts,.css,.yaml,.yml,.mp3,.wav,.m4a,.flac,.ogg,.aac,.aiff,.mp4,.mov,.webm,.mkv,.avi,.m4v"
        onChange={(e) => void handleFileSelect(e)}
      />

      {/* The composer box: attachments, the message, and one row of every
       *  control (attach, chips, dictation, send) inside one card. */}
      <div className="composer-box">
        {/* Attachment preview. Chips grow with the filename but cap their
         * inner label at a sane width — beyond that the name is ellipsized
         * and the full text is revealed on hover via `title`, so the ×
         * button stays inside the chip on long names. */}
        <div className="attachment-preview" id="attachmentPreview" style={attachments.length > 0 ? { display: 'flex' } : undefined}>
          {attachments.map((att, idx) => {
            const uploading = att.id.startsWith('_uploading_');
            return (
              <div key={`${att.id}-${idx}`} className="attachment-chip" title={att.filename}>
                <span className="attachment-name">{att.filename}</span>
                {uploading && <span className="attachment-uploading">uploading…</span>}
                <button
                  type="button"
                  className="attachment-remove"
                  aria-label={uploading ? `Cancel upload of ${att.filename}` : `Remove ${att.filename}`}
                  onClick={() => removeAttachment(idx)}
                >
                  &#xD7;
                </button>
              </div>
            );
          })}
        </div>

        <div className="chat-input-row" style={{ position: 'relative' }}>
          <textarea
            ref={textareaRef}
            className="chat-input"
            id="chatInput"
            aria-label="Chat message input"
            aria-haspopup="listbox"
            aria-expanded={acVisible && acItems.length > 0}
            aria-activedescendant={acVisible && acItems.length > 0 ? `ac-item-${acIndex}` : undefined}
            placeholder={isStreaming ? 'Add to the running turn...' : 'Fix a bug, build a feature, ask anything...'}
            rows={2}
            value={text}
            onChange={handleTextChange}
            onKeyDown={handleKeyDown}
            onPaste={handlePaste}
          />

          {/* Autocomplete popup (skill-autocomplete CSS classes) */}
          {acVisible && acItems.length > 0 && acRect && (
            <div
              ref={acRef}
              className="skill-autocomplete"
              role="listbox"
              aria-label="Autocomplete suggestions"
              data-heading={acHeading}
              style={{
                position: 'fixed',
                left: acRect.left,
                bottom: acRect.bottom,
                width: acRect.width,
              }}
            >
              {acItems.map((item, i) => (
                <div
                  key={`${item.name}-${i}`}
                  id={`ac-item-${i}`}
                  role="option"
                  aria-selected={i === acIndex}
                  className={`skill-ac-item${i === acIndex ? ' ac-active' : ''}`}
                  onMouseDown={(e) => {
                    e.preventDefault();
                    const send = selectAcItem(item, 'run');
                    if (send) void submitMessage(send);
                  }}
                  onMouseEnter={() => setAcIndex(i)}
                >
                  <div className="skill-ac-icon">{ICON[item.icon]}</div>
                  <div className="skill-ac-text">
                    <span className="skill-ac-name">{item.name}</span>
                    <span className="skill-ac-desc">{item.desc}</span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Dictation hint — only while recording. Surfaces the hands-free submit
         *  phrases so users discover them in context, exactly when relevant. */}
        {mic.isRecording && (
          <div className="dictation-hint" role="status" aria-live="polite">
            <span className="dictation-hint-dot" aria-hidden="true" />
            <span className="dictation-hint-label">Listening. Finish your message with one of these to send:</span>
            <span className="dictation-hint-chips">
              {VOICE_SUBMIT_TRIGGERS.map((phrase) => (
                <span className="dictation-hint-chip" key={phrase}>{phrase}</span>
              ))}
            </span>
          </div>
        )}

        <div className="composer-bar">
          <button
            type="button"
            className="attach-btn"
            id="attachBtn"
            title={`Attach files. Supported: ${SUPPORTED_ATTACHMENT_SUMMARY}`}
            onClick={() => fileInputRef.current?.click()}
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M21.44 11.05l-9.19 9.19a6 6 0 01-8.49-8.49l9.19-9.19a4 4 0 015.66 5.66l-9.2 9.19a2 2 0 01-2.83-2.83l8.49-8.48"/>
            </svg>
          </button>
          {/* Composer controls: How it thinks, permissions, workspace (each
           *  opens its labeled panel) and the round More button, left-aligned
           *  on one row. */}
          <div className="chat-toolbar" id="chatToolbar">
            <ThinkGroup
              open={thinkOpen}
              onToggle={() => {
                setThinkOpen((p) => !p);
                setPermOpen(false); setWorkOpen(false); setMoreOpen(false); setModelOpen(false);
              }}
              onClose={() => { setThinkOpen(false); setModelOpen(false); }}
              modelOpen={modelOpen}
              onToggleModel={() => setModelOpen((p) => !p)}
              onSelectModel={(key) => { setModelOpen(false); void requestModelChange(key); }}
            />

            <PermissionGroup
              open={permOpen}
              onToggle={() => {
                setPermOpen((p) => !p);
                setThinkOpen(false); setWorkOpen(false); setMoreOpen(false); setModelOpen(false);
              }}
              onClose={() => setPermOpen(false)}
              permissionMode={permissionMode}
              onSelectMode={handleSelectMode}
            />

            <WorkspaceGroup
              open={workOpen}
              onToggle={() => {
                setWorkOpen((p) => !p);
                setThinkOpen(false); setPermOpen(false); setMoreOpen(false); setModelOpen(false);
              }}
              onClose={() => setWorkOpen(false)}
              connected={wsConnected}
              wsPath={wsPath}
              recentPaths={recentPaths}
              onBrowse={() => handleNativeBrowse()}
              onConnect={(p) => void connectToWorkspace(p)}
            />

            <MoreMenu
              open={moreOpen}
              section={moreSection}
              setSection={setMoreSection}
              onToggle={() => {
                setMoreOpen((p) => {
                  const next = !p;
                  if (next) { setThinkOpen(false); setPermOpen(false); setWorkOpen(false); setModelOpen(false); }
                  return next;
                });
              }}
              onClose={() => setMoreOpen(false)}
              indexes={indexes}
              selectedIndexes={selectedIndexes}
              toggleIndex={toggleIndex}
              wsConnected={wsConnected}
              onInsertSkill={(name) => {
                setText((prev) => `/${name} ${prev}`);
                setMoreOpen(false);
                textareaRef.current?.focus();
              }}
            />
          </div>
          <div className="composer-actions">
            {/* Mic dictation — speak instead of type, transcribed into the input */}
            <button
              type="button"
              className={`mic-btn${mic.isRecording ? ' recording' : ''}${mic.isConnecting ? ' connecting' : ''}`}
              id="chatMicBtn"
              title={
                mic.error
                  ? `Mic error: ${mic.error}`
                  : mic.isRecording
                    ? 'Stop recording'
                    : mic.isConnecting
                      ? 'Connecting…'
                      : "Dictate by voice. To send hands-free, finish by saying a phrase like 'okay send' or 'send now'."
              }
              aria-pressed={mic.isRecording}
              aria-label={mic.isRecording ? 'Stop dictation' : 'Start dictation'}
              onClick={handleMicClick}
            >
              {mic.isRecording ? (
                // Stop square — solid fill, rounded, matches the streaming
                // .btn-chat-stop indicator so "stop" reads consistently across
                // the input bar.
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                  <rect x="3" y="3" width="10" height="10" rx="2" fill="currentColor"/>
                </svg>
              ) : (
                // Modern microphone — matches the stroke weight and round-cap
                // style of the attach (paperclip) and send (paper-plane) icons
                // beside it. Capsule + stand bracket + base line.
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                  <rect x="9" y="3" width="6" height="11" rx="3"/>
                  <path d="M19 11a7 7 0 0 1-14 0"/>
                  <line x1="12" y1="18" x2="12" y2="22"/>
                </svg>
              )}
            </button>
            {/* Stop button during streaming, send button otherwise. One button,
             *  one meaning. A message still goes into the running turn, by Enter;
             *  the placeholder above says so. */}
            {isStreaming ? (
              <button
                className="btn btn-chat-stop"
                type="button"
                title="Stop"
                onClick={handleAbort}
              >
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                  <rect x="3" y="3" width="10" height="10" rx="2" fill="currentColor"/>
                </svg>
              </button>
            ) : (
              <button className="btn btn-send" type="submit" id="chatSendBtn" aria-label="Send message" disabled={!text.trim() && attachments.length === 0}>
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                  <line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/>
                </svg>
              </button>
            )}
          </div>
        </div>
      </div>
    </form>
  );
};
