"""PDF extraction: MarkItDown's text layer first, OCR fallback for scans.

MarkItDown (pdfplumber to pdfminer.six) only reads an embedded text layer, so a
scanned/image-only PDF comes back empty. When that happens we rasterize the
pages with pypdfium2 (BSD/Apache, license-clean) and OCR them.
"""

# A born-digital PDF yields plenty of text; a scanned one yields ~nothing.
_SCANNED_TEXT_THRESHOLD = 100  # non-whitespace chars
_MAX_OCR_PAGES = 30  # bound OCR work so uploads stay responsive
_RENDER_SCALE = 2.0  # ~144 DPI: good OCR accuracy vs speed


def extract_pdf(content: bytes, markitdown_text: str) -> str:
    """Return ``markitdown_text`` when it's substantive, otherwise OCR the pages.

    Name omitted pages when known. If the cloud reply was cut short, report
    which pages were sent, not which of them made it into the transcription."""
    stripped = "".join((markitdown_text or "").split())
    if len(stripped) >= _SCANNED_TEXT_THRESHOLD:
        return markitdown_text

    images, total = _render_pages(content)
    if not images:
        return markitdown_text or "[No content extracted]"

    from server.extract.ocr import ocr_pages

    result = ocr_pages(images)
    if result.pages_covered is None:
        sent = result.pages_sent
        batch = "the page" if total == 1 else f"the first {sent} of {total} pages"
        note = f"{result.warning} We sent {batch} to the reader; page coverage is unverified."
        if sent < total:
            rest = f"Page {total} was" if sent + 1 == total else f"Pages {sent + 1} to {total} were"
            note += f" {rest} not sent."
        return "\n\n".join(filter(None, (result.text, f"[{note}]")))
    return (result.text or "[No text recognized]") + _unread_note(result.pages_covered, total)


def _unread_note(read: int, total: int) -> str:
    """The line that names the pages after page ``read`` of a ``total``-page
    document, '' when the text covers every page."""
    if read >= total:
        return ""
    first = read + 1
    left = f"page {total} is" if first == total else f"pages {first} to {total} are"
    if read <= 0:
        return f"\n\n[OCR read none of the {total} pages: {left} not in this text.]"
    return f"\n\n[OCR read the first {read} of {total} pages: {left} not in this text.]"


def _render_pages(content: bytes):
    """Rasterize up to _MAX_OCR_PAGES pages: ``(images, pages in the
    document)``. A corrupt or unsupported PDF raises, so the caller reports
    the error instead of "no content"."""
    import pypdfium2 as pdfium

    images = []
    pdf = pdfium.PdfDocument(content)
    try:
        total = len(pdf)
        for i in range(min(total, _MAX_OCR_PAGES)):
            bitmap = pdf[i].render(scale=_RENDER_SCALE)
            images.append(bitmap.to_pil())
    finally:
        pdf.close()
    return images, total
