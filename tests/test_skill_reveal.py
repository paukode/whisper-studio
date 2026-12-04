"""The reveal route shows a skill in Finder: the folder of a folder skill, or
the file of a one-file skill. A name matches as a command does."""

import os
import subprocess

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.skills as skills_mod
import server.skills_routes  # noqa: F401  (registers the routes)


@pytest.fixture()
def reveal(tmp_path, monkeypatch):
    d = tmp_path / "skills"
    d.mkdir()
    (d / "tidy-notes.md").write_text("---\nname: tidy_notes\ndescription: d\n---\n\nbody\n")
    folder = d / "deep-check"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: deep-check\ndescription: d\n---\n\nbody\n")
    monkeypatch.setattr(skills_mod, "SKILLS_DIR", str(d))
    monkeypatch.setattr(skills_mod, "SKILLS_CONFIG_PATH", str(tmp_path / "skills_config.json"))
    monkeypatch.setattr(skills_mod, "SKILLS", skills_mod.load_skills())
    opened: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, *a, **k: opened.append(list(argv)))
    app = FastAPI()
    app.include_router(skills_mod.router)
    return TestClient(app), d, opened


def test_a_folder_skill_opens_its_folder(reveal):
    c, d, opened = reveal
    name = next(n for n, s in skills_mod.SKILLS.items() if s.get("skill_dir"))
    assert c.post(f"/api/skills/{name}/reveal").status_code == 200
    assert opened == [["open", os.path.realpath(d / "deep-check")]]


def test_a_one_file_skill_is_selected_in_the_skills_folder(reveal):
    c, d, opened = reveal
    # The command spelling with hyphens names the same skill.
    assert c.post("/api/skills/tidy-notes/reveal").status_code == 200
    assert opened == [["open", "-R", str(d / "tidy-notes.md")]]


def test_an_unknown_name_opens_nothing(reveal):
    c, _d, opened = reveal
    assert c.post("/api/skills/no-such-skill/reveal").status_code == 404
    assert opened == []
