import React, { useMemo, useState } from 'react';
import type { ToolUseEvent } from '@/types/chat';
import type { DisplayEntry } from '@/components/chat/turnEntries';
import { useTaskStore, taskProgress, type SessionTask } from '@/stores/taskStore';
import { useSessionStore } from '@/stores/sessionStore';
import { useActiveChatStore } from '@/stores/sessionRuntimes';
import { NOT_RUN_RESULT } from '@/hooks/chatStream/notRun';

/**
 * The Tasks card: the whole task list, in the chat, as an open checklist with
 * no box: the model's intro sentence (the Tasks call's optional `intro`), a
 * round status icon per task, and a "2 of 5 done" line under the list. The
 * chat is cut into sections by the user's messages. A section in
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

/** The newest intro sentence that these calls wrote, or null. A call that
 *  only changes statuses leaves the intro out, so the one before it stays.
 *  A refused call or one that never ran wrote nothing. */
export function writtenIntro(tools: readonly ToolUseEvent[]): string | null {
  for (let i = tools.length - 1; i >= 0; i -= 1) {
    if (!isTaskTool(tools[i]) || !listOf(tools[i])) continue;
    const intro = (tools[i].input as { intro?: unknown } | undefined)?.intro;
    if (typeof intro === 'string' && intro.trim()) return intro.trim();
  }
  return null;
}

/** What one card shows: the list and the intro sentence above it. */
export interface WrittenCard {
  tasks: SessionTask[];
  intro: string | null;
}

function writtenCard(tools: readonly ToolUseEvent[]): WrittenCard | null {
  const tasks = writtenList(tools);
  return tasks ? { tasks, intro: writtenIntro(tools) } : null;
}

export interface TaskCardPlacement {
  /** Closed sections: display entry position -> the card after that entry. */
  pinned: Map<number, WrittenCard>;
  /** The last card the open section wrote in its committed rows, or null.
   *  LiveTaskCard adds the calls that are still streaming. */
  open: WrittenCard | null;
}

/**
 * Where the chat shows Tasks cards. A user message closes the section before
 * it: when that section wrote a list, its card goes right above the user
 * message (after the entry before it). Other rows (an agent report, a cron
 * event) do not close a section. Pure: reads the rows, never changes them.
 */
export function placeTaskCards(entries: readonly DisplayEntry[]): TaskCardPlacement {
  const pinned = new Map<number, WrittenCard>();
  let section: ToolUseEvent[] = [];
  entries.forEach((entry, n) => {
    if (entry.kind === 'message') {
      if (entry.message.role !== 'user') return;
      const card = writtenCard(section);
      if (card && n > 0) pinned.set(n - 1, card);
      section = [];
      return;
    }
    for (const row of entry.rows) {
      for (const t of row.toolUse ?? []) if (isTaskTool(t)) section.push(t);
    }
  });
  return { pinned, open: writtenCard(section) };
}

/**
 * The status icon of one task, a circle:
 *  - pending: an empty ring;
 *  - in progress: a faint ring with an arc turning round it while the turn
 *    runs (an accent ring with a dot when it does not);
 *  - completed: a filled accent circle with a tick. `fresh` is a task that
 *    completed while this card was on screen: the circle grows in and the
 *    tick draws in. A list that loads done shows it still.
 */
function StatusIcon({ status, spin, fresh }: { status: string; spin: boolean; fresh: boolean }) {
  if (status === 'completed') {
    return (
      <svg className={`task-card-icon done${fresh ? ' fresh' : ''}`} width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <circle cx="12" cy="12" r="9" className="task-card-dot-fill" />
        <path className="task-card-tick" d="M8 12.5l2.6 2.6L16.2 9.5" pathLength={24} />
      </svg>
    );
  }
  if (status === 'in_progress') {
    return (
      <svg className={`task-card-icon running${spin ? ' spin' : ''}`} width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <circle cx="12" cy="12" r="9" className="task-card-ring" />
        {spin ? <path className="task-card-arc" d="M12 3a9 9 0 0 1 9 9" /> : <circle cx="12" cy="12" r="3.5" className="task-card-dot" />}
      </svg>
    );
  }
  return (
    <svg className="task-card-icon pending" width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <circle cx="12" cy="12" r="9" className="task-card-ring" />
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
  /** The model's sentence above the list (the Tasks call's `intro`). */
  intro?: string | null;
  /** The open section's card (LiveTaskCard). It comes in with a short
   *  entrance; a pinned card takes the live card's place without one. */
  live?: boolean;
  /** The live card while the turn runs: the task in progress spins and the
   *  header says so. A pinned card, or the live card after the turn ended,
   *  shows the same list without motion. */
  running?: boolean;
}

/** One Tasks card: the intro sentence, every task, then the count. */
export const TaskCard: React.FC<TaskCardProps> = ({ tasks, intro = null, live = false, running = false }) => {
  if (tasks.length === 0) return null;
  const { done, total, active } = taskProgress(tasks);
  const spin = running && active;

  return (
    <div className="chat-msg-wrap assistant-wrap task-card-wrap">
      <section
        className={`task-card${live ? ' live' : ''}${spin ? ' active' : ''}${done === total ? ' done' : ''}`}
        aria-label={`Tasks: ${done} of ${total} done`}
      >
        {intro && <p className="task-card-intro">{intro}</p>}
        <ul className="task-card-list">
          {tasks.map((t) => <TaskRow key={t.id} task={t} spin={spin} />)}
        </ul>
        <div className="task-card-count">{`${done} of ${total} done`}</div>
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
export const LiveTaskCard: React.FC<{ committed: WrittenCard | null }> = ({ committed }) => {
  const sessionId = useSessionStore((s) => s.currentSessionId);
  const storeTasks = useTaskStore((s) => (sessionId ? s.tasksBySession[sessionId] : undefined));
  const isStreaming = useActiveChatStore((s) => s.isStreaming);
  const streamTools = useActiveChatStore((s) => s.currentStreamToolUse);
  const streamed = useMemo(() => (isStreaming ? writtenCard(streamTools) : null), [isStreaming, streamTools]);
  const written = streamed ?? committed;
  if (!written) return null;
  const tasks = storeTasks && storeTasks.length > 0 ? storeTasks : written.tasks;
  // A status-only call in the stream carries no intro: keep the committed one.
  const intro = written.intro ?? committed?.intro ?? null;
  return <TaskCard tasks={tasks} intro={intro} live running={isStreaming} />;
};
