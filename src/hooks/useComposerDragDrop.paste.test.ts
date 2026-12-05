/**
 * Files pasted into the composer: the editor hands the clipboard's files to
 * pasteFiles, which uploads them as chips. A paste with no files uploads
 * nothing (its text stays with the editor).
 */
import { describe, it, expect, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { useComposerDragDrop } from './useComposerDragDrop';

describe('useComposerDragDrop paste', () => {
  it('uploads nothing for a paste with no files', () => {
    const upload = vi.fn();
    const { result } = renderHook(() => useComposerDragDrop(upload));

    result.current.pasteFiles([]);

    expect(upload).not.toHaveBeenCalled();
  });

  it('uploads pasted files as chips', () => {
    const upload = vi.fn();
    const { result } = renderHook(() => useComposerDragDrop(upload));
    const file = new File(['x'], 'report.pdf', { type: 'application/pdf' });

    result.current.pasteFiles([file]);

    expect(upload).toHaveBeenCalledTimes(1);
    const [sent] = upload.mock.calls[0] as [File[]];
    expect(sent).toHaveLength(1);
    expect(sent[0].name).toBe('report.pdf');
  });

  it('stamps generically named clipboard images with a paste time', () => {
    const upload = vi.fn();
    const { result } = renderHook(() => useComposerDragDrop(upload));
    const screenshot = new File(['x'], 'image.png', { type: 'image/png' });

    result.current.pasteFiles([screenshot]);

    const [sent] = upload.mock.calls[0] as [File[]];
    expect(sent[0].name).toMatch(/^pasted-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}\.png$/);
    expect(sent[0].type).toBe('image/png');
  });

  it('gives multiple generic images in one paste distinct names', () => {
    const upload = vi.fn();
    const { result } = renderHook(() => useComposerDragDrop(upload));
    const a = new File(['a'], 'image.png', { type: 'image/png' });
    const b = new File(['b'], '', { type: 'image/jpeg' });

    result.current.pasteFiles([a, b]);

    const [sent] = upload.mock.calls[0] as [File[]];
    expect(sent[0].name).not.toBe(sent[1].name);
    expect(sent[1].name).toMatch(/\.jpeg$/);
  });
});
