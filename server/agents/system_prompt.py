"""The system prompt of one agent run, built once when the run starts.

The parts, in this order: the prompt of the type (or of the agent file), the
line that names the project folder, then the project instructions. These are
the block the chat reads (server/whisper_md.py): the project WHISPER.md, the
project rules and an AGENTS.md in the project folder. Without them an agent
does not know the test command or the conventions of the project.

A fork does not get these parts: it keeps the system prompt of its caller,
which holds them already, so that the request keeps the caller's prefix.
"""

from __future__ import annotations

import os

from server.agents.config import AGENT_TYPES, AgentConfig
from server.agents.type_prompts import GENERAL

# Agent worktrees live in the project, at <project>/.whisper/worktrees/<name>
# (server/git/worktree_session.py).
_WORKTREES = os.sep + os.path.join(".whisper", "worktrees") + os.sep

PROJECT_HEADING = (
    "\n\n## Project instructions\n"
    "The user wrote these instructions for this project. Obey them where they apply "
    "to your task. Where they conflict with the limits of your type or with the "
    "Limits part of the brief, those limits win."
)

NO_WORKSPACE = (
    "\n\nIMPORTANT: No workspace folder is currently open. File tools (Read, "
    "Grep, Glob, etc.) are not available. You can only use non-workspace tools. "
    "If the task requires file access, explain that a workspace must be opened first."
)


def project_root(ws_path: str) -> str:
    """The project of a run's folder: an agent worktree belongs to the project
    it was made from, so its instructions are that project's, and no project
    record is made for the worktree."""
    head, sep, _ = ws_path.partition(_WORKTREES)
    return head if sep else ws_path


def build(config: AgentConfig, ws_path: str | None) -> str:
    """The system prompt of a run that is not a fork."""
    system = config.system_prompt or GENERAL
    if not ws_path:
        return system + (NO_WORKSPACE if config.agent_type in AGENT_TYPES else "")
    from server.whisper_md import get_whisper_md_context

    system += f"\n\nThe project folder is {ws_path}."
    instructions = get_whisper_md_context(project_root(ws_path))
    if instructions:
        system += PROJECT_HEADING + instructions
    return system
