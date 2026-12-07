"""The workspace a file request was made for.

The editor, the file search and the Office viewers name a path relative to a
root. The server resolves it in the folder that is connected when the request
lands, which can be another folder than the one the client asked about: a
connect can land between the click and the read. So each of these requests
names its root (``root``), and the server serves it only from that same
connected folder. The root is a precondition, never a choice: a request can
not pick a folder that is not connected.
"""

import json
import os

from fastapi.responses import Response


def _error(message: str, status: int) -> Response:
    return Response(
        content=json.dumps({"error": message}), status_code=status, media_type="application/json"
    )


def refuse_other_root(ws: str | None, root: str | None) -> Response | None:
    """None when ``root`` is the connected workspace ``ws``, else the refusal.

    ``ws`` is the caller's one read of the connected workspace: the request
    is then served from that same snapshot. A refusal carries no file data.
    """
    if not ws:
        return _error("No workspace", 400)
    if not root:
        return _error("The request names no workspace root; nothing was read or written.", 428)
    if os.path.realpath(root) != os.path.realpath(ws):
        return _error(
            f"{root} is not the connected workspace any more; nothing was read or written.",
            409,
        )
    return None
