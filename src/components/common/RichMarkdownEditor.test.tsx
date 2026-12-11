import { describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { RichMarkdownEditor } from './RichMarkdownEditor';

const TABLE = ['| Host | Port |', '| --- | --- |', '| api | 8000 |', '| web | 5173 |'].join('\n');

function renderEditor(initial: string, onSave = vi.fn().mockResolvedValue(undefined)) {
  render(<RichMarkdownEditor initial={initial} ariaLabel="Body" onSave={onSave} requestClose={vi.fn()} />);
  return onSave;
}

describe('RichMarkdownEditor tables', () => {
  it('shows a markdown table as a table and saves it back as a markdown table', async () => {
    const onSave = renderEditor(`Ports:\n\n${TABLE}`);
    const table = await screen.findByRole('table');
    expect(table).toHaveTextContent('api');
    expect(table).toHaveTextContent('5173');
    // A change elsewhere, then Save: the table must still be in the file.
    fireEvent.click(screen.getByRole('button', { name: 'Bold' }));
    const prose = screen.getByLabelText('Body');
    prose.focus();
    fireEvent.click(screen.getByRole('button', { name: 'Table' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    const saved = onSave.mock.calls[0][0] as string;
    expect(saved).toMatch(/\|\s*Host\s*\|\s*Port\s*\|/);
    expect(saved).toMatch(/\|\s*api\s*\|\s*8000\s*\|/);
    expect(saved).toMatch(/\|\s*web\s*\|\s*5173\s*\|/);
  });

  it('shows the row and column buttons only inside a table', async () => {
    renderEditor('Just text.');
    await screen.findByLabelText('Body');
    expect(screen.queryByRole('button', { name: 'Add row below' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Table' }));
    expect(await screen.findByRole('button', { name: 'Add row below' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Delete table' })).toBeInTheDocument();
  });
});

describe('tidyMarkdown', () => {
  it('keeps one blank line between blocks and none at the end', async () => {
    const { tidyMarkdown } = await import('./RichMarkdownEditor');
    expect(tidyMarkdown('# A\n\n\n\n| a |\n| - |\n\n\n')).toBe('# A\n\n| a |\n| - |');
  });

  it('leaves blank lines inside a code block alone', async () => {
    const { tidyMarkdown } = await import('./RichMarkdownEditor');
    const code = '```\nx = 1\n\n\ny = 2\n```';
    expect(tidyMarkdown(`Text\n\n\n${code}\n\n`)).toBe(`Text\n\n${code}`);
  });

  it('is stable for a table across a reload', async () => {
    const { tidyMarkdown } = await import('./RichMarkdownEditor');
    const { Editor } = await import('@tiptap/core');
    const { default: StarterKit } = await import('@tiptap/starter-kit');
    const { Markdown } = await import('@tiptap/markdown');
    const { Table, TableCell, TableHeader, TableRow } = await import('@tiptap/extension-table');
    const md = 'Ports:\n\n| Service | Port |\n| --- | --- |\n| api | `8000` |\n';
    const e = new Editor({ extensions: [StarterKit, Markdown, Table, TableRow, TableHeader, TableCell], content: md, contentType: 'markdown' });
    const first = tidyMarkdown(e.getMarkdown());
    e.commands.setContent(first, { contentType: 'markdown' });
    expect(tidyMarkdown(e.getMarkdown())).toBe(first);
    e.destroy();
  });
});
