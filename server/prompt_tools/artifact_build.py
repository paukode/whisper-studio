"""Artifact.build: the browser-app builder flow as a native prompt tool."""

from server.executors import register_executor
from server.prompt_tools._render import render_prompt

TOOL = {
    "name": "Artifact.build",
    "description": (
        "Builds a browser-based app, game, tool, dashboard, widget, or web page in "
        "HTML/CSS/JS. Use for new requests to create or make an app when the user "
        "has not already chosen where it goes; it first asks whether they want a "
        "single self-contained HTML page shown in the chat (an artifact card with "
        "preview and download, held by the app and not written to a folder) or "
        "files saved to a folder. One rule decides: a page the user wants to see "
        "in the chat is a card; anything the user wants in a folder or under a "
        "file name, and anything with more than one file, is written with the "
        "file tools. The same app is never delivered both ways. Do "
        "not use for slide decks or presentations, or for non-web programs such as "
        "Python scripts or CLI tools (build those with workspace tools or "
        "Python). For a single chart of data use Visual, and for a "
        "diagram that explains something use Visual; both render inline "
        "with no build step. Returns an artifact card or created project files "
        "plus a short summary of what was built."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": (
                    "Full description of what to build, preserving all user-stated "
                    "requirements such as features, style, data, and any file or "
                    "folder preferences."
                ),
            },
        },
        "required": ["description"],
    },
}

BODY = r"""# Create Program

You help users create browser-based programs and apps.

If the request is for a non-web program (a Python script, CLI tool, backend service),
say so and build it with workspace tools or Python instead of forcing the HTML flow.

## Step 1: Determine where the app goes

There are two homes for an app, and each app has exactly one:

- **A card in the chat** (`Artifact (action create)`): one self-contained HTML page that the
  user looks at and tries in the chat. The app keeps it; nothing is written to a
  folder. Step 2A.
- **Files in a folder** (the file tools): everything the user wants on disk. That is
  an app the user gave a folder or a file name for, an app that belongs to the
  project in the connected workspace, and every app with more than one file. Step 2B,
  also when it is a single HTML file.

Never deliver the same app both ways, and never move it from one home to the other
unless the user asks.

Skip the question ONLY when the user's words already decide it: "artifact", "in the
chat" or "preview" mean the card; a folder, a file name, "save", "multi-file" or
"modular" mean files. A plain request like "make me a timer app" does not decide
it: ask. The user chose this ask-first design so they keep control over where
code ends up.

Call `AskUser` with:
- question: "What type of project would you like?"
- options:
  - "Single HTML page (preview and download inline)"
  - "Modular app (separate HTML, CSS, JS files saved to a folder)"

Wait for the user's response before continuing.

## Step 2A: Single HTML page as a card

1. If the request mentions a person, company, product, or URL, use `WebSearch` or
   `WebFetch` to gather context first.
2. Generate a complete, self-contained HTML document with all CSS in `<style>` and all
   JS in `<script>`.
3. Call `Artifact (action create)` with:
   - **title**: a short descriptive title (e.g. "Todo App", "Weather Dashboard") (required)
   - **html**: the complete HTML source, starting with `<!DOCTYPE html>`, fully standalone (required)
   - **description**: a 1-2 sentence summary of what the program does
4. After the artifact is created, write a brief explanation of what you built and how
   to use it.

**Never output the HTML as text in your response. The full document goes through
`Artifact (action create)` only**; pasted code blocks flood the chat and skip the preview card.

### Changing an app you already delivered

When the user asks to change an artifact from earlier in this session (add a
feature, a language, a title, fix a bug), do NOT regenerate it. Call
`Artifact (action read)` (whole, or a line range for a large one) to see the current
HTML, then `Artifact (action edit)` with targeted old_text/new_text replacements. The
card updates in place in seconds instead of minutes. Rebuild with
`Artifact (action create)` only when the user asks for a rewrite or the change touches
most of the file.

### Code quality rules for single HTML

- Complete `<!DOCTYPE html>` document with `<html>`, `<head>`, `<body>`
- All CSS in a single `<style>` block, with CSS variables for the color palette
- All JS in a single `<script>` block at the end of `<body>`, no inline event handlers
- The card adds the user's active Whisper theme as `--ws-*` CSS variables, which
  the `Artifact (action create)` html field lists. Build the page's base on them
  (background, text, surfaces, accent) and add no font `<link>`, so the card
  follows the app in light and dark mode. Use other colors or fonts when the user
  asks for a different look
- Responsive layout that works on mobile and desktop
- `const` and `let` only, no `var`; no inline `style=""` attributes
- No external JS/CSS dependencies

## Step 2B: Files in a folder

1. **Location.** If the user has not already named a target folder, ask with
   `AskUser` where the project should be saved. When a workspace is
   connected, offer two choices: its path and "Browse for a folder". With no
   workspace, give no choices: the card's text field takes the path. Never write
   files without a confirmed destination.
2. **Plan the file layout.** Keep it minimal and conventional: `index.html`,
   `css/styles.css`, `js/main.js` (or `app.js`), plus extra modules only when
   the feature set genuinely needs them. Track the work with the task tools
   when the project has more than a couple of files.
3. **Gather context.** If the request mentions a person, company, product, or
   URL, use `WebSearch` or `WebFetch` first, as in Step 2A.
4. **Create each file with `Write`** (one call per file). Follow the
   same code quality rules as Step 2A, with CSS and JS in their own files
   instead of inline blocks (a single-file app keeps them inline); link them
   relatively from `index.html` so the folder opens and runs from disk. The
   `--ws-*` theme variables exist only inside a card, so do not use them
   here: files are opened outside the app and carry their own complete look.
   Design it yourself to fit the subject, with the palette in `:root`
   variables, unless the user asks for a specific look.
5. **Close with a short summary**: the folder path, each created file with a
   one-line purpose, and how to open or serve the app."""


@register_executor("Artifact.build", read_only=True, concurrent_safe=True, emits_prompt=True)
def exec_create_program(tool_input, transcript, current_attachments):
    return render_prompt(tool_input, BODY)
