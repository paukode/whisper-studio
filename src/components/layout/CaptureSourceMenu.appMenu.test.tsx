/**
 * Record > Audio Source > Choose App Audio in the Mac app's menu bar opens
 * the header's audio-source list (macapp/shell/AppMenu.swift).
 */
import { act, render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { CaptureSourceMenu } from './CaptureSourceMenu';
import { APP_MENU_EVENT } from '@/services/appMenuBridge';

const fire = (action: string) =>
  act(() => {
    window.dispatchEvent(new CustomEvent(APP_MENU_EVENT, { detail: { action, arg: '' } }));
  });

describe('CaptureSourceMenu and the menu bar', () => {
  it('opens on Choose App Audio, and ignores other menu actions', () => {
    const view = render(<CaptureSourceMenu />);
    const list = view.container.querySelector('.capture-source-menu')!;
    fire('toggle-sidebar');
    expect(list.classList.contains('open')).toBe(false);
    fire('open-audio-sources');
    expect(list.classList.contains('open')).toBe(true);
  });
});
