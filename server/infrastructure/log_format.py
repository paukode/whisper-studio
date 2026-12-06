"""The format of the backend's log lines.

The Mac app keeps the backend's output in ``backend.log``, and a line there
had no time: ``INFO:whisper-studio:Session ... reset``. A field report could
not say when a turn started, how long a round took, or which of two lines
came first after a restart. So every line the app's loggers write starts
with its local date and time, to the millisecond.

server/main.py calls ``configure_logging`` once, at import, before any
module logs.
"""

from __future__ import annotations

import logging

LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)s:%(name)s:%(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def configure_logging() -> None:
    """Send INFO and above of every logger to stderr, each line with its
    time. Does nothing when the root logger already has a handler."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, datefmt=DATE_FORMAT)
