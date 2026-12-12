import { afterEach, describe, expect, it, vi } from 'vitest';
import { APP_MENU_EVENT, hasAppMenu, onAppMenuAction, postAppMenuState, type AppMenuState } from './appMenuBridge';

const fire = (detail: unknown) => window.dispatchEvent(new CustomEvent(APP_MENU_EVENT, { detail }));

/** The bridge passes the state through as it is; its shape is the hook's concern. */
const state = { hasSession: false, folders: [] } as unknown as AppMenuState;

afterEach(() => {
  delete (window as unknown as { webkit?: unknown }).webkit;
});

describe('appMenuBridge', () => {
  it('hands a known action and its argument to the handler, until unsubscribed', () => {
    const handler = vi.fn();
    const off = onAppMenuAction(handler);
    fire({ action: 'new-session', arg: '/p/zeta' });
    fire({ action: 'toggle-sidebar' });
    off();
    fire({ action: 'new-session', arg: '/p/other' });
    expect(handler.mock.calls).toEqual([
      ['new-session', '/p/zeta'],
      ['toggle-sidebar', ''],
    ]);
  });

  it('ignores an unknown action, a missing detail and a non-string action', () => {
    const handler = vi.fn();
    const off = onAppMenuAction(handler);
    fire({ action: 'format-disk' });
    fire(null);
    fire({ action: 42 });
    off();
    expect(handler).not.toHaveBeenCalled();
  });

  it('posts the state to the shell only when the shell listens', () => {
    expect(hasAppMenu()).toBe(false);
    expect(() => postAppMenuState(state)).not.toThrow();
    const postMessage = vi.fn();
    (window as unknown as { webkit: unknown }).webkit = { messageHandlers: { appMenu: { postMessage } } };
    expect(hasAppMenu()).toBe(true);
    postAppMenuState(state);
    expect(postMessage).toHaveBeenCalledWith(state);
  });
});
