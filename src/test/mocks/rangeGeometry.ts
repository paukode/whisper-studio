/**
 * jsdom has no layout: Range has no client rects and the document no
 * elementFromPoint. ProseMirror (the composer's editor) asks for both when it
 * scrolls the caret into view or maps a point, so give empty answers.
 */
if (typeof Range.prototype.getClientRects !== 'function') {
  Range.prototype.getClientRects = () =>
    ({ length: 0, item: () => null, [Symbol.iterator]: [][Symbol.iterator] }) as unknown as DOMRectList;
}
if (typeof Range.prototype.getBoundingClientRect !== 'function') {
  Range.prototype.getBoundingClientRect = () => new DOMRect(0, 0, 0, 0);
}
if (typeof document.elementFromPoint !== 'function') {
  document.elementFromPoint = () => null;
}
