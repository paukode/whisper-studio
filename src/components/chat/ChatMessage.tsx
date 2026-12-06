import React, { useState, useCallback, useRef } from 'react';
import type { ChatMessage as ChatMessageType } from '@/types/chat';
import type { ForkInfo } from '@/types/versions';
import { MarkdownRenderer } from '@/components/markdown/MarkdownRenderer';
import { UserMessageText } from './UserMessageText';
import { ComposerEditor } from './composer/ComposerEditor';
import { useSettingsStore } from '@/stores/settingsStore';
import { TaskReportCard } from './TaskReportCard';
import { AgentReportCard } from './AgentReportCard';
import { CompactSummaryCard } from './CompactSummaryCard';
import { CronEventCard } from '@/components/chat/CronEventCard';
import { SessionMessageCard } from '@/components/chat/SessionMessageCard';
import { useSessionStore } from '@/stores/sessionStore';
import { resendUserMessage } from '@/hooks/chatStream/resend';
import { deleteLastMessage, switchVersion } from '@/hooks/chatStream/versions';
import { formatMessageTimestamp } from '@/utils/formatTimestamp';

/** The edit box's editable element: the box style and its name. */
const EDIT_ATTRIBUTES = {
  class: 'user-msg-edit-input',
  'aria-label': 'Edit message',
  role: 'textbox',
  'aria-multiline': 'true',
};

export interface ChatMessageProps {
  message: ChatMessageType;
  index: number;
  /** This is the last user message of the transcript: only it offers Edit,
   *  Regenerate and Delete. */
  isLastUser?: boolean;
  /** The versions of this message, when it is a version head (the store's
   *  forks index). The switcher shows when there is more than one. */
  fork?: ForkInfo;
  /** A versions operation runs in this session: the switcher, Edit,
   *  Regenerate and Delete wait. */
  versionsBusy?: boolean;
}

const ICON_PROPS = {
  width: 12, height: 12, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 2, strokeLinecap: 'round',
} as const;

/** `<  2/3  >`: the versions of one user message. */
const VersionSwitcher: React.FC<{ fork: ForkInfo; busy: boolean; onSwitch: (toHead: string) => void }> = ({ fork, busy, onSwitch }) => {
  const prev = fork.siblings[fork.pos - 2];
  const next = fork.siblings[fork.pos];
  return (
    <div className="msg-version-switch" role="group" aria-label="Message versions">
      <button
        type="button"
        className="msg-action-btn"
        aria-label="Previous version"
        title="Previous version"
        disabled={busy || !prev}
        onClick={() => prev && onSwitch(prev)}
      >
        <svg {...ICON_PROPS}><polyline points="15 18 9 12 15 6"/></svg>
      </button>
      <span className="msg-version-label">{fork.pos}/{fork.count}</span>
      <button
        type="button"
        className="msg-action-btn"
        aria-label="Next version"
        title="Next version"
        disabled={busy || !next}
        onClick={() => next && onSwitch(next)}
      >
        <svg {...ICON_PROPS}><polyline points="9 18 15 12 9 6"/></svg>
      </button>
    </div>
  );
};

/**
 * Renders every row that is not part of an assistant turn: the user bubble
 * and the card roles. Assistant rows render as one bubble per turn
 * (TurnBubble).
 *
 * Structure:
 *   div.chat-msg-wrap.user-wrap
 *     div.chat-msg.user
 *       (content)
 */
const ChatMessageView: React.FC<ChatMessageProps> = ({ message, index, isLastUser = false, fork, versionsBusy = false }) => {
  const [isEditing, setIsEditing] = useState(false);
  const [editText, setEditText] = useState('');
  // Whether the user changed the text: an unchanged edit box never resends,
  // even when its markdown reads a little differently from the original.
  const editedRef = useRef(false);
  const skills = useSettingsStore((s) => s.skills);

  const handleEdit = useCallback(() => {
    setEditText(message.content);
    editedRef.current = false;
    setIsEditing(true);
  }, [message.content]);

  const handleEditChange = useCallback((markdown: string) => {
    editedRef.current = true;
    setEditText(markdown);
  }, []);

  const handleEditConfirm = useCallback(() => {
    const trimmed = editText.trim();
    setIsEditing(false);
    if (!trimmed || !editedRef.current || trimmed === message.content) return;
    // A message that was not sent again (Cancel in the dialog, a failed
    // step) opens its edit box again with the text the user wrote.
    void resendUserMessage(index, trimmed).then((sent) => {
      if (sent) return;
      setEditText(trimmed);
      setIsEditing(true);
    });
  }, [editText, message.content, index]);

  const handleEditCancel = useCallback(() => {
    setIsEditing(false);
  }, []);

  const handleRegenerate = useCallback(() => void resendUserMessage(index), [index]);

  // The last user message deletes from here: the reply to it goes with it,
  // and the file changes they made are undone (hooks/chatStream/versions).
  const handleDelete = useCallback(() => {
    const sessionId = useSessionStore.getState().currentSessionId;
    if (sessionId && message.id) void deleteLastMessage(sessionId, message.id);
  }, [message.id]);

  const handleSwitch = useCallback((toHead: string) => {
    const sessionId = useSessionStore.getState().currentSessionId;
    if (sessionId && message.id) void switchVersion(sessionId, message.id, toHead);
  }, [message.id]);

  const hasVersions = !!fork && fork.count > 1;

  // cron_event rows render as a standalone card: none of the user bubble's
  // chrome (edit, regenerate, copy, attachments) applies. Hooks above are
  // still called on every render so React's rules-of-hooks stay satisfied.
  // The payload was delivered either live via SSE (useChatStream ->
  // addMessage) or by session resume (chat_history JSON), always nested
  // under cronEvent.
  if (message.role === 'cron_event') {
    return message.cronEvent ? <CronEventCard event={message.cronEvent} /> : null;
  }

  // The wake turn's answer to agent reports that landed with no live turn:
  // the assistant speaking, so it gets the assistant bubble, with a small
  // label saying why it appeared without a prompt.
  if (message.role === 'agent_answer') {
    const text = message.agentAnswer?.text ?? '';
    if (!text) return null;
    return (
      <div className="chat-msg-wrap assistant-wrap">
        <div className="chat-msg assistant agent-answer">
          <div className="agent-answer-label">
            Answered from the agents' reports{message.agentAnswer?.team_name ? ` (${message.agentAnswer.team_name})` : ''}
          </div>
          <MarkdownRenderer content={text} />
        </div>
      </div>
    );
  }

  // Agent reports delivered outside a live turn (cancelled team, background
  // or resumed agent). UI-only in storage; the model reads a relabeled copy.
  // Left-aligned at an assistant turn's width, but not a bubble: no message
  // actions, and the timestamp only when the payload carries one. A report
  // with no agents has nothing to show, so it draws nothing at all.
  if (message.role === 'agent_report') {
    const report = message.agentReport;
    if (!report?.agents?.length) return null;
    return (
      <div className="chat-msg-wrap assistant-wrap agent-report-wrap">
        <AgentReportCard report={report} />
        {report.timestamp && <span className="msg-timestamp">{formatMessageTimestamp(report.timestamp)}</span>}
      </div>
    );
  }

  // The result of a background command this chat started, which finished
  // after its turn ended. UI-only in storage; the model reads a relabeled
  // copy (server/tasks/wake.py). Drawn like an agent report.
  if (message.role === 'task_report') {
    const report = message.taskReport;
    if (!report) return null;
    return (
      <div className="chat-msg-wrap assistant-wrap agent-report-wrap">
        <TaskReportCard report={report} />
        {report.timestamp && <span className="msg-timestamp">{formatMessageTimestamp(report.timestamp)}</span>}
      </div>
    );
  }

  // A /compact summary: everything above it reaches the model only as this
  // summary from now on (visible_chat_history).
  if (message.role === 'compact_summary') {
    return (
      <div className="chat-msg-wrap assistant-wrap agent-report-wrap">
        <CompactSummaryCard summary={message.content} info={message.compactSummary} />
        <span className="msg-timestamp">{formatMessageTimestamp(message.timestamp)}</span>
      </div>
    );
  }

  // Cross-session message rows: a text message another session sent this
  // one via SendMessage.session. Same UI-only-in-storage contract as
  // cron events (the backend relabels it as a user turn before the
  // model sees it, see visible_chat_history).
  if (message.role === 'session_message') {
    if (message.sessionMessage) {
      return <SessionMessageCard message={message.sessionMessage} />;
    }
    return null;
  }

  if (message.role !== 'user') return null;

  return (
    <div className="chat-msg-wrap user-wrap">
      <div className={`chat-msg user${isEditing ? ' editing' : ''}`}>
        {isEditing ? (
          <>
            <ComposerEditor
              value={editText}
              onChange={handleEditChange}
              onKeyDown={(e, ctx) => {
                if (e.key === 'Escape') { handleEditCancel(); return true; }
                if (e.key !== 'Enter' || ctx.composing) return false;
                if (e.metaKey) { handleEditConfirm(); return true; }
                // In a list Enter makes the next item; in code, a newline.
                if (e.shiftKey || ctx.inList || ctx.inCode) return false;
                handleEditConfirm();
                return true;
              }}
              skills={skills}
              placeholder=""
              attributes={EDIT_ATTRIBUTES}
              className="user-msg-edit-wrap"
              autoFocus
            />
            <div className="user-msg-edit-hint">
              <kbd>Enter</kbd> to save &middot;{' '}
              <kbd>Shift</kbd>+<kbd>Enter</kbd> for newline &middot;{' '}
              <kbd>Esc</kbd> to cancel
            </div>
            <div className="user-msg-edit-actions">
              <button className="edit-confirm" onClick={handleEditConfirm} title="Save & resend (Enter)" type="button">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
                  <polyline points="20 6 9 17 4 12"/>
                </svg>
              </button>
              <button onClick={handleEditCancel} title="Cancel (Esc)" type="button">
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
                  <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
                </svg>
              </button>
            </div>
          </>
        ) : (
          <>
            {/* Attached files, rendered inside the user bubble above the
             * text, matching the affordance you get in ChatGPT /
             * Claude.ai. Read from `attachmentNames` which useChatStream
             * stamps onto the message at send time. Each chip is read-
             * only (already sent) and reveals the full filename on
             * hover so very long names stay readable. */}
            {message.attachmentNames && message.attachmentNames.length > 0 && (
              <div className="msg-attachments">
                {message.attachmentNames.map((name, i) => (
                  <div key={`${name}-${i}`} className="msg-attachment-chip" title={name}>
                    <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                      <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>
                      <polyline points="14 2 14 8 20 8"/>
                    </svg>
                    <span className="msg-attachment-name">{name}</span>
                  </div>
                ))}
              </div>
            )}
            <UserMessageText text={message.content} />
          </>
        )}

        {message.timestamp && (
          <span className="msg-timestamp">
            {formatMessageTimestamp(message.timestamp)}
          </span>
        )}

        <div className={`msg-actions${hasVersions ? ' has-versions' : ''}`}>
          {hasVersions && fork && <VersionSwitcher fork={fork} busy={versionsBusy} onSwitch={handleSwitch} />}
          <button className="msg-action-btn" onClick={() => void navigator.clipboard.writeText(message.content)} title="Copy">
            <svg {...ICON_PROPS}>
              <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
            </svg>
          </button>
          {isLastUser && (
            <>
              <button className="msg-action-btn" onClick={handleEdit} title="Edit" disabled={versionsBusy}>
                <svg {...ICON_PROPS}>
                  <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/>
                  <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>
                </svg>
              </button>
              <button className="msg-action-btn" onClick={handleRegenerate} title="Regenerate" disabled={versionsBusy}>
                <svg {...ICON_PROPS}>
                  <polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/>
                </svg>
              </button>
              <button className="msg-action-btn" onClick={handleDelete} title="Delete" disabled={versionsBusy}>
                <svg {...ICON_PROPS}>
                  <polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/>
                </svg>
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};

/** Memoized: the panel re-renders for its own state (the new-messages pill,
 *  a turn starting or ending), and a long session must not re-render every
 *  message each time. Messages are immutable store objects, so identity is
 *  the right comparison; isLastUser, fork and versionsBusy are props, so the
 *  row re-renders when it stops or starts being the last user message or
 *  its versions change. */
export const ChatMessage = React.memo(ChatMessageView);
