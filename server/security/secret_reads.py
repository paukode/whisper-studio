"""Reading the credential stores: the Keychain, ~/.ssh, ~/.aws, ~/.snowflake
and the rest of server/security/sensitive_paths.py.

The user's rules: the app may look at a credential folder and programs may
use what is in it (2026-12-02). Outside bypassPermissions the model never
sees the CONTENT of a credential store without a person's yes. In
bypassPermissions a read never asks (2026-12-08).

- Free, with no card: listing a credential folder (LS, ls,
  stat, find with no action), and a program that uses a credential itself
  (git, ssh, gh, aws, snow). Commands run with no OS sandbox
  (server/sandbox.py), so those programs find their keys and tokens.
- Free in bypassPermissions, with no card: every read of a credential store.
- A card in every other mode with a person: a file read of a secret path
  (the ``secret_read`` card), and a command that names a credential path
  for anything but listing it or logging in with a key
  (server/security/command_validator.py::reads_secret_content). The command
  tools raise the card themselves; the model may also ask with
  ``secret_access=true``. The Auto classifier never decides it. The card
  has its own category (``secret-read``): its "Yes, all" or "Block" holds
  for the rest of the session, and a "Yes, all" for commands never covers
  it.
- Refused: dontAsk, and an unattended run (an agent, cron), which has no
  person to ask.

The limit of the command check: it reads the command line. A script that
builds a credential path at run time is not seen.

SECRET_READS_KEY marks a call a person approved. ``tool_executor`` sets it
to False on every incoming call (overwriting anything the model or a hook
sent), so only the approval hub turns it on. The approval
gate (server/tool_approvals.py) is the one place that decides a command's
``secret_access``: it reaches an executor only through a person's yes.
"""

from __future__ import annotations

from server.security.permissions import MODE_BYPASS, MODE_DONT_ASK

# Stamped by server/tool_executor.py on every call input.
SECRET_READS_KEY = "__secret_reads__"

# The command-tool input that asks to read the credential stores.
SECRET_ACCESS_KEY = "secret_access"

# The approval action and category of a file read of a secret path.
SECRET_READ_ACTION = "secret_read"
SECRET_READ_CATEGORY = "secret-read"

REFUSED_DONT_ASK = (
    "[Refused] Reading the credential stores (Keychain, ~/.ssh, ~/.aws and "
    "similar) is not allowed in Don't ask mode. Ask the user to switch the "
    "permission mode if this read is needed."
)
BLOCKED_IN_SESSION = (
    "[Refused] The user blocked reads of the credential stores (Keychain, ~/.ssh, "
    "~/.aws and similar) for this session. Do not try again; tell the user what "
    "you wanted to read."
)
REFUSED_UNATTENDED = (
    "[Refused] Reading the credential stores (Keychain, ~/.ssh, ~/.aws and "
    "similar) needs a person's approval, and this run has no person to ask. "
    "Ask the top-level session to do this read."
)


def decision(mode: str) -> str:
    """ "allow" | "ask" | "deny" for a secret read in ``mode``."""
    if mode == MODE_BYPASS:
        return "allow"
    if mode == MODE_DONT_ASK:
        return "deny"
    return "ask"


def stamped(call_input: dict | None) -> bool:
    """Whether a person approved this call's credential read (set by the
    approval hub; tool_executor sets it to False on every incoming call)."""
    return bool((call_input or {}).get(SECRET_READS_KEY))


def requested(tool_input: dict | None) -> bool:
    """Whether a command call asks to read the credential stores."""
    value = (tool_input or {}).get(SECRET_ACCESS_KEY)
    return value is True or str(value).strip().lower() == "true"


# ── File reads of a secret path (Read) ────────────────────────────

# The read tools a secret_read card can run, and the inputs it keeps.
_READ_TOOLS = ("Read",)
_READ_FIELDS = ("path", "offset", "limit")


def read_request(tool_name: str, tool_input: dict, session_id: str) -> str:
    """The approval request a read tool returns for a secret path: the gate
    asks a person, or refuses (see decision)."""
    import json

    from server.approval.markers import approval_request

    payload = {"action": SECRET_READ_ACTION, "tool": tool_name, "session_id": session_id}
    payload.update({k: tool_input[k] for k in _READ_FIELDS if k in tool_input})
    return approval_request(json.dumps(payload))


async def _do_secret_read(payload: dict):
    """Run the read a person approved, with the secret path readable."""
    import asyncio

    from server.approval.spec import ApprovalOutcome, refuse_if_agent

    refusal = refuse_if_agent(payload, what="Reading a credential store")
    if refusal:
        return refusal
    tool = payload.get("tool")
    if tool not in _READ_TOOLS:
        return ApprovalOutcome(ok=False, error=f"Not a read tool: {tool!r}")
    import server.workspace  # noqa: F401 (registers the read tools)
    from server.executors import EXECUTORS

    tool_input = {k: payload[k] for k in _READ_FIELDS if k in payload}
    tool_input["__session_id__"] = payload.get("session_id") or ""
    tool_input[SECRET_READS_KEY] = True
    output = await asyncio.to_thread(EXECUTORS[tool], tool_input, "", {})
    return ApprovalOutcome(ok=True, output=output)


def _read_summary(payload: dict) -> str:
    return (
        f"Read {payload.get('path') or '?'}, a credential store (Keychain, keys, "
        "tokens or browser data)"
    )


def register_secret_read_approval() -> None:
    """The ApprovalSpec for a read of a secret path, called from
    server/approval/bootstrap.py's register_defaults()."""
    from server.approval.registry import register
    from server.approval.spec import ApprovalSpec

    register(
        SECRET_READ_ACTION,
        ApprovalSpec(
            category=SECRET_READ_CATEGORY,
            preview="text",
            summary=_read_summary,
            executor=_do_secret_read,
            risk_hint="high",
            payload_fields=["tool", *_READ_FIELDS, "session_id"],
        ),
    )
