"""Tool schema for inspect_document.

Pure data: no imports, no side effects. The implementation lives in
server/documents/executors.py. The docx, xlsx, pptx and pdf skills make and
edit documents with the Python tool; this read-only tool gives a script the
table, sheet and slide coordinates it needs to address.
"""

INSPECT_DOCUMENT_TOOL = {
    "name": "inspect_document",
    "description": (
        "[Workspace] Report the STRUCTURE of an existing .docx/.xlsx/.pptx: for Word, "
        "the page setup, heading outline, and every table with its index, row/column "
        "counts and a sample of cell text; for Excel, each sheet's used range, frozen "
        "panes, merged ranges and first rows; for PowerPoint, the slide size and each "
        "slide's shapes with names, types and positions. Coordinates are reported in "
        "the form the editing libraries use (doc.tables[i].rows[r].cells[c], "
        "wb['Sheet']['B2'], prs.slides[i].shapes[j]), so they can be used directly in "
        "a script of the docx, xlsx or pptx skill. Read-only and immediate: it never modifies the file "
        "and needs no approval. Call this before editing a document you have not "
        "already inspected, so you address the right table, cells, or shapes rather "
        "than guessing. This reports the skeleton, not the prose: to READ a document's "
        "content, use AnalyzeDocument or Read instead."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "The .docx/.xlsx/.pptx to inspect. Workspace-relative when a workspace is connected, otherwise an absolute path (~ allowed).",
            },
        },
        "required": ["path"],
    },
}

DOCUMENT_TOOLS: list[dict] = [INSPECT_DOCUMENT_TOOL]
