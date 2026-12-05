import React, { useCallback, useMemo } from 'react';
import type { ChatMessage } from '@/types/chat';
import type { SessionTask } from '@/stores/taskStore';
import { TurnSegment, sameRows } from '@/components/chat/TurnSegment';
import { traceRuns } from '@/components/chat/turnEntries';
import { getActiveChatStore } from '@/stores/sessionRuntimes';
import { useSessionStore } from '@/stores/sessionStore';
import { resendUserMessage } from '@/hooks/chatStream/resend';
import { deleteLastReply, lastUserRow } from '@/hooks/chatStream/versions';
import { useUIStore } from '@/stores/uiStore';
import { formatMessageTimestamp } from '@/utils/formatTimestamp';
import { exportTurn, copyRichText, turnText } from '@/components/chat/messageActions';

const NO_CHECKPOINTS: ReadonlyMap<number, SessionTask[]> = new Map();

export interface TurnBubbleProps {
  /** The turn's assistant rows, the store's own objects, in order. */
  rows: ChatMessage[];
  /** The store index of each row. */
  indices: number[];
  /** Task checkpoints by store index (resolveTaskCheckpoints). */
  taskCheckpoints?: ReadonlyMap<number, SessionTask[]>;
  /** The store index whose Tasks entry renders live, or -1. */
  liveCheckpointIdx?: number;
  /** Suppress the msgIn entrance: the turn already animated in as the live
   *  reply, and a bubble that remounts must not replay it. */
  noEnter?: boolean;
  /** Set while this turn still streams: draws the live tail (the reply being
   *  written right now) inside this bubble, after the committed rows. The
   *  bubble never subscribes to the stream itself: the tail does. */
  renderLive?: () => React.ReactNode;
  /** This is the reply to the last user message: only it offers Regenerate
   *  and Delete. */
  isLastTurn?: boolean;
  /** A versions operation runs in this session: Regenerate and Delete wait. */
  versionsBusy?: boolean;
}

const ICON_PROPS = {
  width: 12, height: 12, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 2, strokeLinecap: 'round',
} as const;

/**
 * One assistant turn, one bubble. The turn's rows (prose before a tool call,
 * the tool work, every card) render in order as TurnSegments, one for each
 * run of rows whose tool traces draw as one list (traceRuns); after the last
 * one, once per turn: the last row's timestamp and the actions. Copy takes
 * the prose of all rows. On the reply to the last user message only,
 * Regenerate sends that message again and Delete removes the reply, with
 * their file changes undone (hooks/chatStream/versions).
 *
 * Structure:
 *   div.chat-msg-wrap.assistant-wrap.turn (one fixed width: style.css)
 *     div.chat-msg.assistant
 *       (segments) (live tail) (timestamp) (actions)
 */
const TurnBubbleView: React.FC<TurnBubbleProps> = ({
  rows, indices, taskCheckpoints = NO_CHECKPOINTS, liveCheckpointIdx = -1, noEnter, renderLive, isLastTurn = false,
  versionsBusy = false,
}) => {
  const last = rows[rows.length - 1];
  const runs = useMemo(() => traceRuns(rows), [rows]);

  const handleRegenerate = useCallback(() => {
    // Send the last user message again, with its files. The history is cut
    // AT that message (resendUserMessage), since the send adds it again: cut
    // after it, the question stood in the transcript twice and reached the
    // model twice.
    const lastUser = lastUserRow(getActiveChatStore().getState().messages);
    if (lastUser) void resendUserMessage(lastUser.index);
  }, []);

  const handleCopyRich = useCallback(() => {
    if (!copyRichText(turnText(rows))) {
      useUIStore.getState().addToast({ type: 'error', message: 'Could not copy as rich text', persist: false });
    }
  }, [rows]);

  const handleDelete = useCallback(() => {
    const sessionId = useSessionStore.getState().currentSessionId;
    if (sessionId) void deleteLastReply(sessionId);
  }, []);

  return (
    <div className="chat-msg-wrap assistant-wrap turn">
      <div className={`chat-msg assistant${noEnter ? ' no-enter' : ''}`}>
        {runs.map((run) => (
          // Keyed by the run's first row, so a row that joins the last run
          // re-renders that run and never remounts it.
          <TurnSegment
            key={`${rows[run[0]].timestamp}-${run[0]}`}
            rows={run.map((k) => rows[k])}
            indices={run.map((k) => indices[k])}
            taskCheckpoints={taskCheckpoints}
            liveCheckpointIdx={liveCheckpointIdx}
          />
        ))}

        {renderLive ? (
          // The turn is still being written: the timestamp and actions wait
          // for the turn to end.
          renderLive()
        ) : (
          <>
            {last.timestamp && (
              <span className="msg-timestamp">
                {formatMessageTimestamp(last.timestamp)}
              </span>
            )}

            <div className="msg-actions">
              <button className="msg-action-btn" onClick={() => void navigator.clipboard.writeText(turnText(rows))} title="Copy">
                <svg {...ICON_PROPS}>
                  <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
                </svg>
              </button>
              <button className="msg-action-btn" onClick={handleCopyRich} title="Copy Rich Text">
                <svg {...ICON_PROPS}>
                  <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
                  <polyline points="15 14 17 16 21 12"/>
                </svg>
              </button>
              {isLastTurn && (
                <>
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
              <button className="msg-action-btn" onClick={() => exportTurn(rows)} title="Export">
                <svg {...ICON_PROPS}>
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>
                </svg>
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
};

/** Two renders of a turn draw the same thing when they hold the same rows
 *  (sameRows), the same entrance and live tail, and both are or are not the
 *  last turn with an operation running: a long session must not re-render every turn when one row is
 *  added at the end. */
function sameTurn(a: TurnBubbleProps, b: TurnBubbleProps): boolean {
  if (a.noEnter !== b.noEnter || a.renderLive !== b.renderLive) return false;
  if ((a.isLastTurn ?? false) !== (b.isLastTurn ?? false)) return false;
  if ((a.versionsBusy ?? false) !== (b.versionsBusy ?? false)) return false;
  return sameRows(
    { ...a, taskCheckpoints: a.taskCheckpoints ?? NO_CHECKPOINTS, liveCheckpointIdx: a.liveCheckpointIdx ?? -1 },
    { ...b, taskCheckpoints: b.taskCheckpoints ?? NO_CHECKPOINTS, liveCheckpointIdx: b.liveCheckpointIdx ?? -1 },
  );
}

export const TurnBubble = React.memo(TurnBubbleView, sameTurn);
