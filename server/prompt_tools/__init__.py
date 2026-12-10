"""Prompt tools — native built-in tools whose output is a model prompt.

VerifyChange, Artifact.build, and ActionsSetup have no computation of
their own: each call returns an instruction script (the tool's BODY) that the
model then carries out with other tools. They are wired exactly like every
other native tool — schema dict next to the implementation, registered via
``@register_executor``, always in the pool — the only difference is that the
executor emits instructions (``emits_prompt=True``) instead of computed data,
rendering the same USER REQUEST / SKILL INSTRUCTIONS payload that
server.skills.skill_prompt_text produces for prompt skills, so it bypasses the
budgeter the same way.
"""

# Importing the submodules is what runs @register_executor.
from server.prompt_tools import actions_setup, artifact_build, verify

PROMPT_TOOLS = [
    artifact_build.TOOL,
    actions_setup.TOOL,
    verify.TOOL,
]

__all__ = ["PROMPT_TOOLS", "Artifact.build", "ActionsSetup", "VerifyChange"]
