"""The workspace walk of an index build.

The deletion pass of a build drops every indexed file the walk did not see,
except files under a folder the walk records as unreadable. So the walk must
record every folder it could not look into. ``os.walk`` does not: when the
``is_dir()`` check of an entry raises (a stale network mount on a file system
that gives no entry type), it treats the entry as a file and reports no
error, and every indexed file under that folder would be deleted. This walk
uses ``os.scandir`` directly and records that entry as unreadable.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator

from .config import (
    IMAGE_EXTENSIONS,
    MEDIA_EXTENSIONS,
    RICH_DOC_EXTENSIONS,
    SHEET_EXTENSIONS,
    TEXT_EXTENSIONS,
)

log = logging.getLogger("whisper-studio")

# Directories never worth indexing: VCS, deps, build output, caches.
# Dot directories are skipped separately (see iter_files), so none are listed here.
IGNORE_DIRS = {
    "node_modules",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "target",
    "models",
}

# Everything we know how to turn into text: plain text/code, spreadsheets
# (schema+sample), rich docs (MarkItDown + PDF OCR), images (OCR), and
# audio/video (local transcription).
INDEXABLE = (
    TEXT_EXTENSIONS | SHEET_EXTENSIONS | RICH_DOC_EXTENSIONS | IMAGE_EXTENSIONS | MEDIA_EXTENSIONS
)


class SourceUnreadable(RuntimeError):
    """The folder of an index cannot be listed (a volume that is not mounted,
    a folder that was removed, no permission). The build stops before it
    changes the index: a walk that cannot read proves nothing is gone."""


def iter_files(ws_root: str, unreadable: list[str]) -> Iterator[tuple[str, str]]:
    """Yield (abs_path, rel_path) for every indexable file under ws_root.

    A subfolder that cannot be listed, or an entry whose type cannot be
    read, goes into ``unreadable`` (its relative path) and the walk goes on.
    When the folder itself cannot be listed, or an error does not say where
    it happened, the walk raises :class:`SourceUnreadable`. Symlinked
    folders are not followed (as ``os.walk`` does by default)."""
    if not os.path.isdir(ws_root):
        raise SourceUnreadable(f"The folder is not there: {ws_root}. Its index is unchanged.")

    def _failed(err: OSError) -> None:
        where = os.path.abspath(err.filename) if isinstance(err.filename, str) else ""
        if not where or where == ws_root:
            raise SourceUnreadable(
                f"The folder cannot be read: {ws_root} ({err.strerror or err}). "
                "Its index is unchanged."
            ) from err
        log.warning("Index: cannot list %s (%s); its indexed files are kept", where, err.strerror)
        unreadable.append(os.path.relpath(where, ws_root))

    stack = [ws_root]
    while stack:
        top = stack.pop()
        try:
            with os.scandir(top) as it:
                entries = list(it)
        except OSError as err:
            _failed(err)
            continue
        subdirs: list[str] = []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
                is_link = is_dir and entry.is_symlink()
            except OSError as err:
                log.warning(
                    "Index: cannot read the type of %s (%s); its indexed files are kept",
                    entry.path,
                    err.strerror,
                )
                rel = os.path.relpath(entry.path, ws_root)
                unreadable.append(rel)
                # It may be a file: list it so the build keeps its index row
                # (a file whose stat fails is kept as seen).
                if os.path.splitext(entry.name)[1].lower() in INDEXABLE:
                    yield entry.path, rel
                continue
            if is_dir:
                name = entry.name
                if not is_link and name not in IGNORE_DIRS and not name.startswith("."):
                    subdirs.append(entry.path)
                continue
            if os.path.splitext(entry.name)[1].lower() in INDEXABLE:
                yield entry.path, os.path.relpath(entry.path, ws_root)
        # Pop order walks the subfolders in listing order, top-down.
        stack.extend(reversed(subdirs))
