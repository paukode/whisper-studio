/**
 * The arrow of New session opens its menu under the arrow: the menu's right
 * edge meets the arrow's right edge and the menu grows toward the left.
 */
import { act, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { NewSessionButton } from './NewSessionButton';
import { useHiddenFoldersStore } from '@/stores/hiddenFoldersStore';
import { useSessionStore } from '@/stores/sessionStore';

const rect = (left: number, top: number, width: number, height: number) =>
  ({ left, top, width, height, right: left + width, bottom: top + height, x: left, y: top, toJSON: () => ({}) }) as DOMRect;

beforeEach(() => {
  useHiddenFoldersStore.setState({ hidden: [] });
  useSessionStore.setState({ sessions: [] as never });
  vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb) => {
    cb(0);
    return 0;
  });
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.classList.contains('new-session-more')) return rect(300, 40, 36, 32);
    return rect(0, 0, 0, 0);
  });
  // The menu's layout size (its box is scaled by the open animation).
  vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.classList.contains('ws-context-menu') ? 220 : 0;
  });
});
afterEach(() => vi.restoreAllMocks());

it('opens the menu right-aligned under the arrow', () => {
  render(<NewSessionButton />);
  act(() => {
    fireEvent.click(screen.getByRole('button', { name: 'New session options' }));
  });
  const menu = screen.getByRole('menu');
  expect(menu.style.left).toBe(`${336 - 220}px`);
  expect(menu.style.top).toBe('76px');
  expect(menu.style.visibility).toBe('');
});
