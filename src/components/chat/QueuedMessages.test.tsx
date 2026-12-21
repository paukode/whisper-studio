/**
 * The user's waiting messages at the end of the chat: a queued message shows
 * as a user bubble labelled Queued, with Send now and remove; a message sent
 * into the running turn shows as "Sent to this turn".
 */
import { render, act, fireEvent, screen } from '@testing-library/react';
import { describe, it, expect, beforeEach, vi } from 'vitest';

import { QueuedMessages } from './QueuedMessages';
import { useSessionStore } from '@/stores/sessionStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import { useSendQueueStore, type QueuedMessage } from '@/stores/sendQueueStore';

const SESSION = 'queued-view';

const item = (text: string): QueuedMessage => ({ id: `id-${text}`, text, run: vi.fn() });

const queueOf = () => useSendQueueStore.getState().bySession[SESSION] ?? [];

beforeEach(() => {
  useSessionStore.setState({ currentSessionId: SESSION, liveSessions: {}, sessions: [] });
  useSendQueueStore.setState({ bySession: {} });
  const chat = getChatStore(SESSION).getState();
  chat.finishStream();
  chat.takePendingNotes();
});

describe('QueuedMessages', () => {
  it('shows each queued message as a user bubble labelled Queued, in order', () => {
    useSendQueueStore.getState().enqueue(SESSION, item('first'));
    useSendQueueStore.getState().enqueue(SESSION, item('second'));
    const { container } = render(<QueuedMessages />);
    const bubbles = [...container.querySelectorAll('.queued-msg')];
    expect(bubbles.map((b) => b.querySelector('.chat-msg.user')?.textContent)).toEqual(['first', 'second']);
    expect(bubbles.every((b) => b.classList.contains('user-wrap'))).toBe(true);
    expect(screen.getAllByText('Queued')).toHaveLength(2);
    expect(screen.getAllByRole('button', { name: 'Send now' })).toHaveLength(2);
  });

  it('remove drops the message without running it', () => {
    const a = item('drop me');
    useSendQueueStore.getState().enqueue(SESSION, a);
    render(<QueuedMessages />);
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Remove queued message' })); });
    expect(queueOf()).toEqual([]);
    expect(a.run).not.toHaveBeenCalled();
  });

  it('Send now while a turn runs stops the turn and puts the message first', () => {
    getChatStore(SESSION).getState().startTurn('streaming');
    const a = item('later');
    const b = item('urgent');
    useSendQueueStore.getState().enqueue(SESSION, a);
    useSendQueueStore.getState().enqueue(SESSION, b);
    render(<QueuedMessages />);
    act(() => { fireEvent.click(screen.getAllByRole('button', { name: 'Send now' })[1]); });
    // The turn is stopped; the composer's drain then runs the front message.
    expect(getChatStore(SESSION).getState().isStreaming).toBe(false);
    expect(queueOf().map((m) => m.text)).toEqual(['urgent', 'later']);
  });

  it('Send now with no turn running runs the message at once', () => {
    const a = item('go');
    const b = item('after');
    useSendQueueStore.getState().enqueue(SESSION, a);
    useSendQueueStore.getState().enqueue(SESSION, b);
    render(<QueuedMessages />);
    act(() => { fireEvent.click(screen.getAllByRole('button', { name: 'Send now' })[0]); });
    expect(a.run).toHaveBeenCalledTimes(1);
    expect(b.run).not.toHaveBeenCalled();
    expect(queueOf().map((m) => m.text)).toEqual(['after']);
  });

  it('a message sent into the running turn says so, and has no queue controls', () => {
    getChatStore(SESSION).getState().startTurn('streaming');
    getChatStore(SESSION).getState().queueMidTurnNote({
      role: 'user', content: 'aim for the goal', timestamp: 't-1',
    });
    const { container } = render(<QueuedMessages />);
    expect(screen.getByText('Sent to this turn')).toBeTruthy();
    expect(container.querySelector('.pending-note .chat-msg.user')?.textContent).toBe('aim for the goal');
    expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();
  });
});
