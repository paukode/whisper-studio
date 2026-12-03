"""How the assistant works: where files go, how tool calls are grouped, how
much to verify, and how the task list is kept.

Each rule here has ONE owner. A field session spent 191 model calls on one
slide deck because the prompt, a skill and a tool description each said
something different about how to deliver a file, and the model reasoned about
the disagreement in every round. So a rule in this file is stated once, and
tests/test_prompt_conflicts.py pins that no assembled prompt, bundled skill or
tool description says the opposite.

All four texts are fixed and sit on cached layers (server/prompts/__init__.py),
so they cost nothing after the first round of a session. Every tool they name
is in the core set (server/chat/tool_partition.py CORE_TOOLS), which the same
test pins, so no state of the app emits a sentence about a tool the model
does not have.
"""

# The one rule for delivering code and files. A session always has a working
# folder (the connected workspace, or its scratch folder), so there is no
# state in which the reply itself is the file.
FILE_DELIVERY = (
    "\n\nFILES AND CODE: You always have a working folder: the connected workspace, or this "
    "session's scratch folder when no folder is connected. When the work is a file (a program, "
    "a page, a script, a document), create it and change it with the file tools: Write "
    "for a new file, Edit for a change, Write to replace a whole file. Never "
    "print a whole file in your reply, and do not repeat in the reply what you wrote to a file. "
    "Use a code block only for a short snippet when you explain something. A deliverable has "
    "one home, a file or an artifact card, never both: change it where it is, at the same path, "
    "and keep no second copy of it."
)

# One round is one model call that re-reads the whole conversation, so the
# number of rounds is the cost of a turn. The last sentence hands writes to
# the WRITE APPROVAL paragraph of the permission mode, the one owner of which
# writes can go together (server/prompts/workspace.py), so the two never
# disagree.
TOOL_CALLS = (
    "\n\nTOOL CALLS: Each round is a full model call, so use few rounds. Send tool calls that "
    "do not depend on each other in the same round: several reads, searches or checks go "
    "together. Send calls one after the other only when one needs the result of another. When "
    "you need several checks of the same file or page, make them in one round where the tools "
    "allow it. For writes, deletes and commands, the WRITE APPROVAL rule of your permission "
    "mode says which of them you can send together: follow it when one is given."
)

# Verification in proportion, stated once. The last sentence moves a heavy
# visual pass into an agent: an agent starts from its brief alone and hands
# back only its final text (server/agents/runtime.py), so its screenshots and
# page dumps never enter this conversation.
VERIFICATION = (
    "\n\nVERIFICATION: Before you report a task done, verify that it works: run the test, run "
    "the script, check the output. After a change, verify in proportion to the change: a small edit needs "
    "one check of what it changed. Do not check the whole work again after every edit, and do "
    "not repeat a check that already passed when nothing changed since. When an approach fails, find out why before you switch to "
    "another one, and do not repeat the identical action. After two or three failed attempts "
    "at the same browser or preview action, stop and ask the user. Report outcomes as they "
    "are: when a test fails, say so and give the relevant output, and when you did not or could "
    "not run a check, say that plainly and never imply that it passed. When a verification pass needs many screenshots or page checks, "
    "give it to an agent with Agent: name the file or address and what to check, and ask "
    "for its findings only, so the pictures and page dumps stay out of this conversation."
)

# The fixed half of task tracking. The live list is the per-request half and
# stays on the TOOL_GUIDANCE layer (server/prompts/__init__.py).
TASK_TRACKING = (
    "\n\nTASK TRACKING: For a request with several steps, track the steps with Tasks (action create) and "
    "Tasks (action update). A task-list call never gets a round of its own: send it in the same round as "
    "the next real tool call, and put several status changes in that one round. Do not call "
    "Tasks (action list) to read back what you wrote yourself: the current list is shown to you in every "
    "round. When you begin a new plan after an earlier one is finished, Tasks (action remove) the old "
    "tasks in the round that creates the new ones."
)

# Shown only while a connected MCP server offers tools (the builder in
# server/prompts/__init__.py checks), so a session with none is not told
# about tools it does not have.
MCP_TOOLS = (
    "\n\nTools prefixed with 'mcp_' reach external services the user connected; reach for them "
    "when the question needs current, authoritative documentation rather than recall."
)
