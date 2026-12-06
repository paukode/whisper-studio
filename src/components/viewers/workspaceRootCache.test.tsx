import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useUIStore } from '@/stores/uiStore';
import { SpreadsheetViewer } from './SpreadsheetViewer';
import { WordViewer } from './WordViewer';

/**
 * A workspace tab names its document by a path relative to the connected
 * root, so two folders can hold a document of the same relative path. The
 * preview of one never stands in for the other: with one query client, the
 * folder connected now is fetched and shown.
 */

const text = (buf: ArrayBuffer) => new TextDecoder().decode(buf);

vi.mock('mammoth', () => ({
  convertToHtml: async ({ arrayBuffer }: { arrayBuffer: ArrayBuffer }) => ({
    value: `<p>${text(arrayBuffer)}</p>`,
  }),
}));

// One sheet with one cell that holds the bytes the viewer fetched.
vi.mock('exceljs', () => ({
  Workbook: class {
    worksheets: unknown[] = [];
    xlsx = {
      load: async (buf: ArrayBuffer) => {
        const row = { getCell: () => ({ value: text(buf) }) };
        this.worksheets = [
          {
            name: 'Sheet1',
            columnCount: 1,
            rowCount: 1,
            eachRow: (_opts: unknown, visit: (r: typeof row) => void) => visit(row),
          },
        ];
      },
    };
  },
}));

const ALPHA = '/projects/alpha';
const BETA = '/projects/beta';

/** The server reads the folder that is connected when the request lands. */
function serveConnectedFolder() {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async () => {
    const folder = useUIStore.getState().wsPath.split('/').pop();
    return new Response(new TextEncoder().encode(`document of ${folder}`), { status: 200 });
  });
}

beforeEach(() => {
  act(() => useUIStore.getState().setWsConnected(true, ALPHA));
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe.each([
  ['WordViewer', (key: string) => <WordViewer key={key} filePath="reports/summary.docx" />],
  ['SpreadsheetViewer', (key: string) => <SpreadsheetViewer key={key} filePath="reports/figures.xlsx" />],
])('%s in a workspace tab', (_name, viewer) => {
  it('shows the document of the folder connected now, not a cached one of the last folder', async () => {
    const fetchSpy = serveConnectedFolder();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(<QueryClientProvider client={client}>{viewer('a')}</QueryClientProvider>);
    expect(await screen.findByText('document of alpha')).toBeTruthy();

    // The folder changes and the tab of the same relative path opens again.
    act(() => useUIStore.getState().setWsConnected(true, BETA));
    rerender(<QueryClientProvider client={client}>{viewer('b')}</QueryClientProvider>);

    expect(await screen.findByText('document of beta')).toBeTruthy();
    expect(screen.queryByText('document of alpha')).toBeNull();
    expect(fetchSpy).toHaveBeenCalledTimes(2);
  });

  it('keeps one cache entry for one document of one folder', async () => {
    const fetchSpy = serveConnectedFolder();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { rerender } = render(<QueryClientProvider client={client}>{viewer('a')}</QueryClientProvider>);
    expect(await screen.findByText('document of alpha')).toBeTruthy();

    rerender(<QueryClientProvider client={client}>{viewer('b')}</QueryClientProvider>);

    expect(await screen.findByText('document of alpha')).toBeTruthy();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
  });
});
