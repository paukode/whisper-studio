import React, { useState, useRef, useCallback, useEffect, useMemo } from 'react';
import { DRAFT_SESSION, useActiveChatStore, getChatStore } from '@/stores/sessionRuntimes';
import { useSendQueueStore, type QueuedMessage } from '@/stores/sendQueueStore';
import { useComposerDraftStore } from '@/stores/composerDraftStore';
import { useComposerAttachmentsStore } from '@/stores/composerAttachmentsStore';
import { sessionFolder, useSessionStore } from '@/stores/sessionStore';
import { connectedPrompts, connectedResources, useMcpStore } from '@/stores/mcpStore';
import { chatModelBlockReason, useSettingsStore } from '@/stores/settingsStore';
import { sessionModelView } from '@/stores/sessionModelSettings';
import { useUIStore } from '@/stores/uiStore';
import { ICON } from '@/components/chat/activityIcons';
import { useChatStream } from '@/hooks/useChatStream';
import { useChatAutocomplete } from '@/hooks/useChatAutocomplete';
import { useSlashCommands } from '@/hooks/useSlashCommands';
import { useComposerDragDrop } from '@/hooks/useComposerDragDrop';
import { useDictationInput } from '@/hooks/useDictationInput';
import { getAttachments, useComposerAttachments, waitForUploads, type ComposerAttachment } from '@/hooks/useComposerAttachments';
import { useComposerDraft } from '@/hooks/useComposerDraft';
import { requestModelChange } from './dataRetentionConsent';
import { toError } from '@/utils/toError';
import { CHAT_INSERT_EVENT } from '@/utils/uiEvents';
import { PermissionGroup, ThinkGroup } from './ComposerGroups';
import { MemoryGroup } from './MemoryGroup';
import {
  BASE_SLASH_COMMANDS,
  SUPPORTED_ATTACHMENT_SUMMARY,
  VOICE_SUBMIT_TRIGGERS,
  type SlashCommand,
} from './chatInputConstants';
import { parseSlashSend, SKILL_COMMAND_PLACEHOLDER } from './composerMenus';
import { ComposerEditor, type ComposerHandle, type ComposerKeyContext } from './composer/ComposerEditor';
import { fetchAgentTypes, type AgentTypeInfo } from '@/api/agents';
import { runMcpPrompt } from '@/api/mcp';
import { sendWithWorkspaceRefs } from '@/hooks/chatStream/workspaceFileTurn';
import { awaitRecovery } from '@/stores/reconnectRecovery';

export interface ChatInputProps {
  sessionId: string | null;
}

// Stable empty array so the queue selector doesn't churn a new reference each
// render for a session with nothing queued.
const EMPTY_QUEUE: QueuedMessage[] = [];

/**
 * Chat input form with slash-command and @-mention autocomplete
 * (skill-autocomplete CSS classes).
 */
export const ChatInput: React.FC<ChatInputProps> = ({ sessionId }) => {
  // Per-session draft: the composer is never remounted on a session switch.
  const [text, setText] = useComposerDraft(sessionId);
  const {
    attachments,
    uploadFilesAsChips,
    attachWorkspacePath,
    removeAttachment,
  } = useComposerAttachments(sessionId);
  // The composer's panels ("How it thinks", permissions, workspace), the
  // model list inside the first, and the More popover: one open at a time.
  const [thinkOpen, setThinkOpen] = useState(false);
  const [permOpen, setPermOpen] = useState(false);
  const [memOpen, setMemOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);

  const composerRef = useRef<ComposerHandle>(null);
  const acRef = useRef<HTMLDivElement>(null);

  // Commands as well as ordinary sends can wait before they reach the stream.
  const chatStream = useChatStream(sessionId);
  const { mic, handleMicClick, inputTextRef, submitRef, stopMic } = useDictationInput({
    text,
    setText,
    composerRef,
    sessionId,
  });
  const {
    fileInputRef,
    isDragOver,
    handleFileSelect,
    handleDragOver,
    handleDragLeave,
    handleDrop,
    pasteFiles,
  } = useComposerDragDrop(uploadFilesAsChips);

  // Close the composer's panels and popovers on a click outside all of them.
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      const target = e.target as HTMLElement;
      if (!target.closest('.toolbar-dropdown-wrap, .cg-wrap')) {
        setThinkOpen(false);
        setPermOpen(false);
        setMemOpen(false);
        setModelOpen(false);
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
      if (!(thinkOpen || permOpen || memOpen || modelOpen)) return;
      e.preventDefault();
      setThinkOpen(false);
      setPermOpen(false);
      setMemOpen(false);
      setModelOpen(false);
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [thinkOpen, permOpen, memOpen, modelOpen]);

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
      // The quote is a block of its own after what is typed already.
      setText((prev) => (prev ? prev.replace(/\n*$/, '\n\n') + insert : insert));
      // Bring focus to the composer so the user can immediately keep typing,
      // on a line of its own after a quoted block.
      requestAnimationFrame(() => composerRef.current?.focusEnd());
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

  // Queued messages for this session's composer (shown as chips above the box).
  const queued = useSendQueueStore((s) => (sessionId ? s.bySession[sessionId] : undefined) ?? EMPTY_QUEUE);

  // Drain the queue: when THIS session's turn ends (natural finish, ESC, or a
  // push send's stop), start the next queued message as a fresh turn, so the
  // queue keeps going instead of dying with the turn. Subscribes to the bound
  // session's store so it fires for the exact turn that ended, not a view switch.
  useEffect(() => {
    if (!sessionId) return;
    return getChatStore(sessionId).subscribe((s, p) => {
      if (p.isStreaming && !s.isStreaming) {
        useSendQueueStore.getState().dequeue(sessionId)?.run();
      }
    });
  }, [sessionId]);

  const wsConnected = useUIStore((s) => s.wsConnected);
  // The folder of the session in view: its project memory lives there.
  const folder = useSessionStore((s) => sessionFolder(s.currentSessionId));
  const wsPath = useUIStore((s) => s.wsPath);

  // Other sessions mentionable via @<slug> for the autocomplete popup. The
  // actual context injection is resolved server-side (cross_session.py);
  // this is purely the typeahead list, so a light client-side filter is fine.
  const allSessions = useSessionStore((s) => s.sessions);
  const mentionableSessions = useMemo(
    () => allSessions.filter((s) => s.id !== sessionId && !s.archived),
    [allSessions, sessionId],
  );

  const models = useSettingsStore((s) => s.models);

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

  const openSettings = useUIStore((s) => s.openSettings);
  const addToast = useUIStore((s) => s.addToast);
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
    composerRef,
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
    memoryOn,
    setMemoryOn,
    openSettings,
    addToast,
    sessionId,
    handlePlanToggle,
    chatStream,
    slashCommands: SLASH_COMMANDS,
  });

  const clearSubmittedText = useCallback((owner: string | null, edit: symbol | undefined) => {
    const key = owner ?? DRAFT_SESSION;
    const drafts = useComposerDraftStore.getState();
    if (drafts.edits[key] !== edit) return false;
    drafts.update(key, '');
    if (useSessionStore.getState().currentSessionId === owner) inputTextRef.current = '';
    return true;
  }, [inputTextRef]);

  // Prepare a send: resolve uploads, slash/MCP prompts and attachments, clear
  // the composer, and return a `dispatch` closure that STARTS the turn (or null
  // when there is nothing to send). Splitting prepare from dispatch lets a
  // mid-stream send be queued: it is prepared now and dispatched when the queue
  // drains. An immediate send runs the closure at once (sendSubmitted).
  const prepareSend = useCallback(
    async (
      owner: string,
      raw: string,
      submittedChips: ComposerAttachment[],
      submittedEdit: symbol | undefined,
    ): Promise<(() => void) | null> => {
      const trimmed = raw.trim();
      // Lazy on-device load: in local/hybrid mode a selected model isn't loaded
      // until the session starts. If the chosen model is on-device and not yet
      // resident, load it (behind the banner) before sending so the first turn
      // shows progress instead of a silent multi-second freeze. Abort the send
      // (keeping the typed text) if the load fails. Cloud models skip this.
      // The model is the one of the session the message goes to.
      {
        const s = useSettingsStore.getState();
        const own = sessionModelView(owner);
        const sel = own.models.find((m) => m.key === own.selectedModel);
        if (sel?.is_local && s.loadedLocalModel !== sel.key) {
          const { loadLocalModel } = await import('@/api/localModel');
          const ready = await loadLocalModel(sel.key, sel.name, s.localContextWindow);
          if (!ready) {
            useUIStore.getState().addToast({
              type: 'error',
              message: `Couldn't load ${sel.name}. Pick a model to start a session.`,
              duration: 5000,
            });
            return null;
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
      if (submittedChips.some(a => a.id.startsWith('_uploading_'))) {
        const cleared = await waitForUploads(owner, submittedChips);
        if (!cleared) {
          useUIStore.getState().addToast({
            type: 'info',
            message: 'Still uploading your file. Try again in a moment.',
            duration: 3000,
          });
          return null;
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
          return null;
        }
      }

      // Recovery can outlast an edit to the chips. Take only the submitted
      // files still present when this send can actually leave the composer.
      if (!(await awaitRecovery(owner))) return null;
      // Resolving a submitted upload changes its id. Files added since Enter,
      // even in this chat, are for the next message.
      const settled = getAttachments(owner).filter(a => !a.id.startsWith('_uploading_') && (
        submittedChips.includes(a) || submittedChips.some(p => p.id === a.placeholderId)
      ));
      const uploaded = [...settled.filter(a => !a.workspacePath), ...(promptAttachment ? [promptAttachment] : [])];
      const refs = settled.flatMap(a => (a.workspacePath ? [{ path: a.workspacePath, folder: a.folder }] : []));
      const currentAttachmentIds = uploaded.map(a => a.id);
      const currentAttachmentNames = uploaded.map(a => a.filename);
      // No text and every upload failed to settle: there is nothing to send.
      if (!trimmed && uploaded.length === 0 && refs.length === 0) return null;
      const clearedText = clearSubmittedText(owner, submittedEdit);
      const clearedEdit = useComposerDraftStore.getState().edits[owner];
      const remainingChips = getAttachments(owner).filter(a => !settled.includes(a));
      useComposerAttachmentsStore.getState().update(owner, remainingChips);
      // A late submit must not stop dictation into a different draft.
      if (clearedText && useSessionStore.getState().currentSessionId === owner) stopMic();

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
      // The turn start, deferred: the composer is already cleared above, so a
      // mid-stream send can sit in the queue and this runs when it drains.
      return () => {
        if (refs.length > 0) {
          sendWithWorkspaceRefs(owner, messageToSend, { refs, ...send });
          return;
        }
        void (async () => {
          const accepted = await chatStream.send(messageToSend, { ...send, sessionId: owner });
          if (accepted !== false) return;
          // Put the refused files back in front of any added since, unless the
          // chip list changed after the send took them. Restore the text only
          // if it was cleared and has not been edited since.
          const chips = useComposerAttachmentsStore.getState();
          if (chips.bySession[owner] === remainingChips) chips.update(owner, [...settled, ...remainingChips]);
          const drafts = useComposerDraftStore.getState();
          if (!clearedText || drafts.edits[owner] !== clearedEdit) return;
          if (useSessionStore.getState().currentSessionId === owner) inputTextRef.current = raw;
          drafts.update(owner, raw);
        })();
      };
    },
    [chatStream, clearSubmittedText, skills, mcpPrompts, inputTextRef, stopMic],
  );

  // The ordinary (not mid-stream) send: prepare and dispatch at once.
  const sendSubmitted = useCallback(
    async (owner: string, raw: string, submittedChips: ComposerAttachment[], submittedEdit: symbol | undefined) => {
      (await prepareSend(owner, raw, submittedChips, submittedEdit))?.();
    },
    [prepareSend],
  );

  // A pending upload or recovery leaves the submitted draft editable. A
  // second Enter on that exact draft is not another send, even on welcome.
  const pendingSubmits = useRef(new Map<string, symbol | undefined>());
  const submitMessage = useCallback(async (raw: string, push = false) => {
    const trimmed = raw.trim();
    const origin = sessionId ?? DRAFT_SESSION;
    const chips = getAttachments(origin);
    if (!trimmed && !chips.length) return;
    const edit = useComposerDraftStore.getState().edits[origin];
    closeAc();

    if (trimmed.startsWith('/') && handleSlashCommand(trimmed)) {
      clearSubmittedText(sessionId, edit);
      return;
    }
    if (/^(plan approved|approve (the )?plan)\.?$/i.test(trimmed)) {
      clearSubmittedText(sessionId, edit);
      void approvePlan();
      return;
    }
    const midTurn = sessionId !== null && getChatStore(sessionId).getState().isStreaming;
    if (!midTurn) {
      const blocked = chatModelBlockReason(sessionModelView(sessionId));
      if (blocked) {
        useUIStore.getState().addToast({ type: 'error', message: blocked, duration: 6000 });
        return;
      }
    }

    // Claim the welcome draft before the first await. createSession moves its
    // text, edit token and chips together, so a New conversation clicked
    // while this send waits starts empty.
    const owner = sessionId ?? useSessionStore.getState().createSession();
    const key = JSON.stringify([owner, raw, chips.map(a => a.placeholderId ?? a.id)]);
    const pending = pendingSubmits.current;
    if (pending.has(key) && pending.get(key) === edit) return;
    pending.set(key, edit);
    try {
      if (midTurn) {
        // A send while a turn streams is QUEUED, not folded into it: prepare it
        // now (resolving uploads and attachments, clearing the composer) and run
        // it when the turn ends. A push send jumps the queue and stops the
        // current turn so it starts at once; ESC and natural completion drain the
        // rest in order (the drain effect above).
        const dispatch = await prepareSend(owner, raw, chips, edit);
        if (!dispatch) return;
        const q = useSendQueueStore.getState();
        const label = trimmed || `${chips.length} attachment${chips.length === 1 ? '' : 's'}`;
        const item = { id: crypto.randomUUID(), text: label, run: dispatch };
        if (push) {
          q.enqueueFront(owner, item);
          chatStream.abort();
        } else {
          q.enqueue(owner, item);
        }
      } else {
        await sendSubmitted(owner, raw, chips, edit);
      }
    } finally {
      if (pending.get(key) === edit) pending.delete(key);
    }
  }, [sessionId, closeAc, handleSlashCommand, clearSubmittedText, approvePlan, chatStream, sendSubmitted, prepareSend]);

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



  /** The composer's keys. True means handled: the editor then types
   *  nothing and the key goes no further. */
  const handleKeyDown = useCallback(
    (e: KeyboardEvent, ctx: ComposerKeyContext): boolean => {
      // Cmd+Enter is "send now", even while the autocomplete popup is up or the
      // caret is in a list: never captured as an item selection. While a turn
      // streams it is the PUSH send: it stops the current turn and starts this
      // message at once (plain Enter queues instead).
      if (e.key === 'Enter' && e.metaKey) {
        void submitMessage(composerRef.current?.markdown() ?? text, true);
        return true;
      }

      // In a code block the keys are the code's: the menus stay closed there.
      if (acVisible && acItems.length > 0 && !ctx.inCode) {
        if (e.key === 'ArrowDown') {
          setAcIndex((prev) => (prev + 1) % acItems.length);
          return true;
        }
        if (e.key === 'ArrowUp') {
          setAcIndex((prev) => (prev - 1 + acItems.length) % acItems.length);
          return true;
        }
        // Enter runs an item that needs no more text; Tab only completes it.
        if (e.key === 'Enter' && !ctx.composing) {
          const send = selectAcItem(acItems[acIndex], 'run');
          if (send) void submitMessage(send);
          return true;
        }
        if (e.key === 'Tab') {
          selectAcItem(acItems[acIndex]);
          return true;
        }
        if (e.key === 'Escape') {
          closeAc();
          return true;
        }
      }

      // Plain Enter sends. In a list it makes the next item (on an empty
      // item it ends the list), in a code block it is a newline, and
      // Shift+Enter is a line break: the editor does those. Enter that
      // confirms an IME composition (CJK input) must not submit.
      if (e.key === 'Enter' && !e.shiftKey && !ctx.composing && !ctx.inList && !ctx.inCode) {
        void submitMessage(composerRef.current?.markdown() ?? text);
        return true;
      }
      return false;
    },
    [acVisible, acItems, acIndex, setAcIndex, selectAcItem, closeAc, submitMessage, text],
  );

  /* ── Scroll selected item into view ── */
  useEffect(() => {
    if (!acVisible || !acRef.current) return;
    const selected = acRef.current.children[acIndex] as HTMLElement | undefined;
    selected?.scrollIntoView({ block: 'nearest' });
  }, [acIndex, acVisible]);

  // The editable element's attributes: the id other code focuses it by, the
  // box style, and what a screen reader needs, including the open menu.
  const acOpen = acVisible && acItems.length > 0;
  const placeholder = isStreaming ? 'Queue a message (Cmd+Enter to send now)...' : 'Fix a bug, build a feature, ask anything...';
  const editorAttributes = useMemo(() => {
    const attrs: Record<string, string> = {
      id: 'chatInput',
      class: 'chat-input',
      role: 'textbox',
      'aria-multiline': 'true',
      'aria-label': 'Chat message input',
      'aria-placeholder': placeholder,
      'aria-haspopup': 'listbox',
      'aria-expanded': String(acOpen),
    };
    if (acOpen) attrs['aria-activedescendant'] = `ac-item-${acIndex}`;
    return attrs;
  }, [placeholder, acOpen, acIndex]);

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

      {/* Queued messages: each waits for the running turn (and the ones before
       *  it) to finish, then sends. × drops one before it runs. */}
      {queued.length > 0 && (
        <div className="send-queue" aria-label="Queued messages">
          {queued.map((m) => (
            <div className="send-queue-item" key={m.id} title={m.text}>
              <span className="send-queue-text">{m.text}</span>
              <button
                type="button"
                className="send-queue-remove"
                aria-label="Remove queued message"
                onClick={() => sessionId && useSendQueueStore.getState().remove(sessionId, m.id)}
              >
                ×
              </button>
            </div>
          ))}
        </div>
      )}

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
          <ComposerEditor
            ref={composerRef}
            value={text}
            onChange={setText}
            onTextChange={(before, inCode) => (inCode ? closeAc() : computeAutocomplete(before))}
            onKeyDown={handleKeyDown}
            onPasteFiles={pasteFiles}
            skills={skills}
            placeholder={placeholder}
            attributes={editorAttributes}
            className="chat-input-editor"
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
          {/* Composer controls: How it thinks, permissions and memory (each
           *  opens its labeled panel), left-aligned on one row. */}
          <div className="chat-toolbar" id="chatToolbar">
            <ThinkGroup
              sessionId={sessionId}
              open={thinkOpen}
              onToggle={() => {
                setThinkOpen((p) => !p);
                setPermOpen(false); setMemOpen(false); setModelOpen(false);
              }}
              onClose={() => { setThinkOpen(false); setModelOpen(false); }}
              modelOpen={modelOpen}
              onToggleModel={() => setModelOpen((p) => !p)}
              onSelectModel={(key) => { setModelOpen(false); void requestModelChange(sessionId, key); }}
            />

            <PermissionGroup
              open={permOpen}
              onToggle={() => {
                setPermOpen((p) => !p);
                setThinkOpen(false); setMemOpen(false); setModelOpen(false);
              }}
              onClose={() => setPermOpen(false)}
              permissionMode={permissionMode}
              onSelectMode={handleSelectMode}
            />

            <MemoryGroup
              open={memOpen}
              onToggle={() => {
                setMemOpen((p) => !p);
                setThinkOpen(false); setPermOpen(false); setModelOpen(false);
              }}
              onClose={() => setMemOpen(false)}
              folder={folder}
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
            {/* Stop button during streaming, send button otherwise. Stop ends the
             *  current turn; any queued message then continues. Enter queues a
             *  message while a turn streams, Cmd+Enter sends it now (stops first). */}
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
