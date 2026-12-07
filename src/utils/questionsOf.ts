import type { ChatMessage } from '@/types/chat';

/** The question cards a row carries: the `userQuestions` list the stream
 *  writes, or the singular `userQuestion` of a row saved before that list
 *  (or brought in by an import). Every reader of a row's questions goes
 *  through this, so the two shapes never mean different things. */
export function questionsOf(m: ChatMessage): NonNullable<ChatMessage['userQuestions']> {
  if (m.userQuestions?.length) return m.userQuestions;
  return m.userQuestion ? [m.userQuestion] : [];
}
