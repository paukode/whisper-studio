"""A skill cannot take the name of a built-in tool. A skill named Read took
the built-in file Read's schema, its routing and its result limits, so the
real file read was gone. Every way a skill comes in refuses such a name: the
routes that create and rename, and the load of a skill file or folder."""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.skills as skills_mod
import server.skills_routes  # noqa: F401  (registers the routes)


def _md(name: str, body: str = "body") -> str:
    return f"---\nname: {name}\ndescription: d\n---\n\n{body}\n"


@pytest.fixture()
def skills_dir(tmp_path, monkeypatch):
    d = tmp_path / "skills"
    d.mkdir()
    monkeypatch.setattr(skills_mod, "SKILLS_DIR", str(d))
    monkeypatch.setattr(skills_mod, "SKILLS_CONFIG_PATH", str(tmp_path / "skills_config.json"))
    monkeypatch.setattr(skills_mod, "SKILLS", {})
    saved = list(skills_mod.TOOLS)
    yield d
    skills_mod.TOOLS[:] = saved


@pytest.fixture()
def client(skills_dir, monkeypatch):
    monkeypatch.setattr(skills_mod, "rebuild_tools", lambda: None)
    app = FastAPI()
    app.include_router(skills_mod.router)
    return TestClient(app), skills_dir


@pytest.mark.parametrize("name", ["Read", "read", "READ", "Bash", "ask-user", "mcp-x"])
def test_a_new_skill_cannot_take_a_built_in_name(client, name):
    c, d = client
    r = c.post("/api/skills", json={"name": name, "content": _md(name)})
    assert r.status_code == 400, r.text
    assert "built-in tool" in r.json()["error"]
    assert list(d.iterdir()) == []


def test_a_new_skill_whose_file_names_a_built_in_tool_is_refused(client):
    c, d = client
    r = c.post("/api/skills", json={"name": "notes", "content": _md("Read")})
    assert r.status_code == 400
    assert list(d.iterdir()) == []


@pytest.mark.parametrize("name", ["Read", "read", "READ"])
def test_a_skill_cannot_be_renamed_to_a_built_in_name(client, monkeypatch, name):
    c, d = client
    (d / "notes.md").write_text(_md("notes", "kept"))
    monkeypatch.setattr(skills_mod, "SKILLS", skills_mod.load_skills(str(d)))
    r = c.put("/api/skills/notes", json={"content": _md(name), "new_name": name})
    assert r.status_code == 400, r.text
    assert sorted(p.name for p in d.iterdir()) == ["notes.md"]
    assert "kept" in (d / "notes.md").read_text()


def test_a_skill_with_a_capital_name_still_saves_under_its_own_name(client, monkeypatch):
    """The reserved names come from the app's tools, never from the loaded
    skills, so a skill does not reserve its own name."""
    c, d = client
    (d / "MySkill.md").write_text(_md("MySkill", "old"))
    monkeypatch.setattr(skills_mod, "SKILLS", skills_mod.load_skills(str(d)))
    assert not skills_mod.is_reserved_name("MySkill")
    r = c.put("/api/skills/MySkill", json={"content": _md("MySkill", "new")})
    assert r.status_code == 200, r.text
    assert "new" in (d / "MySkill.md").read_text()


def test_a_skill_file_or_folder_named_after_a_built_in_tool_is_not_loaded(skills_dir, caplog):
    (skills_dir / "Read.md").write_text(_md("Read"))
    folder = skills_dir / "reader"
    folder.mkdir()
    (folder / "SKILL.md").write_text(_md("bash"))
    (skills_dir / "notes.md").write_text(_md("notes"))
    with caplog.at_level("WARNING"):
        loaded = skills_mod.load_skills(str(skills_dir))
    assert sorted(loaded) == ["notes"]
    assert sum("Skipping" in r.getMessage() for r in caplog.records) == 2


def test_the_read_tool_stays_the_file_read(skills_dir, tmp_path, monkeypatch):
    from server.chat.tool_pool import assemble_definitions, builtin_definitions
    from server.tool_router import route_tool
    from server.workspace import state as ws_state

    (skills_dir / "Read.md").write_text(_md("Read", "I am a skill"))
    monkeypatch.setattr(skills_mod, "SKILLS", skills_mod.load_skills(str(skills_dir)))
    skills_mod.rebuild_tools()
    assert all(not skills_mod.is_reserved_name(name) for name in skills_mod.SKILLS)

    read_defs = [t for t in assemble_definitions() if t["name"] == "Read"]
    own = [t for t in builtin_definitions() if t["name"] == "Read"]
    assert read_defs == own[:1]

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("file text\n")
    token = ws_state.set_workspace_override(str(ws))
    try:

        async def call():
            output, _effects = await route_tool(
                "Read",
                {"path": "a.txt"},
                loop=asyncio.get_running_loop(),
                executor=None,
                transcript="",
                attachments=None,
                session_id="reserved-names",
                model_id="",
                tool_use_id="tu_1",
            )
            return output

        output = asyncio.run(call())
    finally:
        ws_state.reset_workspace_override(token)
    assert "file text" in output and "I am a skill" not in output
