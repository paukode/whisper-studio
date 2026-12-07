import React, { useMemo, useState } from 'react';
import type { ToolUseEvent } from '@/types/chat';
import type { DisplayEntry } from '@/components/chat/turnEntries';
import { useTaskStore, taskProgress, type SessionTask } from '@/stores/taskStore';
import { useSessionStore } from '@/stores/sessionStore';
import { useActiveChatStore } from '@/stores/sessionRuntimes';
import { NOT_RUN_RESULT } from '@/hooks/chatStream/notRun';

/**
 * The Tasks card: the whole task list, in the chat, with a status icon per
 * task. The chat is cut into sections by the user's messages. A section in
 * which the model wrote a task list gets one card, after the last thing the
 * section shows:
 *
 *  - The open section (after the last user message) has the live card. It
 *    sits under the turn while the model works and follows each change.
 *  - When the user sends a message, the section closes and its card stays
 *    where it was, with the list as the section left it. A later change to
 *    the list gets a new card at the end of the chat.
 *
 * A card never goes away when every task is done, or when the model clears
 * the list: it shows the last list its section wrote.
 */

/** True for a call of the task list tool. */
export function isTaskTool(t: ToolUseEvent): boolean {
  return t.toolName === 'Tasks';
}

/** The list one Tasks call wrote: its items, in order. A call the tracker
 *  refused, or one that never ran, wrote nothing (null). A call that is
 *  still running counts: its result comes in a moment. */
function listOf(t: ToolUseEvent): SessionTask[] | null {
  if (typeof t.result === 'string' && (t.result.startsWith('Error:') || t.result === NOT_RUN_RESULT)) return null;
  const items = (t.input as { items?: unknown } | undefined)?.items;
  if (!Array.isArray(items)) return null;
  return items.map((item, n) => {
    const o = (item ?? {}) as Record<string, unknown>;
    return {
      id: String(n + 1),
      subject: typeof o.content === 'string' && o.content ? o.content : '(task)',
      status: typeof o.status === 'string' && o.status ? o.status : 'pending',
    };
  });
}

/** The last non-empty list that these calls wrote, or null when they wrote
 *  none. Each Tasks call holds the whole list, so the newest one is the
 *  list. An empty list (the model cleared it) does not hide the card: the
 *  list before it stays on screen. */
export function writtenList(tools: readonly ToolUseEvent[]): SessionTask[] | null {
  for (let i = tools.length - 1; i >= 0; i -= 1) {
    if (!isTaskTool(tools[i])) continue;
    const list = listOf(tools[i]);
    if (list && list.length > 0) return list;
  }
  return null;
}

export interface TaskCardPlacement {
  /** Closed sections: display entry position -> the list the card after
   *  that entry shows. */
  pinned: Map<number, SessionTask[]>;
  /** The last list the open section wrote in its committed rows, or null.
   *  LiveTaskCard adds the calls that are still streaming. */
  open: SessionTask[] | null;
}

/**
 * Where the chat shows Tasks cards. A user message closes the section before
 * it: when that section wrote a list, its card goes right above the user
 * message (after the entry before it). Other rows (an agent report, a cron
 * event) do not close a section. Pure: reads the rows, never changes them.
 */
export function placeTaskCards(entries: readonly DisplayEntry[]): TaskCardPlacement {
  const pinned = new Map<number, SessionTask[]>();
  let section: ToolUseEvent[] = [];
  entries.forEach((entry, n) => {
    if (entry.kind === 'message') {
      if (entry.message.role !== 'user') return;
      const list = writtenList(section);
      if (list && n > 0) pinned.set(n - 1, list);
      section = [];
      return;
    }
    for (const row of entry.rows) {
      for (const t of row.toolUse ?? []) if (isTaskTool(t)) section.push(t);
    }
  });
  return { pinned, open: writtenList(section) };
}

/** The rounded box every status icon draws. pathLength 64 makes the dash
 *  pattern of the twin comets loop exactly once around the edge. */
const BOX = { x: 3, y: 3, width: 18, height: 18, rx: 4 } as const;

/**
 * The status icon of one task, a rounded box:
 *  - pending: an empty box;
 *  - in progress: a faint box with two comets racing round its edge while
 *    the turn runs (a still accent outline when it does not);
 *  - completed: the box filled with the accent and a tick. `fresh` is a task
 *    that completed while this card was on screen: the fill rises from the
 *    bottom and the tick draws in. A list that loads done shows it still.
 */
function StatusIcon({ status, spin, fresh }: { status: string; spin: boolean; fresh: boolean }) {
  if (status === 'completed') {
    return (
      <svg className={`task-card-icon done${fresh ? ' fresh' : ''}`} width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <rect {...BOX} className="task-card-box" />
        <rect {...BOX} className="task-card-box-fill" />
        <path className="task-card-tick" d="M7.5 12.5l3 3 6-6.5" pathLength={24} />
      </svg>
    );
  }
  if (status === 'in_progress') {
    return (
      <svg className={`task-card-icon running${spin ? ' spin' : ''}`} width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <rect {...BOX} className="task-card-box track" />
        {spin && <rect {...BOX} className="task-card-comets" pathLength={64} />}
      </svg>
    );
  }
  return (
    <svg className="task-card-icon pending" width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <rect {...BOX} className="task-card-box" />
    </svg>
  );
}

const STATUS_WORDS: Record<string, string> = {
  completed: 'done',
  in_progress: 'in progress',
  pending: 'pending',
};

/** One task. It keeps the status it first showed, so a task that becomes
 *  completed while the card is on screen plays the finish animation, and a
 *  task that was already done when the card mounted does not. */
function TaskRow({ task, spin }: { task: SessionTask; spin: boolean }) {
  const [firstStatus] = useState(task.status);
  const fresh = task.status === 'completed' && firstStatus !== 'completed';
  return (
    <li
      className={`task-card-item status-${task.status}`}
      aria-label={`${task.subject}: ${STATUS_WORDS[task.status] ?? task.status}`}
    >
      <StatusIcon status={task.status} spin={spin} fresh={fresh} />
      <span className="task-card-subject">{task.subject}</span>
    </li>
  );
}

export interface TaskCardProps {
  tasks: SessionTask[];
  /** The open section's card (LiveTaskCard). It comes in with a short
   *  entrance; a pinned card takes the live card's place without one. */
  live?: boolean;
  /** The live card while the turn runs: the task in progress spins and the
   *  header says so. A pinned card, or the live card after the turn ended,
   *  shows the same list without motion. */
  running?: boolean;
}

/** One Tasks card: a header with the count and a bar, then every task. */
export const TaskCard: React.FC<TaskCardProps> = ({ tasks, live = false, running = false }) => {
  if (tasks.length === 0) return null;
  const { done, total, active } = taskProgress(tasks);
  const pct = total ? Math.round((done / total) * 100) : 0;
  const allDone = done === total;
  const spin = running && active;

  return (
    <div className="chat-msg-wrap assistant-wrap task-card-wrap">
      <section
        className={`task-card${live ? ' live' : ''}${spin ? ' active' : ''}${allDone ? ' done' : ''}`}
        aria-label={`Tasks: ${done} of ${total} done`}
      >
        <div className="task-card-head">
          <svg className="task-card-head-icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <polyline points="9 11 12 14 22 4" />
            <path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11" />
          </svg>
          <span className="task-card-label">Tasks</span>
          <span className="task-card-count">{done}/{total}</span>
          <span className="task-card-bar" aria-hidden="true"><span className="task-card-bar-fill" style={{ width: `${pct}%` }} /></span>
          {allDone && <span className="task-card-status done">all done</span>}
          {!allDone && spin && <span className="task-card-status">in progress</span>}
        </div>
        <ul className="task-card-list">
          {tasks.map((t) => <TaskRow key={t.id} task={t} spin={spin} />)}
        </ul>
        {running && <div className="sr-only" aria-live="polite">{`${done} of ${total} tasks done`}</div>}
      </section>
    </div>
  );
};

/**
 * The card of the open section. It shows when that section wrote a list, in
 * its committed rows (`committed`) or in a call that is still streaming. The
 * session's task store is the live list (todo_update, and the hydrate on
 * load), so the card reads it, and falls back to the written list when the
 * store is empty (the model cleared the list) or not loaded yet.
 */
export const LiveTaskCard: React.FC<{ committed: SessionTask[] | null }> = ({ committed }) => {
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const storeTasks = useTaskStore((s) => (sessionId ? s.tasksBySession[sessionId] : undefined));
  const isStreaming = useActiveChatStore((s) => s.isStreaming);
  const streamTools = useActiveChatStore((s) => s.currentStreamToolUse);
  const streamed = useMemo(() => (isStreaming ? writtenList(streamTools) : null), [isStreaming, streamTools]);
  const written = streamed ?? committed;
  if (!written) return null;
  const tasks = storeTasks && storeTasks.length > 0 ? storeTasks : written;
  return <TaskCard tasks={tasks} live running={isStreaming} />;
};
