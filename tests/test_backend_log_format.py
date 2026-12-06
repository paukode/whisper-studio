"""A line of the backend log starts with its time.

The lines of the ``whisper-studio`` logger in the Mac app's backend.log had
no time, so a field report could not order two events or measure the gap
between them (server/infrastructure/log_format.py).
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from datetime import datetime

from server.infrastructure.log_format import configure_logging


def _backend_line(monkeypatch, message: str, *args) -> str:
    """The line the backend writes for a ``whisper-studio`` log call."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    configure_logging()
    (handler,) = root.handlers
    record = logging.getLogger("whisper-studio").makeRecord(
        "whisper-studio", logging.INFO, __file__, 1, message, args, None
    )
    return handler.format(record)


def test_a_backend_log_line_starts_with_when_it_was_written(monkeypatch):
    before = datetime.now().replace(microsecond=0)
    line = _backend_line(monkeypatch, "Session %s reset", "chat-0001")
    after = datetime.now()

    stamp, rest = line.split(" INFO:", 1)
    written = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S.%f")
    assert before <= written <= after
    # The level, the logger and the message follow as before.
    assert rest == "whisper-studio:Session chat-0001 reset"


def test_two_lines_written_in_one_second_can_be_ordered(monkeypatch):
    line = _backend_line(monkeypatch, "round started")
    assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} ", line)


def test_the_running_backend_writes_its_lines_with_the_time():
    """The backend process itself (server/main.py), not only the format: a
    line its ``whisper-studio`` logger writes after start-up has the time."""
    probe = (
        "import logging, server.main; "
        "logging.getLogger('whisper-studio').info('probe line %s', 'chat-0001')"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=300, check=True
    )
    (line,) = [ln for ln in done.stderr.splitlines() if ln.endswith("probe line chat-0001")]
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} INFO:whisper-studio:probe line chat-0001",
        line,
    )
