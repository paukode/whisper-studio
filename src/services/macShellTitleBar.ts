/**
 * In the Mac app the window's title bar is transparent and the page runs up
 * under it (macapp/shell/TitleBar.swift). The shell says so with
 * window.__WHISPER_MAC_SHELL; the page then reserves the bar's height at the
 * top of the sessions pane and the header (html.mac-shell, --titlebar-h), so
 * both panes paint their own color behind the window buttons. No-op in a
 * browser.
 */
import { STORAGE_KEYS } from '@/utils/storageKeys';

declare global {
  interface Window {
    /** Set by the shell: the bar's height in points and the page zoom. */
    __WHISPER_MAC_SHELL?: { titlebar: number; zoom?: number };
    /** The shell calls it again after a page zoom change. */
    __whisperApplyTitleBar?: () => void;
  }
}

/** The zoom the shell last reported: a reload after a zoom change keeps the
 *  launch value in the marker, the stored one is newer. */
function currentZoom(marker: number | undefined): number | undefined {
  const stored = Number(localStorage.getItem(STORAGE_KEYS.MAC_PAGE_ZOOM));
  return stored > 0 ? stored : marker;
}

/** The bar's height in CSS pixels: page zoom scales CSS pixels, not points. */
export function titleBarCssHeight(points: number, zoom: number | undefined): number {
  const z = zoom && zoom > 0 ? zoom : 1;
  return Math.ceil(points / z);
}

export function applyMacShellTitleBar(): void {
  const shell = window.__WHISPER_MAC_SHELL;
  if (!shell) return;
  const root = document.documentElement;
  root.classList.add('mac-shell');
  root.style.setProperty('--titlebar-h', `${titleBarCssHeight(shell.titlebar, currentZoom(shell.zoom))}px`);
  window.__whisperApplyTitleBar = applyMacShellTitleBar;
}
