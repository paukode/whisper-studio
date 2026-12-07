"""server/extract/child.py: a document converts in a child process, and a
cancelled upload kills that process instead of converting for minutes."""

import asyncio
import os
import sys
import time

from server.extract import child


async def _never_gone() -> None:
    await asyncio.Event().wait()


def test_a_document_converts_in_the_child():
    text = asyncio.run(
        child.convert_in_child(b"# Notes\n\nThe sea is blue.\n", ".md", "notes.md", _never_gone())
    )

    assert "The sea is blue." in text


def test_a_cancelled_upload_kills_the_child(monkeypatch, tmp_path):
    pid_file = tmp_path / "pid"
    script = (
        f"import os, time; open({str(pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    )
    monkeypatch.setattr(child, "_worker_cmd", lambda *a: [sys.executable, "-c", script])

    async def gone_once_started() -> None:
        while not pid_file.exists():
            await asyncio.sleep(0.05)

    started = time.monotonic()
    result = asyncio.run(child.convert_in_child(b"%PDF", ".pdf", "big.pdf", gone_once_started()))

    assert result is None
    assert time.monotonic() - started < 10
    pid = int(pid_file.read_text())
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive


def test_a_child_that_fails_gives_the_error_marker(monkeypatch):
    monkeypatch.setattr(
        child, "_worker_cmd", lambda *a: [sys.executable, "-c", "import sys; sys.exit(3)"]
    )

    text = asyncio.run(child.convert_in_child(b"%PDF", ".pdf", "big.pdf", _never_gone()))

    assert text == "[Error extracting big.pdf: the conversion exited with code 3]"


def test_a_cancelled_conversion_leaves_no_copy_of_the_document(monkeypatch, tmp_path):
    """The converter reads the staged file itself: the worker makes no copy
    (a copy outside the parent's folder would outlive a killed child). The
    upload is cancelled while the converter has the file open: the staged
    file is gone when the call returns."""
    opened = tmp_path / "opened"
    # The real worker, with a converter that reports the file it was given
    # and then does nothing.
    script = f"""
import sys, time, types

class MarkItDown:
    def convert(self, path):
        with open(path, "rb") as doc:
            doc.read()
            with open({str(opened) + ".part"!r}, "w") as f:
                f.write(path)
            __import__("os").replace({str(opened) + ".part"!r}, {str(opened)!r})
            time.sleep(60)

stub = types.ModuleType("markitdown")
stub.MarkItDown = MarkItDown
sys.modules["markitdown"] = stub

from server.extract import worker

sys.exit(worker.main(sys.argv[1:]))
"""
    staged: list[str] = []

    def cmd(src: str, ext: str, filename: str, out: str) -> list[str]:
        staged.append(src)
        return [sys.executable, "-c", script, src, ext, filename, out]

    monkeypatch.setattr(child, "_worker_cmd", cmd)

    async def gone_once_opened() -> None:
        while not opened.exists():
            await asyncio.sleep(0.05)

    result = asyncio.run(
        child.convert_in_child(b"%PDF-1.7 invented", ".pdf", "scan.pdf", gone_once_opened())
    )

    assert result is None
    copy = opened.read_text()
    assert copy == staged[0]
    left = [p for p in (copy, staged[0]) if os.path.exists(p)]
    for p in left:  # do not leave it behind for the next run either
        os.unlink(p)
    assert left == []


def test_the_worker_converts_the_staged_file_without_a_copy(monkeypatch, tmp_path):
    import types

    import server.extract as extract
    from server.extract import worker

    def no_temp_files(*a, **k):
        raise AssertionError("the worker made a temporary copy")

    # Patch the name server.extract reads, not the tempfile module: a library
    # imported for the first time here would keep the stub after the test.
    monkeypatch.setattr(
        extract, "tempfile", types.SimpleNamespace(NamedTemporaryFile=no_temp_files)
    )
    src, out = tmp_path / "in.md", tmp_path / "out.txt"
    src.write_text("# Notes\n\nThe sea is blue.\n")

    assert worker.main([str(src), ".md", "notes.md", str(out)]) == 0
    assert "The sea is blue." in out.read_text()
