"""A file read, a save and a file search name the workspace they were made
for (``root``). The server serves them only from that same connected folder.
A request made for folder A that lands after B was connected gets a conflict
and no data: never B's bytes, B's file names, or a write into B."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.workspace import router as ws_router
from server.workspace.routes import browse, file_ops


@pytest.fixture
def folders(tmp_path, monkeypatch):
    a = tmp_path / "alpha"
    b = tmp_path / "beta"
    for root, word in ((a, "alpha"), (b, "beta")):
        (root / "docs").mkdir(parents=True)
        (root / "docs" / "plan.txt").write_text(f"{word} plan\n")
        (root / "docs" / f"{word}-only.txt").write_text(word)
        (root / "report.docx").write_bytes(f"PK {word} docx".encode())
        (root / "cells.xlsx").write_bytes(f"PK {word} xlsx".encode())
    connected = {"path": str(a)}
    monkeypatch.setattr(file_ops, "get_workspace_path", lambda: connected["path"])
    monkeypatch.setattr(browse, "get_workspace_path", lambda: connected["path"])
    return a, b, connected


def _client():
    app = FastAPI()
    app.include_router(ws_router)
    return TestClient(app)


def test_a_read_for_the_connected_root_is_served(folders):
    a, _b, _c = folders
    r = _client().get("/api/workspace/file", params={"path": "docs/plan.txt", "root": str(a)})
    assert r.status_code == 200
    assert r.json()["content"] == "alpha plan\n"


@pytest.mark.parametrize("name", ["docs/plan.txt", "report.docx", "cells.xlsx"])
@pytest.mark.parametrize("raw", [False, True])
def test_a_read_made_for_a_that_lands_while_b_is_connected_gets_no_data(folders, name, raw):
    a, b, connected = folders
    connected["path"] = str(b)
    r = _client().get("/api/workspace/file", params={"path": name, "root": str(a), "raw": raw})
    assert r.status_code == 409
    assert "beta" not in r.text
    assert set(r.json()) == {"error"}


def test_a_read_that_names_no_root_is_refused(folders):
    r = _client().get("/api/workspace/file", params={"path": "docs/plan.txt"})
    assert r.status_code == 428
    assert "alpha plan" not in r.text


def test_a_save_made_for_a_never_writes_into_b(folders):
    a, b, connected = folders
    connected["path"] = str(b)
    r = _client().post(
        "/api/workspace/write",
        json={"path": "docs/plan.txt", "content": "typed in alpha\n", "root": str(a)},
    )
    assert r.status_code == 409
    assert (b / "docs" / "plan.txt").read_text() == "beta plan\n"
    assert (a / "docs" / "plan.txt").read_text() == "alpha plan\n"


def test_a_save_that_names_no_root_writes_nothing(folders):
    a, _b, _c = folders
    r = _client().post("/api/workspace/write", json={"path": "docs/plan.txt", "content": "x"})
    assert r.status_code == 428
    assert (a / "docs" / "plan.txt").read_text() == "alpha plan\n"


def test_a_search_made_for_a_that_lands_while_b_is_connected_lists_nothing(folders):
    a, b, connected = folders
    ok = _client().get("/api/workspace/search-files", params={"q": "only", "root": str(a)})
    assert [hit["path"] for hit in ok.json()["results"]] == ["docs/alpha-only.txt"]

    connected["path"] = str(b)
    r = _client().get("/api/workspace/search-files", params={"q": "only", "root": str(a)})
    assert r.status_code == 409
    assert "beta" not in r.text
    assert "results" not in r.json()


def test_the_root_cannot_select_a_folder_that_is_not_connected(folders):
    """The root is a precondition only: naming A while nothing is connected
    reads nothing, even though A exists on disk."""
    a, _b, connected = folders
    connected["path"] = None
    r = _client().get("/api/workspace/file", params={"path": "docs/plan.txt", "root": str(a)})
    assert r.status_code == 400
    assert "alpha plan" not in r.text


def test_a_symlinked_spelling_of_the_connected_root_is_the_same_root(folders, tmp_path):
    a, _b, _c = folders
    link = tmp_path / "alpha-link"
    link.symlink_to(a)
    r = _client().get("/api/workspace/file", params={"path": "docs/plan.txt", "root": str(link)})
    assert r.status_code == 200
