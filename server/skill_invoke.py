"""How a skill runs when it is called, and who may call it.

A skill is a saved procedure: the text of its file (SKILL.md, or a flat .md
file), maybe with scripts (server/skills.py loads them). The model calls one
with Skill (``skill_name``), or by its own name once ToolSearch found it. A
``/name`` message from the user asks the model to call it in that turn
(server/chat/routes.py, ``force_skill``). Every call runs through ``run``:

- Inline, the default: the skill's text, with the request, is the tool
  result, so the procedure enters this conversation. No agent starts. The
  result is a skills.ModelPrompt, which the size cap never cuts.
- ``context: fork``: the skill runs in an agent of its ``agent:`` type
  (general when none), started as the Agent tool starts one, with the
  skill's text as the brief. The tool result is the agent's report, a plain
  text that gets the size cap of every other result.

Who may call a skill is decided here, at execution. The tools array does not
change:

- ``disable-model-invocation: true``: the skill runs only when the user asked
  for it with ``/name`` in this turn. Every other call is refused. The skill
  listing, ToolSearch and Skill's list leave it out.
- ``user-invocable: false``: the ``/`` menu leaves it out, and a turn that
  asks for it with ``/name`` is refused (``user_refusal``). The model can
  call it.

``allowed-tools`` works as in Claude Code: it restricts nothing, and the
tools it names need no approval card for the rest of the turn that ran the
skill inline (server/tool_approvals.py reads ``allows``). The hard floors,
the app's own grant and config files, the credential stores, the first
script of a skill and a session's "No for all" still decide first.

An agent file can name skills (``skills:``) that load into the first message
of the agent (``preload_text``).
"""

from __future__ import annotations

import contextvars
import fnmatch
import re
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

# ── The turn a skill runs in ─────────────────────────────────────────────────


@dataclass(frozen=True)
class SkillTurn:
    """What a skill call needs to know of its turn: the turn scope that keys
    the grants (TurnContext.turn_scope_id, else the session id) and the skill
    the user asked for with ``/name`` in this turn, if any."""

    scope_id: str
    user_skill: str | None = None


# Set for each tool batch by server/chat/engine/tool_rounds.py.
skill_turn: contextvars.ContextVar[SkillTurn | None] = contextvars.ContextVar(
    "skill_turn", default=None
)


# ── Finding a skill ──────────────────────────────────────────────────────────


def find(name: str) -> dict | None:
    """The loaded skill named ``name``: case and '-' versus '_' do not count."""
    from server import skills

    if name in skills.SKILLS:
        return skills.SKILLS[name]
    key = skills.skill_name_key(name)
    for real, skill in skills.SKILLS.items():
        if skills.skill_name_key(real) == key:
            return skill
    return None


def _disabled(name: str) -> bool:
    from server import skills

    return name in set(skills.load_skills_config().get("disabled", []))


def _command(name: str) -> str:
    return "/" + name.replace("_", "-")


def _asked_by_user(name: str) -> bool:
    from server import skills

    turn = skill_turn.get()
    return bool(
        turn
        and turn.user_skill
        and skills.skill_name_key(turn.user_skill) == skills.skill_name_key(name)
    )


def model_invocable(skill: dict) -> bool:
    return bool(skill.get("model_invocable", True))


def hidden_from_model(name: str) -> bool:
    """True for a user-only skill that the user did not ask for in this
    turn: ToolSearch does not show it."""
    skill = find(name)
    return bool(skill) and not model_invocable(skill) and not _asked_by_user(skill["name"])


def runs_in_agent(name: str) -> bool:
    """True for a loaded skill with context: fork (the caller waits on the
    agent it starts, server/agents/tool_access.py WAITS_ON_AGENTS)."""
    from server import skills

    skill = skills.SKILLS.get(name)
    return bool(skill and skill.get("fork"))


def user_refusal(name: str) -> str | None:
    """Why a ``/name`` request cannot run the skill ``name``, or None."""
    skill = find(name)
    if skill is not None and not skill.get("user_invocable", True):
        return (
            f"The skill {skill['name']} does not run from {_command(skill['name'])}: its file "
            "sets user-invocable: false. The assistant uses it when a task needs it."
        )
    return None


# ── Grants from allowed-tools ────────────────────────────────────────────────


@dataclass(frozen=True)
class Grant:
    """One entry of a skill's allowed-tools: a tool, as a model calls it
    (``Bash``, ``Write``) or by its id (``Terminal.run``), and what is in
    the parentheses, if anything."""

    skill: str
    tool: str
    spec: str | None


_GRANT_RE = re.compile(r"\s*([A-Za-z][\w.]*)\s*(?:\((.*)\))?\s*")
# A command that chains or redirects is never matched by a command grant:
# ``git status; rm -rf ~`` starts with ``git status``.
_SHELL_JOINS = (";", "&", "|", "`", "$(", ">", "<", "\n")

_GRANTS: dict[str, list[Grant]] = {}
_GRANTS_LOCK = threading.Lock()


def parse_grant(skill: str, text: str) -> Grant | None:
    match = _GRANT_RE.fullmatch(text or "")
    if not match:
        return None
    spec = (match.group(2) or "").strip()
    return Grant(skill=skill, tool=match.group(1), spec=spec or None)


def reset_for_turn(scope_id: str) -> None:
    """A new user turn starts with no skill's grants."""
    with _GRANTS_LOCK:
        _GRANTS.pop(scope_id, None)


def add_grants(scope_id: str, skill: str, entries: list[str]) -> None:
    grants = [g for g in (parse_grant(skill, e) for e in entries) if g is not None]
    if not grants:
        return
    with _GRANTS_LOCK:
        _GRANTS.setdefault(scope_id, []).extend(grants)


def _command_matches(spec: str, command: str) -> bool:
    if any(join in command for join in _SHELL_JOINS):
        return False
    command = command.strip()
    if spec.endswith(":*"):
        prefix = spec[:-2].strip()
        return command == prefix or command.startswith(prefix + " ")
    if "*" in spec:
        return fnmatch.fnmatchcase(command, spec)
    return command == spec


def _path_matches(spec: str, path: str) -> bool:
    path = path.removeprefix("./")
    return fnmatch.fnmatchcase(path, spec.removeprefix("./"))


def _matches(grant: Grant, tool_id: str, payload: dict) -> bool:
    from server.tool_surface import name_of

    if grant.tool not in (tool_id, name_of(tool_id)):
        return False
    if grant.spec is None:
        return True
    command = payload.get("command")
    if isinstance(command, str):
        return _command_matches(grant.spec, command)
    path = payload.get("path")
    if isinstance(path, str):
        return _path_matches(grant.spec, path)
    return False


def allows(scope_id: str, tool_id: str, payload: dict) -> str | None:
    """The skill whose allowed-tools let the call ``tool_id(payload)`` run
    with no card in the turn ``scope_id``, or None."""
    with _GRANTS_LOCK:
        grants = list(_GRANTS.get(scope_id, ()))
    for grant in grants:
        if _matches(grant, tool_id, payload):
            return grant.skill
    return None


# ── Running a skill ──────────────────────────────────────────────────────────

FORK_REPORT = (
    "The result the skill's instructions ask for, complete, for the conversation that ran "
    "the skill."
)


def refused_for_model(name: str) -> str:
    return (
        f"[Refused] The skill {name} runs only when the user asks for it: they type "
        f"{_command(name)}. It did not run. Tell the user they can run it that way."
    )


async def run(
    name: str,
    given: dict,
    *,
    submit: Callable[[Callable[[], str]], Awaitable[str]],
    transcript: str,
    attachments: dict | None,
    session_id: str,
    model_id: str,
    effort_label: str | None,
    event_channel: str | None,
) -> str:
    """Run the skill ``name`` on ``given`` (its arguments, with the gate's
    ``__`` markers). ``submit`` runs a blocking call on the tool thread pool."""
    from server import skills

    skill = find(name)
    if skill is None:
        return (
            f"Error: no skill is named {name!r}. Call Skill with no skill_name to list the skills."
        )
    real = skill["name"]
    if _disabled(real):
        return f"Error: the skill {real!r} is turned off in Settings, Skills, so it did not run."
    if not model_invocable(skill) and not _asked_by_user(real):
        return refused_for_model(real)
    if skill.get("fork"):
        return await _run_forked(
            skill,
            given,
            transcript=transcript,
            session_id=session_id,
            model_id=model_id,
            effort_label=effort_label,
            event_channel=event_channel,
        )
    output = await submit(lambda: skills.execute_tool(real, given, transcript, attachments))
    turn = skill_turn.get()
    if turn is not None and skill.get("allowed_tools"):
        add_grants(turn.scope_id, real, list(skill["allowed_tools"]))
    return output


async def _run_forked(
    skill: dict,
    given: dict,
    *,
    transcript: str,
    session_id: str,
    model_id: str,
    effort_label: str | None,
    event_channel: str | None,
) -> str:
    """Start an agent of the skill's type with the skill's text as the brief,
    as the Agent tool starts one, and return its report. The brief holds the
    same request as the inline result: the arguments pass through
    skills.prepared_input, so a declared transcript field gets the meeting
    text in scope."""
    from server import skills
    from server.agent_tools import execute_spawn_agent
    from server.agents.runtime import agent_nesting_ctx

    name = skill["name"]
    if skill.get("executor"):
        return (
            f"Error: the skill {name!r} sets context: fork and names an executor. A forked "
            "skill gives its text to an agent, so it cannot have an executor. It did not run."
        )
    nesting = agent_nesting_ctx.get()
    brief = {
        "task": skills.skill_prompt_text(name, skills.prepared_input(skill, given, transcript)),
        "report": FORK_REPORT,
        "agent_type": skill.get("agent") or "general",
        "name": f"{name} skill",
    }
    return await execute_spawn_agent(
        brief,
        session_id,
        model_id,
        effort_label=effort_label,
        parent_agent_id=nesting["agent_id"] if nesting else None,
        depth=nesting["depth"] if nesting else 0,
        team_id=nesting["team_id"] if nesting else None,
        event_channel=(nesting["event_channel"] if nesting else None) or event_channel,
        in_fork=bool(nesting and nesting.get("fork")),
    )


# ── Skills an agent file preloads ────────────────────────────────────────────


def body_text(skill: dict, session_id: str = "") -> str:
    """The text of a skill as a model reads it: a folder skill's body gets
    its own directory filled in (server/folder_skills.py)."""
    from server import folder_skills

    body = skill.get("body") or ""
    if skill.get("skill_dir"):
        return folder_skills.resolve_body(body, skill["skill_dir"], session_id)
    return body


def preload_text(names, session_id: str = "") -> str:
    """The skills an agent file names, as the start of the agent's first
    message. A skill that cannot load is named with the reason, so the run's
    record shows it."""
    parts: list[str] = []
    for raw in names or ():
        skill = find(raw)
        if skill is None:
            parts.append(f"[Skill {raw} was not loaded: no skill has that name.]")
        elif _disabled(skill["name"]):
            parts.append(f"[Skill {skill['name']} was not loaded: it is turned off in Settings.]")
        elif not model_invocable(skill):
            parts.append(f"[Skill {skill['name']} was not loaded: only the user runs it.]")
        else:
            parts.append(f"[Skill {skill['name']}]\n{body_text(skill, session_id)}")
    return "\n\n".join(parts) + "\n\n" if parts else ""
