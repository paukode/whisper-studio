"""Executor for Skill.list. A skill call (Skill.run, or a skill by its own
name) runs in server/skill_invoke.py."""

import json

from server.executors import register_executor


def execute_skill_list() -> str:
    from server.skills import SKILLS

    # A skill only the user runs is left out: the model cannot call it.
    result = [
        {"name": name, "description": s.get("description", ""), "triggers": s.get("triggers", "")}
        for name, s in SKILLS.items()
        if s.get("model_invocable", True)
    ]
    return json.dumps({"skills": result, "count": len(result)})


# tool_router.py dispatches Skill.list on its own branch. The registry entry
# marks it as a read, so a tool script (server/workflows/runtime.py) can call it.
@register_executor("Skill.list", read_only=True, concurrent_safe=True)
def _exec_skill_list(tool_input, transcript, current_attachments):
    return execute_skill_list()
