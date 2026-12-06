import { get, post } from '@/api/client';
import { useUIStore } from '@/stores/uiStore';
import { useDockStore } from '@/stores/dockStore';

/**
 * Click delegation for chat links.
 *
 * These kinds are intercepted so they land in the right-side dock instead of
 * navigating away or opening a browser tab:
 *  - Index / semantic-search "source" links use the `#wsfile=<url-encoded path>`
 *    fragment scheme (chosen because the fragment survives HTML sanitization).
 *    A plain click opens the file in the dock; a modifier-click (Cmd/Alt)
 *    reveals it in Finder.
 *  - A link written as a file path, such as the model's own
 *    [plan.md](docs/plan.md) or a relative link inside a markdown file the
 *    dock shows, opens the same way. The web view would otherwise resolve it
 *    against the app's own address and replace the whole app with the
 *    backend's 404.
 *  - `http://localhost:*` / `127.0.0.1` / `[::1]` links (a dev server the
 *    assistant mentioned) open in the Live preview pane, mirroring Claude Code.
 * No other link may load a page in the app window.
 * Returns a cleanup function.
 */
const PREFIX = '#wsfile=';
// Documentation references from @docs answers: `#docspage=<url-encoded page>`
// with an optional `&h=<heading id>`. Opens the bundled docs site in the dock.
const DOCS_PREFIX = '#docspage=';
// Pages are flat filenames inside docs/; anything else (path separators,
// traversal) is rejected and the click falls through as a no-op link.
const DOCS_PAGE_RE = /^[\w][\w.-]*\.html$/;

export interface DocsPageTarget {
  page: string;
  anchor?: string;
}

/** Parse a `#docspage=<url-encoded page>&h=<anchor>` reference href.
 * Returns null for non-docs hrefs or an invalid page name. */
export function parseDocsPageHref(href: string): DocsPageTarget | null {
  if (!href.startsWith(DOCS_PREFIX)) return null;
  const frag = href.slice(DOCS_PREFIX.length);
  const amp = frag.indexOf('&');
  const rawPage = amp === -1 ? frag : frag.slice(0, amp);
  let page: string;
  try {
    page = decodeURIComponent(rawPage);
  } catch {
    page = rawPage;
  }
  if (!DOCS_PAGE_RE.test(page)) return null;
  const t: DocsPageTarget = { page };
  if (amp !== -1) {
    for (const param of frag.slice(amp + 1).split('&')) {
      if (param.startsWith('h=')) {
        try {
          t.anchor = decodeURIComponent(param.slice(2));
        } catch {
          t.anchor = param.slice(2);
        }
      }
    }
  }
  return t;
}
// Matches http(s) URLs whose host is loopback, so a dev-server link routes to
// the Live pane rather than hijacking the app tab. A scheme-relative one
// (//localhost:3000) counts: the Mac shell loads a loopback page in place.
const LOCALHOST_RE = /^(?:https?:)?\/\/(localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(:\d+)?([/?#]|$)/i;

// A URL scheme. No dot in it, so a path with a line ("a.ts:12") is not read
// as one (the sanitizer drops such an href without a slash anyway).
const SCHEME_RE = /^[A-Za-z][A-Za-z0-9+-]*:/;

export interface WsFileTarget {
  path: string;
  startLine?: number;
  endLine?: number;
  /** `os` when the link explicitly asks to open with the OS default app
   * (server.index.citations.created_file_link — a just-written deliverable,
   * not a citation into an existing file) rather than the in-app dock. */
  openMode?: 'os';
}

/**
 * Parse a `#wsfile=<url-quoted path>&L=<start>-<end>` citation href, or a
 * `#wsfile=<url-quoted path>&open=os` created-file href.
 *
 * The path is url-quoted, so any literal `&`/`:` in it is percent-encoded and the
 * FIRST raw `&` is unambiguously the path/params boundary — we split there BEFORE
 * decoding (decoding the whole slice would corrupt a path containing `%26`).
 * `&L=`/`&open=` are optional and independent (legacy citation links omit both);
 * malformed/reversed ranges degrade gracefully. Returns null for non-`#wsfile=` hrefs.
 */
export function parseWsFileHref(href: string): WsFileTarget | null {
  if (!href.startsWith(PREFIX)) return null;
  const frag = href.slice(PREFIX.length);
  const amp = frag.indexOf('&');
  const rawPath = amp === -1 ? frag : frag.slice(0, amp);
  let path: string;
  try {
    path = decodeURIComponent(rawPath);
  } catch {
    path = rawPath;
  }
  const t: WsFileTarget = { path };
  if (amp !== -1) {
    for (const param of frag.slice(amp + 1).split('&')) {
      const lineMatch = /^L=(\d+)(?:-(\d+))?$/.exec(param);
      if (lineMatch) {
        let s = parseInt(lineMatch[1], 10);
        let e = lineMatch[2] ? parseInt(lineMatch[2], 10) : s;
        if (s < 1) continue;
        if (e < s) [s, e] = [e, s];
        t.startLine = s;
        t.endLine = e;
        continue;
      }
      if (param === 'open=os') {
        t.openMode = 'os';
        continue;
      }
      // unknown/malformed params are ignored (forward-compatible)
    }
  }
  return t;
}

/**
 * Parse an href written as a file path: relative (`docs/a.md`, `./a.md`,
 * `../a.md`) or absolute (`/Users/me/a.md`), with an optional line or range
 * as `:12`, `:12-20`, `#L12` or `#L12-L20`. The path is percent-decoded and a
 * query is dropped. Returns null for a URL with a scheme, a scheme-relative
 * URL, an in-page `#anchor`, and an href that names no path (`?q=1`).
 */
export function parsePathHref(href: string): WsFileTarget | null {
  if (!href || href.startsWith('#') || href.startsWith('//') || SCHEME_RE.test(href)) return null;
  let rest = href;
  let fragment = '';
  const hash = rest.indexOf('#');
  if (hash !== -1) {
    fragment = rest.slice(hash + 1);
    rest = rest.slice(0, hash);
  }
  const query = rest.indexOf('?');
  if (query !== -1) rest = rest.slice(0, query);
  let path: string;
  try {
    path = decodeURIComponent(rest);
  } catch {
    path = rest;
  }
  let lines = /:(\d+)(?:-(\d+))?$/.exec(path);
  if (lines) path = path.slice(0, lines.index);
  else lines = /^L(\d+)(?:-L?(\d+))?$/.exec(fragment);
  if (!path) return null;
  const t: WsFileTarget = { path };
  if (lines) {
    let s = parseInt(lines[1], 10);
    let e = lines[2] ? parseInt(lines[2], 10) : s;
    if (e < s) [s, e] = [e, s];
    if (s >= 1) {
      t.startLine = s;
      t.endLine = e;
    }
  }
  return t;
}

/** An absolute path with its `.`, `..` and empty segments resolved, so two
 *  links to one file open the same dock panel. */
function normalizePath(path: string): string {
  const out: string[] = [];
  for (const seg of path.split('/')) {
    if (seg === '' || seg === '.') continue;
    if (seg === '..') out.pop();
    else out.push(seg);
  }
  return `/${out.join('/')}`;
}

// The connected-workspace root, used to canonicalize the relative paths that
// legacy citations (old transcripts, pre-absolute-href) carry so they dedupe to
// the same dock panel as absolute ones. Fetched fresh per click (never cached):
// new citations are absolute so this runs only for rare legacy relative links,
// and a cache would go stale/negative when the user switches or disconnects a
// workspace, opening the wrong file.
async function workspaceRoot(): Promise<string | null> {
  try {
    const s = await get<{ connected: boolean; path?: string }>('/api/workspace/status');
    return s.connected && s.path ? s.path.replace(/\/+$/, '') : null;
  } catch {
    return null;
  }
}

/** ``path`` made absolute and normalized: a relative one against ``baseDir``
 *  (absolute or workspace-relative) and then the connected workspace. Null
 *  for a relative path with no workspace connected. */
async function resolvePath(path: string, baseDir?: string): Promise<string | null> {
  let full = path;
  if (!full.startsWith('/') && baseDir) full = `${baseDir}/${full}`;
  if (!full.startsWith('/')) {
    const root = await workspaceRoot();
    if (!root) return null;
    full = `${root}/${full}`;
  }
  return normalizePath(full);
}

function fileName(t: WsFileTarget): string {
  return t.path.split('/').filter(Boolean).pop() || t.path;
}

function errorToast(message: string): void {
  useUIStore.getState().addToast({ type: 'error', message });
}

async function openCitedFile(t: WsFileTarget, baseDir?: string): Promise<void> {
  const path = await resolvePath(t.path, baseDir);
  if (!path) {
    errorToast(`Couldn't open ${fileName(t)}: no workspace is connected.`);
    return;
  }
  useDockStore.getState().openFile({
    path,
    title: fileName(t),
    startLine: t.startLine,
    endLine: t.endLine,
  });
}

async function revealFile(t: WsFileTarget, baseDir?: string): Promise<void> {
  const path = await resolvePath(t.path, baseDir);
  try {
    if (!path) throw new Error('no workspace');
    await post('/api/workspace/reveal', { path });
  } catch {
    errorToast(`Couldn't reveal ${fileName(t)}. Is it in the connected workspace?`);
  }
}

// A just-created deliverable: open with the OS default app, the way a Finder
// double-click would, instead of the in-app dock viewer. /open-with resolves
// an absolute path fine (os.path.join discards the workspace root when the
// second argument is already absolute) so no relative-path juggling is needed.
async function openFileExternally(t: WsFileTarget, name: string): Promise<void> {
  try {
    await post('/api/workspace/open-with', { path: t.path });
  } catch {
    errorToast(`Couldn't open ${name}. Is its workspace still connected?`);
  }
}

/** True when ``href`` resolves to the app's own address, so following it
 *  would load a page in place of the app. An in-page #anchor does not. */
function loadsInAppWindow(href: string): boolean {
  if (!href || href.startsWith('#')) return false;
  try {
    return new URL(href, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

/** The hover hint saying where a click on this chat link goes, or null for a
 *  link these handlers leave to the browser. */
function chatLinkHint(href: string): string | null {
  if (LOCALHOST_RE.test(href)) return 'Opens in the Live preview pane';
  if (href.startsWith(DOCS_PREFIX)) return 'Opens this documentation page in the side panel';
  const revealHint = 'Cmd-click to reveal in Finder.';
  if (href.startsWith(PREFIX)) {
    return href.includes('&open=os')
      ? `Click to open in your default app. ${revealHint}`
      : `Click to open in the side panel. ${revealHint}`;
  }
  if (parsePathHref(href)) return `Click to open in the side panel. ${revealHint}`;
  return null;
}

export interface LinkHandlerOptions {
  /** The folder a relative path link resolves against: the folder of the
   *  markdown file on show. Unset (the chat): the connected workspace. */
  baseDir?: string;
}

export function attachWsFileHandlers(
  container: HTMLElement,
  { baseDir }: LinkHandlerOptions = {},
): () => void {
  const onClick = (e: MouseEvent) => {
    const anchor = (e.target as HTMLElement | null)?.closest('a');
    if (!anchor) return;
    const href = anchor.getAttribute('href') || '';
    const modifier = e.metaKey || e.altKey;

    // Route localhost/dev-server links into the Live preview pane. A
    // modifier-click opens a real browser tab instead (the Mac shell hands
    // window.open to the default browser); left to the default action, the
    // Mac shell would load the page in place of the app.
    if (LOCALHOST_RE.test(href)) {
      e.preventDefault();
      const url = new URL(href, window.location.href).href;
      if (modifier) window.open(url, '_blank', 'noopener');
      else useDockStore.getState().previewUrl(url);
      return;
    }

    // Documentation references open the docs pane at the cited page/heading,
    // the same pane the header's ? button opens.
    const docsTarget = parseDocsPageHref(href);
    if (docsTarget) {
      e.preventDefault();
      useDockStore.getState().openDocs(docsTarget.page, docsTarget.anchor);
      return;
    }

    const target = parseWsFileHref(href);
    if (target) {
      e.preventDefault();

      // Escape hatch: modifier-click reveals the file in the OS file browser.
      if (modifier) {
        void revealFile(target);
        return;
      }

      // A created-file link has no in-app dock view to fall back to, so a
      // plain click opens it externally. Modifier-click is handled above and
      // still means "reveal in Finder" either way, for consistency with every
      // other #wsfile= link.
      if (target.openMode === 'os') {
        void openFileExternally(target, fileName(target));
        return;
      }

      // Default: open the file in the dock at the cited lines (dedupes by path).
      void openCitedFile(target);
      return;
    }

    // A link written as a file path opens like a citation, a relative one
    // resolved against baseDir or the connected workspace.
    const pathTarget = parsePathHref(href);
    if (pathTarget) {
      e.preventDefault();
      if (modifier) void revealFile(pathTarget, baseDir);
      else void openCitedFile(pathTarget, baseDir);
      return;
    }

    // Anything else on the app's own address (`?q=1`) would replace the app.
    if (loadsInAppWindow(href)) e.preventDefault();
  };

  // Lazily add a discoverability tooltip on hover. Delegated (like the click
  // handler) so it survives streaming innerHTML swaps; setting `title` during
  // mouseover is early enough for the browser's hover-delay tooltip.
  const onOver = (e: MouseEvent) => {
    const anchor = (e.target as HTMLElement | null)?.closest('a');
    if (!anchor || anchor.title) return;
    const hint = chatLinkHint(anchor.getAttribute('href') || '');
    if (hint) anchor.title = hint;
  };

  container.addEventListener('click', onClick);
  container.addEventListener('mouseover', onOver);
  return () => {
    container.removeEventListener('click', onClick);
    container.removeEventListener('mouseover', onOver);
  };
}
