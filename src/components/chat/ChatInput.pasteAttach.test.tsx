/**
 * DOM-level wiring test for paste-to-attach: a paste event carrying files on
 * the composer's editable element must become an attachment chip (uploading
 * badge, then the real id from /api/upload), while a plain text paste leaves
 * the chips alone and goes into the message. The hook unit tests cover the
 * handler logic; this pins the editor's paste wiring (ComposerEditor's
 * handlePaste) itself.
 */
import { render, act, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';

vi.mock('@/hooks/useChatInputMic', () => ({
  useChatInputMic: () => ({
    isRecording: false, isConnecting: false, error: null,
    start: vi.fn(), stop: vi.fn(), toggle: vi.fn(),
  }),
}));
vi.mock('@/hooks/useChatStream', () => ({
  useChatStream: () => ({ send: vi.fn(() => Promise.resolve()), abort: vi.fn() }),
}));

import { ChatInput } from './ChatInput';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { editorOf } from '@/test/composer';
import { useComposerAttachmentsStore } from '@/stores/composerAttachmentsStore';

const renderChatInput = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <ThemeProvider>{children}</ThemeProvider>
    </QueryClientProvider>
  );
  const view = render(<ChatInput sessionId="s1" />, { wrapper });
  return { ...view, input: view.container.querySelector('#chatInput') as HTMLElement };
};

/** A clipboard as the paste event carries it: files, and text by type. */
const clipboard = (files: File[], text = '') => ({
  files,
  types: text ? ['text/plain'] : [],
  getData: (type: string) => (type === 'text/plain' ? text : ''),
});

describe('ChatInput paste-to-attach', () => {
  const realFetch = globalThis.fetch;
  let resolveUpload: (chips: { id: string; filename: string }[]) => void;

  beforeEach(() => {
    // Composer chips now live in a module-level per-session store, so reset
    // it between cases (both render sessionId "s1") for a clean composer.
    useComposerAttachmentsStore.setState({ bySession: {} });
    globalThis.fetch = vi.fn((input: RequestInfo | URL) => {
      if (String(input).includes('/api/upload')) {
        return new Promise((resolve) => {
          resolveUpload = (chips) =>
            resolve(new Response(JSON.stringify({ attachments: chips }), { status: 200 }));
        });
      }
      // Everything else ChatInput polls on mount is irrelevant here.
      return Promise.resolve(new Response('{}', { status: 200 }));
    }) as typeof fetch;
  });
  afterEach(() => { globalThis.fetch = realFetch; });

  it('turns a pasted file into an attachment chip', async () => {
    const { container, input } = renderChatInput();
    const file = new File(['x'], 'shot.png', { type: 'image/png' });

    await act(async () => {
      fireEvent.paste(input, { clipboardData: clipboard([file]) });
    });

    // Instant placeholder chip while the upload is in flight.
    const chip = container.querySelector('.attachment-chip') as HTMLElement;
    expect(chip).not.toBeNull();
    expect(chip.textContent).toContain('shot.png');
    expect(chip.querySelector('.attachment-uploading')).not.toBeNull();

    // Upload resolves → the chip swaps to the real attachment id.
    await act(async () => { resolveUpload([{ id: 'att-1', filename: 'shot.png' }]); });
    await waitFor(() => {
      expect(container.querySelector('.attachment-uploading')).toBeNull();
    });
    expect(container.querySelector('.attachment-chip')?.textContent).toContain('shot.png');
  });

  it('leaves a text-only paste to the editor: no chip, the text is in the message', async () => {
    const { container, input } = renderChatInput();

    await act(async () => {
      fireEvent.paste(input, { clipboardData: clipboard([], 'plain text') });
    });

    expect(container.querySelector('.attachment-chip')).toBeNull();
    expect(editorOf(input).getText()).toBe('plain text');
  });

  it('keeps the text out of the message when files come with it', async () => {
    const { container, input } = renderChatInput();
    const file = new File(['x'], 'notes.txt', { type: 'text/plain' });

    await act(async () => {
      fireEvent.paste(input, { clipboardData: clipboard([file], 'notes.txt') });
    });

    expect(container.querySelector('.attachment-chip')?.textContent).toContain('notes.txt');
    expect(editorOf(input).getText()).toBe('');
  });
});
