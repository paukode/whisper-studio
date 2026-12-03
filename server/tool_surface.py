"""The tool surface: the tools a model sees, and the id of each call.

One namespace names a tool everywhere: in a request, an executor, an approval
card, a permission rule, a stream frame, the UI and the stored history.

- A tool with one job has one id, its own name: ``Read``, ``Bash``.
- A tool with several jobs has one id for each job, the name and the action:
  ``Cron.create``, ``Job.stop``. The jobs differ in what they may do (one
  reads, one writes, one asks the user), so each is defined, registered and
  approved under its own id. A model sees the jobs as ONE tool, ``Cron``, and
  names the job in an ``action`` argument.
- ``Browser`` has several jobs and one call runs a list of them in order:
  the model sends ``actions``, a list of steps, each with its own ``action``.
  Each step is one job with its own id (``Browser.click``), so it is
  defined, permitted and approved on its own. The call itself keeps the name
  of the tool: ``steps_of`` gives the id and the input of each step.
- ``Write``, ``Skill`` and ``Visual`` also have several jobs, but the input
  alone says which one runs, so the model sends no ``action``:
  ``Write.create`` or ``Write.replace``, ``Skill.run`` or ``Skill.list``,
  ``Visual.diagram`` or ``Visual.chart``.

Two directions:

- ``to_surface(definitions)`` turns the definitions (one for each id) into
  the catalog a request carries (server/chat/tool_pool.py): the ids of a
  merged tool become that one tool. Every other definition is sent as it is.
- ``resolve(name, input)`` gives the id of one call and the input of that
  job. server/tool_dispatch.py applies it at the entry of every tool batch
  and wherever tool calls are read from the conversation.

``mention(id)`` is how prose (a hint, an error, a description) names an id to
the model.

This module imports nothing from the app but server.tool_inputs.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from server.tool_inputs import ToolInputError

# ── merged tool kinds ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Actions:
    """A tool whose jobs the model names in an ``action`` argument.

    ``fixed`` holds arguments an action always sends to its job; the model
    does not see them."""

    name: str
    lead: str
    actions: tuple[str, ...]
    fixed: dict[str, dict] = field(default_factory=dict)

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(f"{self.name}.{action}" for action in self.actions)


@dataclass(frozen=True)
class Steps:
    """A tool whose call is a list of steps that run in order. A step names
    one job of the tool in ``action``. The ``shared`` arguments are given
    once for the whole call and go to every step. ``limit`` is the largest
    number of steps of one call."""

    name: str
    lead: str
    actions: tuple[str, ...]
    shared: tuple[str, ...]
    limit: int

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(f"{self.name}.{action}" for action in self.actions)


@dataclass(frozen=True)
class Routed:
    """A tool whose input alone says which of its jobs runs. ``route`` gives
    the action and the input of that job."""

    name: str
    description: str
    actions: tuple[str, ...]
    properties: Callable[[dict], dict]
    required: tuple[str, ...]
    route: Callable[[dict], tuple[str, dict]]

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(f"{self.name}.{action}" for action in self.actions)


def _first_sentence(text: str) -> str:
    text = re.sub(r"^\[[A-Za-z]+\]\s*", "", (text or "").strip())
    match = re.search(r"(?<=[.!?])\s", text)
    return (text[: match.start()] if match else text).strip()


def _props(tool: dict | None) -> dict:
    return copy.deepcopy(((tool or {}).get("input_schema") or {}).get("properties") or {})


# ── routed tools ─────────────────────────────────────────────────────────────


def _write_route(given: dict) -> tuple[str, dict]:
    """An existing file is replaced whole; anything else is a new file (which
    also takes a destination outside the workspace)."""
    import os

    if not given.get("destination_path"):
        raw = os.path.expanduser(str(given.get("path") or "").strip())
        if raw and not os.path.isabs(raw):
            from server.workspace.state import get_workspace_path

            ws = get_workspace_path()
            raw = os.path.join(ws, raw) if ws else ""
        if raw and os.path.isfile(raw):
            return "replace", {k: v for k, v in given.items() if k != "destination_path"}
    return "create", given


def _write_props(by_name: dict) -> dict:
    props = _props(by_name.get("Write.create")) or _props(by_name.get("Write.replace"))
    if "path" in props:
        props["path"]["description"] = (
            "Path of the file: relative to the connected workspace, or the absolute path "
            "of a scratch file."
        )
    if "content" in props:
        props["content"]["description"] = "The complete content of the file."
    return props


def _skill_route(given: dict) -> tuple[str, dict]:
    if str(given.get("skill_name") or "").strip():
        return "run", {"skill_name": given["skill_name"], "input": given.get("input", "")}
    return "list", {}


def _skill_props(by_name: dict) -> dict:
    props = _props(by_name.get("Skill.run"))
    if "skill_name" in props:
        props["skill_name"]["description"] = (
            "Name of the skill to run. Leave out to list the skills with their descriptions."
        )
    return props


def _visual_route(given: dict) -> tuple[str, dict]:
    has_svg, has_spec = "svg" in given, "spec" in given
    if has_svg == has_spec:
        raise ToolInputError(
            "Visual needs exactly one of `svg` (a hand-drawn diagram) or `spec` (a "
            "Vega-Lite chart of data)."
        )
    return ("diagram", given) if has_svg else ("chart", given)


def _visual_props(by_name: dict) -> dict:
    props = _props(by_name.get("Visual.chart"))
    props.update(_props(by_name.get("Visual.diagram")))
    if "title" in props:
        props["title"]["description"] = "Short title shown above the visual (sentence case)."
    return props


MERGED: tuple[Actions | Routed | Steps, ...] = (
    # Files and shell
    Routed(
        "Write",
        (
            "Write a whole file: a new file, or the complete new content of an existing "
            "one. To change part of an existing file use Edit, which sends only the "
            "changed text. Parent folders are created for you. The result is one line "
            "with the path, and you then know the file as you wrote it: do not read it "
            "again to check. May ask the user for approval, depending on the permission "
            "mode. With no workspace connected the file is made in this session's "
            "scratch folder, your working folder. Make a result file only for a file the "
            "user asked for (otherwise the content belongs in your reply); the helper "
            "files of the work go there too. When the user named a place outside the "
            "workspace, pass destination_path resolved from their own words ('in "
            "Downloads' -> '~/Downloads/notes.txt'); the user confirms that exact path on "
            "the approval card."
        ),
        ("create", "replace"),
        _write_props,
        ("path", "content"),
        _write_route,
    ),
    Actions(
        "Terminal",
        "The user's visible terminal panel and this chat's persistent interactive terminal.",
        ("run", "send", "close"),
        fixed={"run": {"mode": "visible"}},
    ),
    Actions(
        "Worktree",
        "An isolated git worktree branch for multi-file changes.",
        ("create", "diff", "merge"),
    ),
    # Discovery
    Routed(
        "Skill",
        (
            "Run one of the user's skills (a saved way to do a class of task), or list "
            "them. With `skill_name` it runs that skill on `input`; with no "
            "`skill_name` it lists every skill with its description."
        ),
        ("run", "list"),
        _skill_props,
        (),
        _skill_route,
    ),
    # Agents and work tracking
    Actions(
        "Team",
        "A named team of parallel agents for a task with several independent parts.",
        ("create", "delete"),
    ),
    Actions(
        "SendMessage",
        "Send a message to another agent of this session, or to another chat session.",
        ("agent", "session"),
    ),
    Actions(
        "Job",
        (
            "Background work: a shell command that kept running, a detached agent, or "
            "a workflow run (not the task list). In a chat a finished job reports back "
            "on its own, so do not poll it."
        ),
        ("output", "status", "wait", "stop"),
    ),
    Actions(
        "Workflow",
        "Deterministic multi-agent workflows written as a JS orchestration script.",
        ("run", "save", "list", "status", "wait", "delete"),
    ),
    Actions(
        "CI",
        "The GitHub Actions runs of a branch.",
        ("watch", "status", "autofix"),
    ),
    Actions(
        "Cron",
        "Scheduled jobs: a prompt that runs on a schedule or once at a set time.",
        ("create", "list", "update", "run", "delete"),
    ),
    # The user
    Actions(
        "Memory",
        "The memory store: notes kept across sessions, in a global and a project tier.",
        ("read", "write", "list", "delete"),
    ),
    Actions(
        "Config",
        "Whisper Studio's own settings.",
        ("get", "set"),
    ),
    # Visuals and deliverables
    Routed(
        "Visual",
        (
            "Show a picture inline in the chat, with buttons to download it as SVG or "
            "PNG and to copy it. Send `svg` for a hand-drawn diagram (architecture, "
            "flow, comparison, timeline, state machine, sequence) whenever an "
            "explanation lands better as a picture; prefer it over ASCII art. Send "
            "`spec` (Vega-Lite v6, data inline) to chart real data. Exactly one of the "
            "two. Colours and fonts come from the app theme."
        ),
        ("diagram", "chart"),
        _visual_props,
        ("title",),
        _visual_route,
    ),
    Actions(
        "Artifact",
        "A self-contained HTML deliverable shown as a card in the chat.",
        ("create", "build", "read", "edit"),
    ),
    # Search and the web
    Actions(
        "McpResources",
        "Resources that connected MCP servers publish.",
        ("list", "read"),
    ),
    # The live preview
    Actions(
        "Preview",
        "The dev server of a live preview session, shown in the Live pane.",
        ("start", "stop", "list", "logs"),
    ),
    Steps(
        "Browser",
        (
            "The page of a live preview session: drive it and read what it shows. One "
            "call runs the steps of `actions` in order and stops at the first step "
            "that fails; the result names that step and gives the result of each "
            "step that ran. Send the steps you can decide now in one call (navigate, "
            "fill, click, then snapshot or screenshot) and not one call for each. A "
            "step that needs the user's approval ends the call there."
        ),
        (
            "navigate",
            "click",
            "fill",
            "eval",
            "inspect",
            "screenshot",
            "snapshot",
            "console",
            "network",
            "resize",
        ),
        shared=("session_name",),
        limit=20,
    ),
)

_BY_NAME: dict[str, Actions | Routed | Steps] = {spec.name: spec for spec in MERGED}

# Every id of every merged tool.
MERGED_IDS: frozenset[str] = frozenset(i for spec in MERGED for i in spec.ids)

# Every action of every merged tool: words a prompt may use that are no tool.
ACTION_NAMES: frozenset[str] = frozenset(a for spec in MERGED for a in spec.actions)


# ── ids -> surface ───────────────────────────────────────────────────────────


def _merged_arguments(spec, by_name: dict, hidden) -> tuple[list[str], dict, list[str]]:
    """The actions of ``spec`` that ``by_name`` defines, the arguments of all
    of them as one set of properties, and one line for each action that says
    what it does and what it needs. ``hidden(action)`` gives the argument
    names the model does not send for that action."""
    present = {a: f"{spec.name}.{a}" for a in spec.actions if f"{spec.name}.{a}" in by_name}
    properties: dict = {}
    texts: dict[str, dict[str, str]] = {}
    for action, tool_id in present.items():
        for key, schema in _props(by_name[tool_id]).items():
            if key in hidden(action):
                continue
            if key == "action":
                raise ValueError(f"{tool_id} has its own `action` argument: it cannot be merged")
            texts.setdefault(key, {})[action] = str(schema.pop("description", "") or "").strip()
            properties.setdefault(key, schema)
    for key, by_action in texts.items():
        said = list(dict.fromkeys(t for t in by_action.values() if t))
        if len(said) > 1:
            # One argument, a different meaning for each action.
            text = " ".join(f"{a}: {t.rstrip('.')}." for a, t in by_action.items() if t)
        else:
            text = said[0] if said else ""
            if len(by_action) < len(present):
                text = f"{text} (action {', '.join(by_action)})".strip()
        if text:
            properties[key]["description"] = text
    needs = []
    for action, tool_id in present.items():
        required = [
            r
            for r in ((by_name[tool_id].get("input_schema") or {}).get("required") or [])
            if r not in hidden(action)
        ]
        about = _first_sentence(by_name[tool_id].get("description", ""))
        needs.append(f"{action}: {about}" + (f" Needs {', '.join(required)}." if required else ""))
    return list(present), properties, needs


def _actions_tool(spec: Actions, by_name: dict) -> dict:
    present, properties, needs = _merged_arguments(
        spec, by_name, lambda action: spec.fixed.get(action, {})
    )
    return {
        "name": spec.name,
        "description": f"{spec.lead} Actions. " + " ".join(needs),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": present,
                    "description": "What to do. Each action takes the arguments named for it.",
                },
                **properties,
            },
            "required": ["action"],
        },
    }


def _steps_tool(spec: Steps, by_name: dict) -> dict:
    present, properties, needs = _merged_arguments(spec, by_name, lambda action: spec.shared)
    shared = {}
    for tool_id in (f"{spec.name}.{a}" for a in present):
        for key, schema in _props(by_name[tool_id]).items():
            if key in spec.shared:
                shared.setdefault(key, schema)
    return {
        "name": spec.name,
        "description": f"{spec.lead} Actions. " + " ".join(needs),
        "input_schema": {
            "type": "object",
            "properties": {
                **shared,
                "actions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": spec.limit,
                    "description": (
                        f"The steps, in the order they run (at most {spec.limit}). One step "
                        "is a list of one."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": present,
                                "description": (
                                    "What the step does. Each action takes the arguments "
                                    "named for it."
                                ),
                            },
                            **properties,
                        },
                        "required": ["action"],
                    },
                },
            },
            "required": [*spec.shared, "actions"],
        },
    }


def _merged_tool(spec, by_name: dict) -> dict:
    if isinstance(spec, Actions):
        return _actions_tool(spec, by_name)
    if isinstance(spec, Steps):
        return _steps_tool(spec, by_name)
    return {
        "name": spec.name,
        "description": spec.description,
        "input_schema": {
            "type": "object",
            "properties": spec.properties(by_name),
            "required": list(spec.required),
        },
    }


def to_surface(definitions: list[dict]) -> list[dict]:
    """The catalog a model sees for ``definitions`` (one for each id), in the
    order given: the ids of a merged tool become that one tool, at the place
    of the first of them. Every other definition is sent as it is."""
    by_name = {t["name"]: t for t in definitions}
    tools: list[dict] = []
    taken: set[str] = set()
    for tool in definitions:
        name = name_of(tool["name"])
        if name in taken:
            continue
        taken.add(name)
        tools.append(_merged_tool(_BY_NAME[name], by_name) if name in _BY_NAME else tool)
    return tools


def name_of(tool_id: str) -> str:
    """The tool a model calls for ``tool_id``: the merged tool of one of its
    ids, and the id itself for everything else."""
    return tool_id.split(".", 1)[0] if tool_id in MERGED_IDS else tool_id


def surface_names(tool_ids) -> frozenset[str]:
    """The tools a model calls for ``tool_ids``."""
    return frozenset(name_of(tool_id) for tool_id in tool_ids)


# The id a merged tool is shown under while its input is still arriving: the
# action whose input is long enough to watch.
_START_ID = {"Artifact": "Artifact.create"}


def start_name(name: str) -> str:
    """The id a call is shown under when it starts, before its input has
    arrived. A routed tool shows its first job (Write shows as a new file
    until the input says otherwise). A tool with an ``action`` shows its own
    name, since the action is in the input, unless _START_ID names the id to
    show. The skill_input frame that follows always carries the id that
    runs."""
    spec = _BY_NAME.get(name)
    if isinstance(spec, Routed):
        return spec.ids[0]
    return _START_ID.get(name, name)


# ── call -> id ───────────────────────────────────────────────────────────────


def is_merged(name: str) -> bool:
    return name in _BY_NAME


def resolve(name: str, given) -> tuple[str, dict]:
    """The id of the call ``name(given)`` and the input of that job.

    A tool with one job is returned as it is. Raises ToolInputError when the
    call names no action of a merged tool, or the tool cannot tell which job
    the input is for."""
    spec = _BY_NAME.get(name)
    given = dict(given) if isinstance(given, dict) else {}
    if spec is None:
        return name, given
    if isinstance(spec, Routed):
        action, given = spec.route(given)
        return f"{name}.{action}", given
    if isinstance(spec, Steps):
        # The call is its steps: it keeps the name of the tool (steps_of).
        return name, given
    action = given.pop("action", None)
    if not isinstance(action, str) or action not in spec.actions:
        raise ToolInputError(
            f"{name} needs `action`: one of {', '.join(spec.actions)}."
            + (f" Got {action!r}." if action is not None else "")
        )
    return f"{name}.{action}", {**given, **spec.fixed.get(action, {})}


def is_steps(name: str) -> bool:
    """Whether a call of ``name`` is a list of steps."""
    return isinstance(_BY_NAME.get(name), Steps)


def steps_of(name: str, given) -> list[tuple[str, dict]]:
    """The id and the input of each step of the call ``name(given)``, in
    order. The shared arguments of the call are in the input of each step.
    Raises ToolInputError when the call is not a list of steps of ``name``."""
    spec = _BY_NAME.get(name)
    if not isinstance(spec, Steps):
        raise ToolInputError(f"{name} does not take a list of steps.")
    given = given if isinstance(given, dict) else {}
    steps = given.get("actions")
    if not isinstance(steps, list) or not steps:
        raise ToolInputError(
            f"{name} needs `actions`: a list of steps, each an object with `action`."
        )
    if len(steps) > spec.limit:
        raise ToolInputError(
            f"{name} runs at most {spec.limit} steps in one call. Got {len(steps)}: "
            "send the others in a second call."
        )
    shared = {k: given[k] for k in spec.shared if k in given}
    out: list[tuple[str, dict]] = []
    for number, step in enumerate(steps, start=1):
        action = step.get("action") if isinstance(step, dict) else None
        if not isinstance(action, str) or action not in spec.actions:
            raise ToolInputError(
                f"Step {number} of {name} needs `action`: one of {', '.join(spec.actions)}."
                + (f" Got {action!r}." if action is not None else "")
            )
        own = {k: v for k, v in step.items() if k != "action" and k not in spec.shared}
        out.append((f"{name}.{action}", {**own, **shared}))
    return out


def in_scope(name: str, permitted) -> bool:
    """Whether a run that may execute the ids ``permitted`` may call
    ``name``. A tool whose call is a list of steps is callable when one of
    its steps is; each step is checked again where it runs."""
    if name in permitted:
        return True
    spec = _BY_NAME.get(name)
    return isinstance(spec, Steps) and any(tool_id in permitted for tool_id in spec.ids)


def as_call(tool_id: str, given: dict) -> tuple[str, dict]:
    """The call a model makes for the job ``tool_id`` with ``given``: the
    reverse of ``resolve``."""
    if tool_id not in MERGED_IDS:
        return tool_id, given
    name, action = tool_id.split(".", 1)
    spec = _BY_NAME[name]
    if isinstance(spec, Routed):
        return name, given
    if isinstance(spec, Steps):
        step = {"action": action, **{k: v for k, v in given.items() if k not in spec.shared}}
        return name, {**{k: given[k] for k in spec.shared if k in given}, "actions": [step]}
    hidden = spec.fixed.get(action, {})
    return name, {"action": action, **{k: v for k, v in given.items() if k not in hidden}}


# ── prose ────────────────────────────────────────────────────────────────────


def mention(tool_id: str) -> str:
    """How prose names ``tool_id`` to a model."""
    if tool_id not in MERGED_IDS:
        return tool_id
    name, action = tool_id.split(".", 1)
    return f"{name} (action {action})" if isinstance(_BY_NAME[name], Actions | Steps) else name
