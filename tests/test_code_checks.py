"""The checks a chat turn can end with.

A turn that changed code files in a project ends with a ``code_checks_offer``
frame naming them, and ``POST /api/code-tools/check`` runs ruff and ESLint
outside the model, in the folder of the session that wrote them. Only
findings produce a report for the model; a clean run produces none. The
checks are always on: there is no switch.
"""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.code_tools import eslint, ruff, turn_checks
from server.infrastructure.feature_flags import get_flag_states


def _turn(*calls):
    """A turn's history: the prompt, then one assistant row with the calls."""
    return [
        {"role": "user", "content": "change the code"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": f"t{i}", "name": name, "input": given}
                for i, (name, given) in enumerate(calls)
            ],
        },
    ]


def test_there_is_no_switch():
    assert "code_checks" not in get_flag_states()


def test_the_offer_names_the_code_files_the_turn_wrote_in_a_project(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "a.py").write_text("x = 1\n")
    (folder / "b.ts").write_text("export const x = 1;\n")
    (folder / "notes.md").write_text("notes\n")
    # Saved outside the session's folder: into another project (it has a
    # .git), and into a folder that is in no project.
    other = tmp_path / "other"
    (other / ".git").mkdir(parents=True)
    in_other = other / "elsewhere.py"
    in_other.write_text("y = 2\n")
    loose = tmp_path / "loose" / "loose.py"
    loose.parent.mkdir()
    loose.write_text("z = 3\n")
    turn = _turn(
        ("Write.replace", {"path": "a.py"}),
        ("Edit", {"path": "a.py"}),
        ("Write.create", {"path": "b.ts"}),
        ("Write.replace", {"path": "notes.md"}),
        ("Write.replace", {"path": "gone.py"}),
        ("SaveFile", {"destination": str(in_other)}),
        ("SaveFile", {"destination": str(loose)}),
        ("Read", {"path": "unread.py"}),
    )
    frame = turn_checks.offer(turn, str(folder))
    written = [str((folder / "a.py").resolve()), str((folder / "b.ts").resolve())]
    assert frame == {"code_checks_offer": {"files": [*written, str(in_other.resolve())]}}


def test_a_session_with_no_folder_gets_the_offer_for_a_project_file(tmp_path):
    project = tmp_path / "app"
    project.mkdir()
    (project / "package.json").write_text("{}\n")
    js = project / "src" / "a.js"
    js.parent.mkdir()
    js.write_text("x\n")
    frame = turn_checks.offer(_turn(("SaveFile", {"destination": str(js)})), None)
    assert frame == {"code_checks_offer": {"files": [str(js.resolve())]}}


def test_a_file_in_the_apps_own_data_is_in_no_project(tmp_path, monkeypatch):
    data = tmp_path / "data"
    scratch = data / "sessions" / "s1" / "scratch"
    scratch.mkdir(parents=True)
    (data / "package.json").write_text("{}\n")
    monkeypatch.setenv("WHISPER_DATA_DIR", str(data))
    f = scratch / "a.py"
    f.write_text("x = 1\n")
    assert turn_checks.offer(_turn(("SaveFile", {"destination": str(f)})), None) is None


def test_a_turn_with_no_code_change_gets_no_offer(tmp_path):
    (tmp_path / "notes.md").write_text("notes\n")
    assert turn_checks.offer(_turn(("Write.replace", {"path": "notes.md"})), str(tmp_path)) is None
    # An earlier turn's write is not this turn's.
    (tmp_path / "a.py").write_text("x = 1\n")
    earlier = [*_turn(("Write.replace", {"path": "a.py"})), {"role": "user", "content": "thanks"}]
    assert turn_checks.offer(earlier, str(tmp_path)) is None


def test_only_findings_make_a_report_for_the_model(monkeypatch, tmp_path):
    py, ts, skipped = tmp_path / "a.py", tmp_path / "b.ts", tmp_path / "c.py"
    for f in (py, ts, skipped):
        f.write_text("x\n")
    answers = {
        "a.py": (2, "ruff: 2 issues in a.py:\n  a.py:1:1: F401 unused"),
        "c.py": (None, "ruff: c.py is excluded"),
    }
    monkeypatch.setattr(ruff, "check", lambda root, full, rel: answers[rel])
    monkeypatch.setattr(
        eslint, "check", lambda root, full, rel: (0, f"ESLint: no issues in {rel}.")
    )

    out = turn_checks.run(
        str(tmp_path), [str(py.resolve()), str(ts.resolve()), str(skipped.resolve())]
    )
    assert out["issues"] == 2
    assert [r["issues"] for r in out["results"]] == [2, 0, None]
    # The report carries the findings and nothing about the clean or the
    # unchecked file.
    assert "a.py:1:1: F401" in out["report"]
    assert "b.ts" not in out["report"] and "c.py" not in out["report"]

    monkeypatch.setattr(ruff, "check", lambda root, full, rel: (0, f"ruff: no issues in {rel}."))
    clean = turn_checks.run(str(tmp_path), [str(py.resolve())])
    assert clean["issues"] == 0 and clean["report"] == ""


def test_each_file_is_checked_in_its_own_project(monkeypatch, tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    (other / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    inside, outside = folder / "pkg" / "a.py", other / "lib" / "b.py"
    for f in (inside, outside):
        f.parent.mkdir()
        f.write_text("x\n")
    seen = []
    monkeypatch.setattr(
        ruff, "check", lambda root, full, rel: seen.append((root, rel)) or (0, "clean")
    )
    turn_checks.run(str(folder), [str(inside.resolve()), str(outside.resolve())])
    assert seen == [
        (str(folder.resolve()), "pkg/a.py"),
        (str(other.resolve()), "lib/b.py"),
    ]


def test_a_file_in_no_project_is_not_checked(monkeypatch, tmp_path):
    js = tmp_path / "loose.js"
    js.write_text("x\n")

    def ran(*a, **k):
        raise AssertionError("ESLint ran on a file in no project")

    monkeypatch.setattr(eslint, "check", ran)
    (result,) = turn_checks.run(None, [str(js.resolve())])["results"]
    assert result["issues"] is None and "in no project" in result["text"]


def _client():
    app = FastAPI()
    app.include_router(turn_checks.router)
    return TestClient(app)


def test_the_route_checks_in_the_folder_of_the_session_that_wrote_the_files(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "server.infrastructure.session_paths.session_folder",
        lambda sid: str(tmp_path) if sid == "s1" else None,
    )
    seen = []
    monkeypatch.setattr(
        turn_checks,
        "run",
        lambda folder, files: seen.append((folder, files))
        or {"results": [], "issues": 0, "report": ""},
    )
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")
    (tmp_path / "notes.md").write_text("n\n")
    named = [str(f), str(f), "a.py", str(tmp_path / "notes.md"), str(tmp_path / "gone.py"), 7]
    client = _client()
    client.post("/api/code-tools/check", json={"files": named, "session_id": "s1"})
    # A session with no folder (or none named) checks each file in its project.
    client.post("/api/code-tools/check", json={"files": [str(f)]})
    assert seen == [(str(tmp_path), [str(f.resolve())]), (None, [str(f.resolve())])]


def _run_chat_turn(monkeypatch, tmp_path, *, completion_gate):
    """One turn through the engine: a round that writes a.py, then the reply."""
    import asyncio

    from server import tool_executor
    from server.chat.engine import runner
    from server.chat.engine.events import RoundResult, Usage
    from server.chat.engine.policy import TurnPolicy
    from server.goals import GateDecision

    (tmp_path / "a.py").write_text("x = 1\n")
    write = {"type": "tool_use", "name": "Write.replace", "id": "w1", "input": {"path": "a.py"}}
    rounds = [
        RoundResult(stop_reason="tool_use", content=[write], usage=Usage()),
        RoundResult(
            stop_reason="end_turn", content=[{"type": "text", "text": "Done."}], usage=Usage()
        ),
    ]

    class Adapter:
        provider = "test"

        async def stream_round(self, *args):
            yield rounds.pop(0)

    async def wrote(name, tool_input, **kwargs):
        return "Wrote a.py", []

    async def gate_passes(ctx):
        yield GateDecision()

    monkeypatch.setattr(tool_executor, "route_tool", wrote)
    monkeypatch.setattr("server.goals.gate.run_gate_with_progress", gate_passes)

    async def run():
        ctx = runner.TurnContext(
            session_id="code-checks-turn",
            model_key="gpt6-luna",
            model_id="openai.gpt-6-luna",
            messages=[{"role": "user", "content": "change a.py"}],
            adapter=Adapter(),
            policy=TurnPolicy(max_rounds=4, completion_gate=completion_gate),
            loop=asyncio.get_running_loop(),
            executor=None,
            cost_source="chat",
            tool_exec_model_id="",
            ws_path=str(tmp_path),
            mode="bypassPermissions",
            tool_catalog=lambda: (
                [{"name": "Write.replace", "input_schema": {"type": "object"}}],
                None,
            ),
        )
        return [frame async for frame in runner.run_turn(ctx)]

    return asyncio.run(run())


def test_a_chat_turn_that_wrote_code_ends_with_the_offer(monkeypatch, tmp_path):
    frames = _run_chat_turn(monkeypatch, tmp_path, completion_gate=True)
    offers = [f for f in frames if "code_checks_offer" in f]
    assert len(offers) == 1
    assert str((tmp_path / "a.py").resolve()) in offers[0]
    assert frames.index(offers[0]) < frames.index("data: [DONE]\n\n")


def test_a_run_nobody_watches_gets_no_offer(monkeypatch, tmp_path):
    # Agents, scheduled runs and headless runs build their policy with the
    # completion gate off: there is nobody to answer the card.
    frames = _run_chat_turn(monkeypatch, tmp_path, completion_gate=False)
    assert not [f for f in frames if "code_checks_offer" in f]
