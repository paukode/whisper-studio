/**
 * A message that was not sent stays in the composer.
 *
 * The chat waits for its reconnect recovery before the text leaves the
 * composer (stores/reconnectRecovery): a failed recovery sends nothing and
 * the text stays. A send refused before the server ran it (consent declined,
 * the parallel ceiling, a busy session) puts the text back.
 */
import { render, act, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';

const h = vi.hoisted(() => ({
  send: vi.fn((_q: string, _o?: unknown): Promise<boolean> => Promise.resolve(true)),
  awaitRecovery: vi.fn((_sid: string | null | undefined): Promise<boolean> => Promise.resolve(true)),
}));

vi.mock('@/hooks/useChatStream', () => ({
  useChatStream: () => ({ send: h.send, sendMidTurn: vi.fn(), abort: vi.fn() }),
}));
vi.mock('@/stores/reconnectRecovery', () => ({ awaitRecovery: h.awaitRecovery }));
vi.mock('@/api/agents', () => ({ fetchAgentTypes: () => Promise.resolve([]) }));

import { ChatInput } from './ChatInput';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { getChatStore } from '@/stores/sessionRuntimes';
import { editorOf, pressKey, typeInto } from '@/test/composer';

const SID = 'keep-draft';

const renderChatInput = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <ThemeProvider>{children}</ThemeProvider>
    </QueryClientProvider>
  );
  return render(<ChatInput sessionId={SID} />, { wrapper });
};

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

describe('ChatInput keeps a message that was not sent', () => {
  beforeEach(() => {
    h.send.mockReset().mockResolvedValue(true);
    h.awaitRecovery.mockReset().mockResolvedValue(true);
    useSessionStore.setState({ currentSessionId: SID, liveSessions: {}, sessions: [] });
    getChatStore(SID).getState().finishStream();
    useSettingsStore.setState({ models: [{ key: 'm1', name: 'Model One' }], selectedModel: 'm1', needsLocalModel: false });
  });

  it('a failed recovery sends nothing and the text stays', async () => {
    h.awaitRecovery.mockResolvedValue(false);
    renderChatInput();
    typeInto('what did make print?');
    pressKey('Enter');
    await settle();

    expect(h.awaitRecovery).toHaveBeenCalledWith(SID);
    expect(h.send).not.toHaveBeenCalled();
    expect(editorOf().getText()).toBe('what did make print?');
  });

  it('a send refused before the server ran it puts the text back', async () => {
    h.send.mockResolvedValue(false);
    renderChatInput();
    typeInto('hello there');
    pressKey('Enter');
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(editorOf().getText()).toBe('hello there'));
  });

  it('a send that ran clears the composer', async () => {
    renderChatInput();
    typeInto('hello there');
    pressKey('Enter');
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    expect(editorOf().getText()).toBe('');
  });
});
