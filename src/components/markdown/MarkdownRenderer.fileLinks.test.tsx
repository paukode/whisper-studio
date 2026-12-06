/**
 * A link a model writes as a file path opens the file in the side panel and
 * never loads a page in the app window.
 *
 * The bug: a reply table linked [general-purpose.md](agent-prompts/general-purpose.md).
 * No handler took the click, so the web view resolved the href against the
 * app's own address and showed the backend's {"detail":"Not Found"} in place
 * of the app. These tests click real rendered anchors, the way a user does.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, waitFor } from '@testing-library/react';
import { MarkdownRenderer } from './MarkdownRenderer';
import { MarkdownPreview } from '@/components/viewers/MarkdownPreview';
import { useDockStore } from '@/stores/dockStore';
import { useUIStore } from '@/stores/uiStore';
import { get, post } from '@/api/client';

vi.mock('@/api/client', () => ({
  get: vi.fn(),
  post: vi.fn(() => Promise.resolve({ revealed: true })),
}));

const WS = '/Users/me/repo';

function connectWorkspace(path: string | null) {
  vi.mocked(get).mockImplementation((url: string) =>
    url === '/api/workspace/status'
      ? Promise.resolve(path ? { connected: true, path } : { connected: false })
      : Promise.reject(new Error(`unexpected GET ${url}`)),
  );
}

function filePanels() {
  return useDockStore
    .getState()
    .panels.filter((p) => p.kind === 'file')
    .map((p) => ({ title: p.title, ...p.meta }));
}

/** Click the first anchor; true when the click's default action (loading the
 *  href in the app window) was stopped. A document listener reads that, then
 *  stops the default itself, since jsdom cannot navigate. */
function click(container: HTMLElement, init: MouseEventInit = {}): boolean {
  const anchor = container.querySelector('a');
  if (!anchor) throw new Error('no anchor rendered');
  let stopped = false;
  const record = (e: Event) => {
    stopped = e.defaultPrevented;
    e.preventDefault();
  };
  document.addEventListener('click', record, { once: true });
  fireEvent.click(anchor, init);
  return stopped;
}

beforeEach(() => {
  vi.clearAllMocks();
  useDockStore.setState({ panels: [], sizes: [], open: false });
  useUIStore.setState({ toasts: [] });
  connectWorkspace(WS);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe('file path links in chat', () => {
  it('opens the model link from the bug in the side panel', async () => {
    const { container } = render(
      <MarkdownRenderer content="| File |\n|---|\n| [general-purpose.md](agent-prompts/general-purpose.md) |" />,
    );
    expect(click(container)).toBe(true);
    await waitFor(() =>
      expect(filePanels()).toEqual([
        expect.objectContaining({
          title: 'general-purpose.md',
          path: `${WS}/agent-prompts/general-purpose.md`,
        }),
      ]),
    );
  });

  it('opens an absolute link at its lines, with dot segments resolved', async () => {
    const { container } = render(
      <MarkdownRenderer content={`[gate](${WS}/server/./goals/../goals/gate.py#L40-L44)`} />,
    );
    expect(click(container)).toBe(true);
    await waitFor(() =>
      expect(filePanels()).toEqual([
        expect.objectContaining({ path: `${WS}/server/goals/gate.py`, startLine: 40, endLine: 44 }),
      ]),
    );
  });

  it('reveals the file in Finder on Cmd-click', async () => {
    const { container } = render(<MarkdownRenderer content="[plan](docs/plan.md)" />);
    expect(click(container, { metaKey: true })).toBe(true);
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith('/api/workspace/reveal', { path: `${WS}/docs/plan.md` }),
    );
    expect(filePanels()).toEqual([]);
  });

  it('shows an error and stays put when no workspace is connected', async () => {
    connectWorkspace(null);
    const { container } = render(<MarkdownRenderer content="[plan](docs/plan.md)" />);
    expect(click(container)).toBe(true);
    await waitFor(() =>
      expect(useUIStore.getState().toasts.map((t) => t.message)).toEqual([
        "Couldn't open plan.md: no workspace is connected.",
      ]),
    );
    expect(filePanels()).toEqual([]);
  });

  it('gives the link a hover hint', () => {
    const { container } = render(<MarkdownRenderer content="[plan](docs/plan.md)" />);
    const anchor = container.querySelector('a')!;
    fireEvent.mouseOver(anchor);
    expect(anchor.title).toBe('Click to open in the side panel. Cmd-click to reveal in Finder.');
  });
});

describe('other links never load a page in the app window', () => {
  it('stops an href that is only a query', () => {
    const { container } = render(<MarkdownRenderer content="[again](?session=1)" />);
    expect(click(container)).toBe(true);
    expect(filePanels()).toEqual([]);
  });

  it('opens a scheme-relative localhost link in the Live pane', () => {
    const { container } = render(<MarkdownRenderer content="[app](//localhost:5199/x)" />);
    expect(click(container)).toBe(true);
    expect(useDockStore.getState().liveNavUrl).toBe(`${window.location.protocol}//localhost:5199/x`);
  });

  it('opens a localhost link in a browser tab on Cmd-click', () => {
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    const { container } = render(<MarkdownRenderer content="[app](http://localhost:5199/)" />);
    expect(click(container, { metaKey: true })).toBe(true);
    expect(open).toHaveBeenCalledWith('http://localhost:5199/', '_blank', 'noopener');
  });

  it('leaves web links and in-page anchors to the browser', () => {
    const web = render(<MarkdownRenderer content="[site](https://example.com/a.md)" />);
    expect(click(web.container)).toBe(false);
    const anchor = render(<MarkdownRenderer content='<a href="#intro">intro</a>' />);
    expect(click(anchor.container)).toBe(false);
  });
});

describe('links inside a markdown file in the side panel', () => {
  it('opens a relative link against the file folder', async () => {
    const { container } = render(
      <MarkdownPreview filePath={`${WS}/docs/guide.md`} content="See [setup](../setup.md:3)." />,
    );
    expect(click(container)).toBe(true);
    await waitFor(() =>
      expect(filePanels()).toEqual([
        expect.objectContaining({ path: `${WS}/setup.md`, startLine: 3, endLine: 3 }),
      ]),
    );
    expect(get).not.toHaveBeenCalled();
  });

  it('resolves a workspace tab path against the workspace', async () => {
    const { container } = render(
      <MarkdownPreview filePath="docs/guide.md" content="See [faq](faq.md)." />,
    );
    expect(click(container)).toBe(true);
    await waitFor(() =>
      expect(filePanels()).toEqual([expect.objectContaining({ path: `${WS}/docs/faq.md` })]),
    );
  });
});
