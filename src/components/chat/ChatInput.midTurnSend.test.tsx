/**
 * A message composed while a turn streams is QUEUED, not folded into the turn.
 *
 * Enter queues (it sends when the current turn, and anything queued before it,
 * ends); Cmd+Enter is the push send (it stops the current turn and sends now).
 * The button row keeps one button: Stop while a turn runs, Send otherwise.
 */
import { render, act, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';

const h = vi.hoisted(() => ({
  send: vi.fn((_q: string, _o?: unknown): Promise<void> => Promise.resolve()),
  sendMidTurn: vi.fn((_q: string): Promise<boolean> => Promise.resolve(true)),
  abort: vi.fn(),
}));

vi.mock('@/hooks/useChatStream', () => ({
  useChatStream: () => ({ send: h.send, sendMidTurn: h.sendMidTurn, abort: h.abort }),
}));

import { ChatInput } from './ChatInput';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { useSessionStore } from '@/stores/sessionStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import { useSendQueueStore } from '@/stores/sendQueueStore';
import { pressKey, typeInto } from '@/test/composer';

const renderChatInput = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <ThemeProvider>{children}</ThemeProvider>
    </QueryClientProvider>
  );
  return render(<ChatInput sessionId="mid" />, { wrapper });
};

const streaming = (on: boolean) => {
  useSessionStore.setState({ currentSessionId: 'mid', liveSessions: {}, sessions: [] });
  const chat = getChatStore('mid').getState();
  if (on) chat.startTurn('streaming');
  else chat.finishStream();
};

/** The placeholder the editable element announces (the editor shows it
 *  over an empty document from this attribute). */
const placeholderOf = (container: HTMLElement) =>
  container.querySelector('#chatInput')?.getAttribute('aria-placeholder') ?? '';

describe('ChatInput while a turn is streaming', () => {
  beforeEach(() => {
    h.send.mockClear();
    h.sendMidTurn.mockClear();
    h.abort.mockClear();
    useSendQueueStore.setState({ bySession: {} });
  });

  it('shows one button, Stop, and no Send', async () => {
    streaming(true);
    const { container } = renderChatInput();
    expect(container.querySelector('.btn-chat-stop')).toBeTruthy();
    expect(container.querySelector('#chatSendBtn')).toBeNull();
  });

  it('Stop aborts, and does not send', async () => {
    streaming(true);
    const { container } = renderChatInput();
    typeInto('never mind');
    await act(async () => {
      fireEvent.click(container.querySelector('.btn-chat-stop') as HTMLButtonElement);
    });
    expect(h.abort).toHaveBeenCalledTimes(1);
    expect(h.sendMidTurn).not.toHaveBeenCalled();
  });

  it('Enter queues the message instead of folding it into the running turn', async () => {
    streaming(true);
    renderChatInput();
    typeInto('hold on, check the yml first');
    expect(pressKey('Enter')).toBe(true);
    await act(async () => {});
    // Queued, not sent yet, and never folded into the running turn.
    expect(h.sendMidTurn).not.toHaveBeenCalled();
    expect(h.send).not.toHaveBeenCalled();
    // It waits in the queue (shown as a bubble at the end of the chat).
    expect(useSendQueueStore.getState().bySession.mid?.map((m) => m.text)).toEqual([
      'hold on, check the yml first',
    ]);
  });

  it('a queued message sends as a new turn when the current one ends', async () => {
    streaming(true);
    renderChatInput();
    typeInto('run the tests next');
    pressKey('Enter');
    await act(async () => {});
    await act(async () => { streaming(false); });
    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('run the tests next');
    expect(useSendQueueStore.getState().bySession.mid).toEqual([]);
  });

  it('Cmd+Enter is a push send: it stops the current turn, then sends', async () => {
    streaming(true);
    renderChatInput();
    typeInto('stop and do this instead');
    expect(pressKey('Enter', { metaKey: true })).toBe(true);
    await act(async () => {});
    expect(h.abort).toHaveBeenCalledTimes(1);
    // The pushed message runs once the stopped turn ends (the drain).
    await act(async () => { streaming(false); });
    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('stop and do this instead');
  });

  it('says in the placeholder that a typed message will queue', async () => {
    streaming(true);
    const { container } = renderChatInput();
    expect(placeholderOf(container)).toMatch(/queue/i);
  });

  it('typing does not conjure a Send button next to Stop', async () => {
    streaming(true);
    const { container } = renderChatInput();
    typeInto('also save it as a png');
    expect(container.querySelector('#chatSendBtn')).toBeNull();
    expect(container.querySelectorAll('.btn-chat-stop')).toHaveLength(1);
  });

  it('shows no Stop button, and sends normally, when nothing is running', async () => {
    streaming(false);
    const { container } = renderChatInput();
    expect(container.querySelector('.btn-chat-stop')).toBeNull();
    expect(placeholderOf(container)).not.toMatch(/running turn/i);
    typeInto('start something new');
    await act(async () => {
      fireEvent.click(container.querySelector('#chatSendBtn') as HTMLButtonElement);
    });
    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('start something new');
    expect(h.sendMidTurn).not.toHaveBeenCalled();
  });
});
