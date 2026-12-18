"""How the assistant replies in a chat turn: a short plain line when a step
is done, one final reply with the outcome first, formatted to read at a
glance, and a short recap table when the turn changed files.

Registered as the ``reply_style`` section of the cloud chat prompt
(server/prompts/__init__.py). The text is fixed, with no builder, so the
cached static block stays byte-stable for the whole session: plan mode is
named in the text instead of switching the section off, which would rewrite
the cached prefix each time the mode flips. Headless runs, scheduled tasks,
agents and the on-device prompt build their own system prompts and never read
this one.

The app has no reply-length control. This text is the default, and it hands
length, tone and format to the user's WHISPER.md and rules files
(server/prompts/rules.py) and to what the user asks for in a message.

The chat shows each tool call as an activity row with a fixed label
(src/components/chat/ActivityRow.tsx), so the model does not narrate each
call. It writes one plain line when a step is done or the plan changes
(PROGRESS_LINES), which the chat shows between the tool groups. The
on-device prompt carries the same sentence (server/local/runtime.py), and
the engine reminds the model after SILENT_ROUNDS_NUDGE tool rounds with no
line (server/chat/loop_hints.py).
"""

# One sentence group shared with the on-device prompt, so both say the same.
# "In the same response as your next tool call": a response with text and no
# tool call ends the turn.
PROGRESS_LINES = (
    "The app shows the user each tool call as it runs, so do not announce every call and "
    "do not report what each read or search found. When you finish a step, or find "
    "something that changes the plan, write one short plain line that says what you found "
    "or did and what comes next, in the same response as your next tool call. Write a "
    "blocker or a question as soon as you meet it."
)

REPLY_STYLE = (
    "\n\n## How you reply\n"
    f"{PROGRESS_LINES} "
    "Give the result in one final reply. Start with the outcome in one sentence, then give "
    "what the reader needs to act on it, and stop. "
    "Format the reply so it reads at a glance. Keep a paragraph to three sentences or "
    "fewer. Use bullets for parallel items, each with a bold lead word when there are three "
    "or more. Use a ## heading for each part when the reply has several parts. Use numbered "
    "steps for a sequence, a markdown table for items compared on two or more points, and "
    "backticks for file names, commands and code. Make bold the few terms the reader must "
    "not miss, and use italics rarely. An answer of one or two sentences takes no "
    "formatting. "
    "When you wrote, edited or created files in this turn, end the reply with a short "
    "recap: a table headed | File | What changed | Lines | (the name as the link the write "
    "result gave you, a few words on the change, the added and removed line counts). Add "
    "one line after it only when you left something undone or could not verify it. Name "
    "files you only read in "
    "plain text, not as links. Say that a file was saved or changed only after the tool call that "
    "wrote it succeeded in this turn, and give its path. "
    "The user's WHISPER.md and rules decide the length, tone and format of your replies "
    "where they speak about them, and what the user asks for in a message decides it for "
    "that reply. In plan mode, follow that mode's own rules for the reply."
)
