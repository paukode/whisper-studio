# Executor registry: maps executor name to a function.
# Functions receive (tool_input, transcript, current_attachments) and return a string.

EXECUTORS: dict[str, callable] = {}

# Safety metadata per executor — keyed by executor name.
# Each entry: {"read_only": bool, "concurrent_safe": bool, "emits_prompt": bool,
# "result_cap": int | None}
# Defaults are fail-closed: read_only=False, concurrent_safe=False,
# emits_prompt=False. result_cap None means the cap of the tool's kind.
EXECUTOR_META: dict[str, dict] = {}


def register_executor(
    name: str,
    *,
    read_only: bool = False,
    concurrent_safe: bool = False,
    emits_prompt: bool = False,
    result_cap: int | None = None,
):
    """Decorator to register a tool executor function with safety metadata.

    Args:
        name: Executor name used for dispatch.
        read_only: True if the executor only reads data (no side effects).
        concurrent_safe: True if safe to run in parallel with other tools.
        emits_prompt: True if the result is a model PROMPT (instructions plus
            the user's input, e.g. a style hint or question wrapped around a
            transcript/document) rather than computed data. Such results must
            bypass the size cap (server/chat/result_store.py): their
            instructions sit at the payload tail, so a preview of the start
            would silently strip them and
            leave the model unable to act on what remains.
        result_cap: The tool's own limit on the size of a result that enters
            the history, in characters (server/chat/result_store.py). None
            takes the cap of the tool's kind; 0 (result_store.UNCAPPED) means
            the tool keeps its own limit and its result is never saved to a
            file in its place.

    Defaults are fail-closed: everything is assumed unsafe unless declared otherwise.
    """

    def decorator(fn):
        EXECUTORS[name] = fn
        EXECUTOR_META[name] = {
            "read_only": read_only,
            "concurrent_safe": concurrent_safe,
            "emits_prompt": emits_prompt,
            "result_cap": result_cap,
        }
        return fn

    return decorator


def is_concurrent_safe(executor_name: str) -> bool:
    """Check if an executor is safe for parallel execution."""
    meta = EXECUTOR_META.get(executor_name)
    if meta is None:
        return False  # fail-closed
    return meta.get("concurrent_safe", False)


def emits_model_prompt(executor_name: str) -> bool:
    """Check if an executor's result is a model prompt (never cut by the size cap)."""
    meta = EXECUTOR_META.get(executor_name)
    if meta is None:
        return False
    return meta.get("emits_prompt", False)


def is_read_only(executor_name: str) -> bool:
    """Check if an executor only reads data (no side effects). Fail-closed:
    an unknown executor is treated as NOT read-only. This is the gate the
    programmatic tool-calling runtime (server/executors/tool_script.py) uses to
    decide which tools a model-written script may invoke without approval."""
    meta = EXECUTOR_META.get(executor_name)
    if meta is None:
        return False
    return meta.get("read_only", False)


# The run status tools a tool script may call (workflow_status, workflow_list,
# session_search). Imported last: the module registers through the decorator
# defined above.
from server.executors import status_reads as _status_reads  # noqa: E402,F401
