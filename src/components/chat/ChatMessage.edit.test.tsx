import { act, fireEvent, render, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const { resendMock } = vi.hoisted(() => ({ resendMock: vi.fn() }));
vi.mock('@/hooks/chatStream/resend', () => ({ resendUserMessage: resendMock }));

import { useSettingsStore } from '@/stores/settingsStore';
import { editorOf, pressKey, typeInto } from '@/test/composer';
import type { ChatMessage as ChatMessageType } from '@/types/chat';
import { ChatMessage } from './ChatMessage';

/**
 * The edit box of a sent user message is the rich text editor. Enter saves
 * (unless the caret is in a list, where it makes the next item), Cmd+Enter
 * always saves, Escape cancels, and a box the user did not change never
 * resends the message.
 */
describe('editing a sent user message', () => {
  const userMessage = (content: string): ChatMessageType => ({
    role: 'user',
    content,
    timestamp: '2026-12-05T10:00:00.000Z',
  });

  beforeEach(() => {
    resendMock.mockReset().mockResolvedValue(true);
    useSettingsStore.setState({ skills: [] });
  });

  /** Render the message at `index` as the last user message (only it offers
   *  Edit), click Edit, and give back the edit box. */
  function openEdit(content: string, index = 2) {
    const view = render(<ChatMessage message={userMessage(content)} index={index} isLastUser />);
    fireEvent.click(view.getByTitle('Edit'));
    const box = view.container.querySelector<HTMLElement>('.user-msg-edit-input');
    if (!box) throw new Error('no edit box');
    return { ...view, box };
  }

  const editBox = (container: HTMLElement) => container.querySelector('.user-msg-edit-input');

  it('Edit opens the rich edit box holding the message as formatted text', () => {
    const { box } = openEdit('hello **world**');
    expect(box.getAttribute('contenteditable')).toBe('true');
    expect(box.textContent).toBe('hello world');
    expect(box.querySelector('strong')?.textContent).toBe('world');
  });

  it('Enter with no change closes the box and resends nothing', () => {
    const { box, container } = openEdit('hello **world**');
    expect(pressKey('Enter', {}, box)).toBe(true);
    expect(editBox(container)).toBeNull();
    expect(resendMock).not.toHaveBeenCalled();
  });

  it('after a change, Enter resends the message at its index with the new markdown', () => {
    const { box, container } = openEdit('first text', 4);
    typeInto('second text', box);
    expect(pressKey('Enter', {}, box)).toBe(true);
    expect(resendMock).toHaveBeenCalledTimes(1);
    expect(resendMock).toHaveBeenCalledWith(4, 'second text');
    expect(editBox(container)).toBeNull();
  });

  it('Enter inside a list makes the next item and does not save', () => {
    const { box, container } = openEdit('- one\n- two');
    const editor = editorOf(box);
    act(() => {
      editor.commands.focus('end');
    });
    expect(box.querySelectorAll('li')).toHaveLength(2);
    expect(pressKey('Enter', {}, box)).toBe(true);
    expect(box.querySelectorAll('li')).toHaveLength(3);
    expect(editBox(container)).toBe(box);
    expect(resendMock).not.toHaveBeenCalled();
  });

  it('Escape cancels: the box closes, nothing is resent, the original text shows', () => {
    const { box, container } = openEdit('keep this');
    typeInto('changed text', box);
    expect(pressKey('Escape', {}, box)).toBe(true);
    expect(editBox(container)).toBeNull();
    expect(resendMock).not.toHaveBeenCalled();
    expect(container.textContent).toContain('keep this');
    expect(container.textContent).not.toContain('changed text');
  });

  it('Cmd+Enter saves a changed message', () => {
    const { box, container } = openEdit('old words', 1);
    typeInto('new words', box);
    expect(pressKey('Enter', { metaKey: true }, box)).toBe(true);
    expect(resendMock).toHaveBeenCalledWith(1, 'new words');
    expect(editBox(container)).toBeNull();
  });

  it('Cmd+Enter saves even with the caret in a list', () => {
    const { box } = openEdit('- one\n- two', 3);
    const editor = editorOf(box);
    act(() => {
      editor.chain().focus('end').insertContent(' more').run();
    });
    expect(pressKey('Enter', { metaKey: true }, box)).toBe(true);
    expect(resendMock).toHaveBeenCalledTimes(1);
    expect(resendMock).toHaveBeenCalledWith(3, '- one\n- two more');
  });

  it('a message that was not sent again (Cancel in the dialog) opens its box again with the new text', async () => {
    resendMock.mockResolvedValue(false);
    const { box, container } = openEdit('first text', 4);
    typeInto('my rewritten text', box);
    expect(pressKey('Enter', {}, box)).toBe(true);
    expect(resendMock).toHaveBeenCalledWith(4, 'my rewritten text');
    await waitFor(() => expect(editBox(container)).not.toBeNull());
    expect(editBox(container)?.textContent).toBe('my rewritten text');
  });
});
