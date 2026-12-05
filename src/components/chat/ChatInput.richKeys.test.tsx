/**
 * The composer's keys in the rich text editor, through the real ChatInput.
 *
 * Plain Enter sends, except where it edits: in a list it makes the next item
 * (on an empty item it ends the list), in a code block it is a newline, with
 * Shift it is a line break, and while an IME composition is open it confirms
 * the composition. Cmd+Enter always sends. A skill picked from the `/` menu or
 * from the More menu is a skill mention, and the message still asks for that
 * skill. A quote from elsewhere in the app joins the draft as markdown.
 */
import { render, act, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';

const h = vi.hoisted(() => ({
  send: vi.fn((_q: string, _o?: unknown): Promise<void> => Promise.resolve()),
}));

vi.mock('@/hooks/useChatStream', () => ({
  useChatStream: () => ({ send: h.send, sendMidTurn: vi.fn(), abort: vi.fn() }),
}));
vi.mock('@/api/agents', () => ({ fetchAgentTypes: () => Promise.resolve([]) }));

import { ChatInput } from './ChatInput';
import { ThemeProvider } from '@/providers/ThemeProvider';
import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import { useMcpStore } from '@/stores/mcpStore';
import { useComposerAttachmentsStore } from '@/stores/composerAttachmentsStore';
import { useComposerDraftStore } from '@/stores/composerDraftStore';
import { CHAT_INSERT_EVENT } from '@/utils/uiEvents';
import { editorOf, pressKey, typeInto } from '@/test/composer';

const SID = 'rich';

const renderChatInput = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <ThemeProvider>{children}</ThemeProvider>
    </QueryClientProvider>
  );
  const { container } = render(<ChatInput sessionId={SID} />, { wrapper });
  return { container, input: container.querySelector('#chatInput') as HTMLElement };
};

/** Type more text at the caret, as the user would. */
const typeMore = (text: string) => {
  act(() => { editorOf().commands.insertContent(text); });
};

/** Run an editor command that formats the block at the caret. */
const format = (run: (e: ReturnType<typeof editorOf>) => void) => {
  act(() => { run(editorOf()); });
};

/** Let the async send path settle. */
const settle = () => act(async () => {});

/** The names of the top-level blocks of the composer's document. */
const blocks = () => {
  const names: string[] = [];
  editorOf().state.doc.forEach((node) => names.push(node.type.name));
  return names;
};

/** The items of the first list in the composer, as text. */
const listItems = () => {
  const items: string[] = [];
  editorOf().state.doc.descendants((node) => {
    if (node.type.name === 'listItem') {
      items.push(node.textContent);
      return false;
    }
    return true;
  });
  return items;
};

beforeEach(() => {
  h.send.mockClear();
  useSessionStore.setState({ currentSessionId: SID, liveSessions: {}, sessions: [] });
  useSettingsStore.setState({ skills: [{ name: 'meeting_notes', description: 'Notes', enabled: true }] });
  useMcpStore.setState({ servers: [], revision: 1 });
  useComposerAttachmentsStore.setState({ bySession: {} });
});

describe('ChatInput Enter in a list', () => {
  it('makes the next item and sends nothing', async () => {
    renderChatInput();
    typeInto('a');
    format((e) => e.commands.toggleBulletList());

    expect(pressKey('Enter')).toBe(true);
    await settle();

    expect(h.send).not.toHaveBeenCalled();
    expect(listItems()).toEqual(['a', '']);
  });

  it('ends the list on an empty last item, then a second Enter sends the list as markdown', async () => {
    renderChatInput();
    typeInto('a');
    format((e) => e.commands.toggleBulletList());
    pressKey('Enter');
    typeMore('b');
    pressKey('Enter');
    expect(listItems()).toEqual(['a', 'b', '']);

    // Enter on the empty last item: the list ends, nothing goes out.
    pressKey('Enter');
    await settle();
    expect(h.send).not.toHaveBeenCalled();
    expect(listItems()).toEqual(['a', 'b']);
    expect(blocks()).toEqual(['bulletList', 'paragraph']);

    // Out of the list, Enter sends.
    pressKey('Enter');
    await settle();
    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('- a\n- b');
    // The sent text leaves the composer.
    expect(editorOf().getText()).toBe('');
  });

  it('sends with Cmd+Enter while the caret is in an item', async () => {
    renderChatInput();
    typeInto('a');
    format((e) => e.commands.toggleBulletList());
    pressKey('Enter');
    typeMore('b');

    expect(pressKey('Enter', { metaKey: true })).toBe(true);
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('- a\n- b');
  });
});

describe('ChatInput Enter that edits instead of sending', () => {
  it('adds a newline in a code block and sends nothing', async () => {
    renderChatInput();
    typeInto('x = 1');
    format((e) => e.commands.toggleCodeBlock());

    pressKey('Enter');
    typeMore('y = 2');
    await settle();

    expect(h.send).not.toHaveBeenCalled();
    expect(blocks()).toEqual(['codeBlock']);
    expect(editorOf().state.doc.firstChild?.textContent).toBe('x = 1\ny = 2');
  });

  it('opens no / or @ menu in a code block, so Enter stays a newline there', async () => {
    renderChatInput();
    typeInto('x = 1');
    format((e) => e.commands.toggleCodeBlock());
    pressKey('Enter');
    typeMore('@app /');
    await settle();

    expect(document.querySelector('[role="listbox"]')).toBeNull();
    pressKey('Enter');
    await settle();
    expect(h.send).not.toHaveBeenCalled();
    expect(editorOf().state.doc.firstChild?.textContent).toBe('x = 1\n@app /\n');
  });

  it('adds a line break on Shift+Enter and sends nothing; the lines go out together', async () => {
    renderChatInput();
    typeInto('first');

    pressKey('Enter', { shiftKey: true });
    typeMore('second');
    await settle();
    expect(h.send).not.toHaveBeenCalled();
    expect(blocks()).toEqual(['paragraph']);

    pressKey('Enter');
    await settle();
    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('first\nsecond');
  });

  it('sends nothing on an Enter that confirms an IME composition', async () => {
    renderChatInput();
    typeInto('nihon');

    pressKey('Enter', { isComposing: true });
    await settle();

    expect(h.send).not.toHaveBeenCalled();
  });
});

describe('ChatInput skill mentions', () => {
  it('turns a skill picked from the / menu into a mention, and the message asks for that skill', async () => {
    const { container, input } = renderChatInput();
    typeInto('/meet');

    const option = await waitFor(() => {
      const found = Array.from(container.querySelectorAll('[role="option"]'))
        .find((el) => el.textContent?.includes('/meeting-notes'));
      expect(found).toBeDefined();
      return found as HTMLElement;
    });
    act(() => { fireEvent.mouseDown(option); });
    await settle();

    // The pick fills the composer, it does not send.
    expect(h.send).not.toHaveBeenCalled();
    const mention = input.querySelector('[data-skill]');
    expect(mention).not.toBeNull();
    expect(mention?.textContent).toContain('meeting-notes');
    // The typed `/meet` is gone: the draft holds the mention as its markdown.
    expect(useComposerDraftStore.getState().bySession[SID]).toBe('/meeting-notes ');

    typeMore('tidy these up');
    pressKey('Enter');
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send).toHaveBeenCalledWith('tidy these up', expect.objectContaining({
      forceSkill: 'meeting_notes',
      displayText: '/meeting-notes tidy these up',
    }));
  });

  it('puts a skill from the More menu at the start of the message as a mention', async () => {
    const { container, input } = renderChatInput();
    typeInto('tidy these up');

    act(() => { fireEvent.click(container.querySelector('#moreBtn') as HTMLElement); });
    act(() => { fireEvent.click(container.querySelector('[aria-controls="more-sec-skills"]') as HTMLElement); });
    const row = Array.from(container.querySelectorAll('#more-sec-skills .toolbar-dropdown-item'))
      .find((el) => el.textContent?.includes('meeting_notes')) as HTMLElement;
    expect(row).toBeDefined();
    act(() => { fireEvent.click(row); });
    await settle();

    expect(input.querySelector('[data-skill]')).not.toBeNull();
    expect(h.send).not.toHaveBeenCalled();

    pressKey('Enter', { metaKey: true });
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send).toHaveBeenCalledWith('tidy these up', expect.objectContaining({
      forceSkill: 'meeting_notes',
      displayText: '/meeting-notes tidy these up',
    }));
  });
});

describe('ChatInput quote from elsewhere in the app', () => {
  const insert = (text: string) => {
    act(() => { window.dispatchEvent(new CustomEvent(CHAT_INSERT_EVENT, { detail: { text } })); });
  };
  /** The insert focuses the composer on the next frame. */
  const nextFrame = () => act(() => new Promise<void>((resolve) => { requestAnimationFrame(() => resolve()); }));

  it('shows the quote as a quote, and the user types on below it', async () => {
    renderChatInput();
    insert('> quote\n\n');
    await nextFrame();

    expect(blocks()[0]).toBe('blockquote');
    expect(editorOf().state.doc.firstChild?.textContent).toBe('quote');

    typeMore('my reply');
    pressKey('Enter', { metaKey: true });
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('> quote\n\nmy reply');
  });

  it('appends the quote after the draft the user has typed', async () => {
    renderChatInput();
    typeInto('note');
    insert('> quote\n\n');
    await nextFrame();

    expect(blocks().slice(0, 2)).toEqual(['paragraph', 'blockquote']);
    pressKey('Enter', { metaKey: true });
    await settle();

    expect(h.send).toHaveBeenCalledTimes(1);
    expect(h.send.mock.calls[0][0]).toBe('note\n\n> quote');
  });
});
