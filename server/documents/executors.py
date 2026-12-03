"""The @register_executor implementation of InspectDocument."""

from server.documents.inspect import document_structure, resolve_source_path
from server.executors import register_executor


@register_executor("InspectDocument", read_only=True, concurrent_safe=True)
def _exec_inspect_document(tool_input, transcript, current_attachments):
    """Read-only structural map of an existing Office file. No approval:
    it opens the file, reports its skeleton, and changes nothing."""
    ok, resolved = resolve_source_path(tool_input.get("path", ""))
    if not ok:
        return resolved
    return document_structure(resolved)
