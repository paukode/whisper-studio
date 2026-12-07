"""One document conversion in a process of its own.

    python -m server.extract.worker SRC EXT FILENAME OUT

Converts the file at SRC in place with convert_document_path (no copy of the
document is made), and writes the text to OUT (atomically, so a killed run
leaves no half file). Run by server/extract/child.py, which kills the process
when the upload is cancelled. That parent owns SRC and OUT in a folder it
removes, and sets TMPDIR to that folder as a backstop for any temporary file
a converter library makes.
"""

import os
import sys

from server.extract import convert_document_path


def main(argv: list[str]) -> int:
    src, ext, filename, out = argv
    text = convert_document_path(src, ext, filename)
    part = out + ".part"
    with open(part, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(part, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
