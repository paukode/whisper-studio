/**
 * The Mac app's title bar strip: the page reserves the bar's height, which
 * the shell gives in points, in CSS pixels at the current page zoom.
 */
import { afterEach, describe, expect, it } from 'vitest';
import { applyMacShellTitleBar, titleBarCssHeight } from './macShellTitleBar';

afterEach(() => {
  localStorage.clear();
  delete window.__WHISPER_MAC_SHELL;
  delete window.__whisperApplyTitleBar;
  document.documentElement.classList.remove('mac-shell');
  document.documentElement.style.removeProperty('--titlebar-h');
});

describe('Mac title bar strip', () => {
  it('does nothing in a browser', () => {
    applyMacShellTitleBar();
    expect(document.documentElement.classList.contains('mac-shell')).toBe(false);
  });

  it('covers the bar at every page zoom', () => {
    for (const zoom of [0.5, 0.8, 1, 1.25, 2]) {
      expect(titleBarCssHeight(28, zoom) * zoom).toBeGreaterThanOrEqual(28);
    }
    expect(titleBarCssHeight(28, undefined)).toBe(28);
  });

  it('follows a zoom change the shell reports', () => {
    window.__WHISPER_MAC_SHELL = { titlebar: 28, zoom: 1 };
    applyMacShellTitleBar();
    expect(document.documentElement.classList.contains('mac-shell')).toBe(true);
    expect(document.documentElement.style.getPropertyValue('--titlebar-h')).toBe('28px');
    window.__WHISPER_MAC_SHELL.zoom = 0.5;
    window.__whisperApplyTitleBar?.();
    expect(document.documentElement.style.getPropertyValue('--titlebar-h')).toBe('56px');
  });

  it('keeps the newest zoom over a reload', () => {
    localStorage.setItem('whisper_mac_page_zoom', '2');
    window.__WHISPER_MAC_SHELL = { titlebar: 28, zoom: 1 };
    applyMacShellTitleBar();
    expect(document.documentElement.style.getPropertyValue('--titlebar-h')).toBe('14px');
  });
});
