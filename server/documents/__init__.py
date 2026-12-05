"""InspectDocument: the structure of an existing Word, Excel or PowerPoint file.

    tools      the tool schema (DOCUMENT_TOOLS)
    executors  the @register_executor implementation
    inspect    the structural read-out

The model makes and edits Office and PDF files with Python (the user's docx,
xlsx, pptx and pdf skills). server/main.py imports
`server.documents.executors` at boot (in _EXECUTOR_MODULES) so the
@register_executor decorator runs.
"""
