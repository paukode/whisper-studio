/**
 * A user message offers Edit, Regenerate and Delete only when it is the last
 * user message, and Copy always. A message with more than one version shows
 * the `< 2/3 >` switcher, last or not, and its buttons switch to the version
 * next to it.
 */
import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const { switchVersion, deleteLastMessage } = vi.hoisted(() => ({
  switchVersion: vi.fn(async (..._args: unknown[]) => true),
  deleteLastMessage: vi.fn(async (..._args: unknown[]) => true),
}));
vi.mock('@/hooks/chatStream/versions', () => ({ switchVersion, deleteLastMessage }));
vi.mock('@/hooks/chatStream/resend', () => ({ resendUserMessage: vi.fn(async () => true) }));

import { useSessionStore } from '@/stores/sessionStore';
import { useSettingsStore } from '@/stores/settingsStore';
import type { ChatMessage as ChatMessageType } from '@/types/chat';
import type { ForkInfo } from '@/types/versions';
import { ChatMessage } from './ChatMessage';

const SID = 'sess-versions-ui';
const message: ChatMessageType = {
  id: 'head-b',
  role: 'user',
  content: 'Rename the helper.',
  timestamp: '2026-12-05T10:00:00.000Z',
};
const fork: ForkInfo = { pos: 2, count: 3, siblings: ['head-a', 'head-b', 'head-c'] };

beforeEach(() => {
  useSettingsStore.setState({ skills: [] });
  useSessionStore.setState({ currentSessionId: SID });
  switchVersion.mockClear();
  deleteLastMessage.mockClear();
});

afterEach(() => {
  useSessionStore.setState({ currentSessionId: null });
});

describe('the actions of a user message', () => {
  it('an earlier user message offers Copy only', () => {
    render(<ChatMessage message={message} index={0} />);
    expect(screen.getByTitle('Copy')).toBeTruthy();
    expect(screen.queryByTitle('Edit')).toBeNull();
    expect(screen.queryByTitle('Regenerate')).toBeNull();
    expect(screen.queryByTitle('Delete')).toBeNull();
  });

  it('the last user message offers Edit, Regenerate and Delete too, also after it becomes the last', () => {
    const { rerender } = render(<ChatMessage message={message} index={0} />);
    rerender(<ChatMessage message={message} index={0} isLastUser />);
    expect(screen.getByTitle('Edit')).toBeTruthy();
    expect(screen.getByTitle('Regenerate')).toBeTruthy();
    expect(screen.getByTitle('Delete')).toBeTruthy();
  });

  it('Edit, Regenerate and Delete wait while an operation of the session runs', () => {
    const { rerender } = render(<ChatMessage message={message} index={0} isLastUser versionsBusy />);
    for (const title of ['Edit', 'Regenerate', 'Delete']) {
      expect((screen.getByTitle(title) as HTMLButtonElement).disabled).toBe(true);
    }
    expect((screen.getByTitle('Copy') as HTMLButtonElement).disabled).toBe(false);
    rerender(<ChatMessage message={message} index={0} isLastUser />);
    expect((screen.getByTitle('Delete') as HTMLButtonElement).disabled).toBe(false);
  });

  it('Delete removes the message through the versions operation, by its row id', () => {
    render(<ChatMessage message={message} index={4} isLastUser />);
    fireEvent.click(screen.getByTitle('Delete'));
    expect(deleteLastMessage).toHaveBeenCalledWith(SID, 'head-b');
  });
});

describe('the version switcher', () => {
  it('shows nothing for a message with one version', () => {
    render(<ChatMessage message={message} index={0} fork={{ pos: 1, count: 1, siblings: ['head-b'] }} />);
    expect(screen.queryByLabelText('Previous version')).toBeNull();
    expect(screen.queryByText('1/1')).toBeNull();
  });

  it('shows the place of this version, on an earlier message too', () => {
    render(<ChatMessage message={message} index={0} fork={fork} />);
    expect(screen.getByText('2/3')).toBeTruthy();
    expect(screen.getByLabelText('Previous version')).toBeTruthy();
    expect(screen.getByLabelText('Next version')).toBeTruthy();
  });

  it('switches to the version before or after this one', () => {
    render(<ChatMessage message={message} index={0} fork={fork} />);
    fireEvent.click(screen.getByLabelText('Previous version'));
    expect(switchVersion).toHaveBeenLastCalledWith(SID, 'head-b', 'head-a');
    fireEvent.click(screen.getByLabelText('Next version'));
    expect(switchVersion).toHaveBeenLastCalledWith(SID, 'head-b', 'head-c');
  });

  it('disables the button at each end, and both while an operation runs', () => {
    const { rerender } = render(
      <ChatMessage message={{ ...message, id: 'head-a' }} index={0} fork={{ ...fork, pos: 1 }} />,
    );
    expect(screen.getByLabelText('Previous version')).toHaveProperty('disabled', true);
    expect(screen.getByLabelText('Next version')).toHaveProperty('disabled', false);

    rerender(<ChatMessage message={{ ...message, id: 'head-c' }} index={0} fork={{ ...fork, pos: 3 }} />);
    expect(screen.getByLabelText('Next version')).toHaveProperty('disabled', true);

    rerender(<ChatMessage message={message} index={0} fork={fork} versionsBusy />);
    expect(screen.getByLabelText('Previous version')).toHaveProperty('disabled', true);
    expect(screen.getByLabelText('Next version')).toHaveProperty('disabled', true);
    fireEvent.click(screen.getByLabelText('Next version'));
    expect(switchVersion).not.toHaveBeenCalled();
  });
});
