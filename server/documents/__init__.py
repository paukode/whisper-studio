"""The inspect_document tool: a structural read-out of an Office file.

    tools      the tool schema (DOCUMENT_TOOLS)
    executors  the @register_executor handler
    inspect    the read-out itself, and the resolution of the path to read

The docx, xlsx, pptx and pdf skills make and edit documents with the Python
tool. server/main.py imports `server.documents.executors` at boot (in
_EXECUTOR_MODULES) so the @register_executor decorator fires; that import is
this package's only required side effect.
"""
