"""inspect_document: the structural read-out of an Office file.

These drive the real libraries (python-docx, openpyxl, python-pptx): the
report is only useful when its coordinates address the real file.
"""

import os

import pytest

from server.documents.executors import _exec_inspect_document
from server.documents.inspect import inspect_document


@pytest.fixture
def grid_docx(tmp_path):
    """A Word file shaped like the one that motivated this feature: a table
    whose cells are meant to be colored into a picture."""
    from docx import Document

    doc = Document()
    doc.add_heading("Grid", level=1)
    table = doc.add_table(rows=4, cols=4)
    table.style = "Table Grid"
    table.rows[0].cells[0].text = "corner"
    path = tmp_path / "grid.docx"
    doc.save(str(path))
    return str(path)


@pytest.fixture
def sales_xlsx(tmp_path):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Region", "Q1", "Q2"])
    ws.append(["North", 10, 12])
    ws.merge_cells("A1:C1")
    ws.freeze_panes = "A2"
    path = tmp_path / "sales.xlsx"
    wb.save(str(path))
    return str(path)


@pytest.fixture
def deck_pptx(tmp_path):
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Quarterly review"
    path = tmp_path / "deck.pptx"
    prs.save(str(path))
    return str(path)


def test_inspect_docx_reports_addressable_table_coordinates(grid_docx):
    report = inspect_document(grid_docx)
    assert "Tables: 1" in report
    assert "Table 0 — 4 rows x 4 cols" in report
    # The coordinates must be pasteable straight into a script.
    assert "doc.tables[0].rows[r].cells[c]" in report
    assert "Heading 1: Grid" in report
    assert "corner" in report


def test_inspect_xlsx_reports_ranges_merges_and_freeze(sales_xlsx):
    report = inspect_document(sales_xlsx)
    assert "Sheet 'Sales'" in report
    assert "frozen panes at A2" in report
    assert "A1:C1" in report
    assert "'Region'" in report


def test_inspect_pptx_reports_slide_size_and_shapes(deck_pptx):
    report = inspect_document(deck_pptx)
    assert "Slides: 1" in report
    assert "Slide 0" in report
    assert "Quarterly review" in report
    assert "prs.slides[0].shapes[j]" in report


def test_inspect_rejects_legacy_binary_formats(tmp_path):
    legacy = tmp_path / "old.doc"
    legacy.write_bytes(b"\xd0\xcf\x11\xe0")
    assert "not a .docx/.xlsx/.pptx" in inspect_document(str(legacy))


def test_inspect_missing_file_is_an_error_not_a_crash(tmp_path):
    assert inspect_document(str(tmp_path / "nope.docx")).startswith("Error:")


def test_inspect_corrupt_file_is_an_error_not_a_crash(tmp_path):
    broken = tmp_path / "broken.docx"
    broken.write_bytes(b"not a zip at all")
    assert inspect_document(str(broken)).startswith("Error reading")


def test_inspect_executor_resolves_workspace_relative(grid_docx, monkeypatch):
    monkeypatch.setattr(
        "server.workspace.state.get_workspace_path", lambda: os.path.dirname(grid_docx)
    )
    out = _exec_inspect_document({"path": "grid.docx"}, "", {})
    assert "Table 0 — 4 rows x 4 cols" in out


def test_inspect_executor_rejects_relative_path_without_workspace(monkeypatch):
    monkeypatch.setattr("server.workspace.state.get_workspace_path", lambda: None)
    out = _exec_inspect_document({"path": "grid.docx"}, "", {})
    assert "must be an absolute path" in out


def test_tool_is_registered_and_concurrent_safe():
    from server.documents.tools import DOCUMENT_TOOLS
    from server.executors import EXECUTORS, is_concurrent_safe

    assert [t["name"] for t in DOCUMENT_TOOLS] == ["inspect_document"]
    assert "inspect_document" in EXECUTORS
    assert is_concurrent_safe("inspect_document")
