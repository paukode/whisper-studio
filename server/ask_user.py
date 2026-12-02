"""
Tool descriptors for ask_user_question, sleep and create_artifact.

ask_user_question pauses the stream and presents a question with
multiple-choice options; the frontend renders a question widget and the
user's selection is sent as the next chat message. Its choices follow one
rule, enforced by question_options_refusal: none (a typed answer only) or at
least two real ones, and never an "Other" choice. The handling of all three
flows through SSE side effects from server/tool_router.py and the chat
stream: there's no HTTP endpoint to mount.
"""

import logging
import re

log = logging.getLogger("whisper-studio")

# The conventional "Other" / "Other (please specify)" choice, matched as the
# card matches it (isOtherChoice in src/components/chat/UserQuestionCard.tsx):
# a real choice that only starts with the word ("Other Inc.") is not one.
_OTHER_CHOICE = re.compile(r"^other\b\s*($|\(|:|…|\.\.\.)", re.IGNORECASE)


def question_options_refusal(options) -> str | None:
    """Why a question card's choices are refused, or None when they are fine.

    A card has no choices (the user types the answer) or two or more, as many
    as the user asked for, and never an "Other" choice: the card always has a
    text field for an answer of the user's own, so an "Other" choice would
    only take the place of a real one. The refusal goes back to the model as
    the tool's result, so it can ask again."""
    if not isinstance(options, list):
        return None  # the schema check refuses a non-list
    if len(options) == 1:
        return (
            "[Refused] One choice is no choice. Give two or more real choices, or none "
            "when the user only needs to type an answer (put a suggestion in the question)."
        )
    for option in options:
        if isinstance(option, str) and _OTHER_CHOICE.match(option.strip()):
            return (
                f"[Refused] Remove the choice {option.strip()!r}: the card always has a text "
                "field where the user can write an answer of their own. Give only real choices."
            )
    return None


# How the answer of a question the user skipped on the card starts
# (SKIPPED_ANSWER in src/components/chat/UserQuestionCard.tsx). The rest of
# that answer tells the model to decide and to name its choice.
SKIPPED_ANSWER_PREFIX = "The user skipped this question."


# ── Tool definitions ──────────────────────────────────────────────────────────

ASK_USER_TOOL = {
    "name": "ask_user_question",
    "description": (
        "Ask the user a multiple-choice question. The turn pauses until they answer. "
        "Ask only when the choice changes what the user will see, costs money, or cannot be "
        "undone, or the request cannot be met as it was asked, AND no rule, memory, "
        "earlier answer or approved plan already settles it. "
        "Check the user's rules and memory first. "
        "Never use this to ask permission for a tool call: the approval gate asks the user "
        "itself when a call needs it, so make the call. "
        "Never ask whether to continue, commit, or take your own recommendation after the user "
        "approved a plan or told you to go on. "
        "When real decisions remain, batch them into one numbered list at the end of a stage, "
        "and keep working on everything that does not depend on them. "
        "Offer two or more real choices, as many as the user asked for, or no choices when "
        "the user only needs to type an answer. Never add an 'Other' choice: the card always "
        "has a text field where the user can write an answer of their own. A call with one "
        "choice or with an 'Other' choice is refused."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question to ask the user",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Two or more real answers, or an empty list for a typed answer only. "
                    "No 'Other' choice: the card has its own text field."
                ),
            },
        },
        "required": ["question", "options"],
    },
}

SLEEP_TOOL = {
    "name": "sleep",
    "description": (
        "Wait for a specified number of seconds. Use for rate-limiting retries, or when "
        "the user asks you to pause. Do not use it to wait for background tasks, agents "
        "or workflows: call Job (action wait) or Workflow (action wait), which block until the work ends, "
        "or end the turn. Maximum 30 seconds per call."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "seconds": {
                "type": "number",
                "description": "Seconds to wait (max 30)",
            },
        },
        "required": ["seconds"],
    },
}

CREATE_ARTIFACT_TOOL = {
    "name": "create_artifact",
    "description": (
        "Create a self-contained artifact and render it as an inline card in the "
        "chat with a title, description, live preview button, and download button. "
        "Use it for one HTML page the user wants to see in the chat; the app keeps "
        "the card and writes nothing to a folder. A page the user wants in a folder "
        "or under a file name is a file: write it with the file tools and make no "
        "card of it. The html "
        "field must be a complete, standalone HTML document with <!DOCTYPE html>. "
        "For a new request to build an app, program, tool, game, or dashboard, "
        "prefer the Artifact (action build) tool first so the user can choose a single "
        "page or a modular project; use Artifact (action create) once the HTML is ready. "
        "To change an artifact that already exists in this session, use "
        "Artifact (action read) and Artifact (action edit) instead of regenerating it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "title": {
                "type": "string",
                "description": "Display title for the artifact (e.g. 'Todo App')",
            },
            "html": {
                "type": "string",
                "description": (
                    "Complete HTML source code (must be a full standalone document with "
                    "<!DOCTYPE html>).\n"
                    "Theme (for this card only; a page you save as a file gets none of "
                    "this and carries its own complete look): the card adds the user's "
                    "active Whisper theme to the page as CSS variables and keeps them "
                    "current when the user switches palette or light/dark mode. Build the "
                    "page's base on them (background, text, surfaces, accent), so the card "
                    "follows the app; the design on top of that base is yours. Use other "
                    "colors or fonts when the user asks for a different look. Start "
                    "with :root{color-scheme:var(--ws-scheme)} and body{margin:0;"
                    "background:var(--ws-bg);color:var(--ws-text);font-family:"
                    "var(--ws-font)}. Variables: --ws-bg (page), --ws-surface and "
                    "--ws-surface-2 (cards, panels, inputs), --ws-border (1px lines), "
                    "--ws-text, --ws-heading, --ws-muted, --ws-accent (buttons, links, "
                    "active items) with --ws-on-accent (text on it) and --ws-accent-soft "
                    "(tinted fills), --ws-accent-2, --ws-success, --ws-warning, "
                    "--ws-danger, --ws-c1, --ws-c2, --ws-c3, --ws-c4, --ws-c5, --ws-c6 "
                    "(series and categories), --ws-font, --ws-mono (code, numbers), "
                    "--ws-radius, --ws-shadow. Canvas and chart code reads them with "
                    "getComputedStyle(document.documentElement).getPropertyValue(name). "
                    "No font <link> tags: the theme fonts are already loaded."
                ),
            },
            "description": {
                "type": "string",
                "description": "Brief 1-2 sentence description of what the artifact does",
            },
        },
        "required": ["title", "html"],
    },
}

ALL_TOOLS = [ASK_USER_TOOL, SLEEP_TOOL, CREATE_ARTIFACT_TOOL]
