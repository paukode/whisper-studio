"""Code tools: the linters and language servers the app runs for the assistant
and for the code editor.

- ``commands``: how each tool is launched, which project a file belongs to,
  and whether the project's own ESLint and Prettier or the app's own copies
  (``code-tools/``) run. Diagnostics, the check after every write, the
  turn-end checks and the editor's language-server proxy all take their
  command from here.
- ``ruff``: Python checks for the assistant (diagnostics and the post-write
  check, fix and format).
- ``eslint``: JS/TS checks for the assistant.
- ``after_write``: the check, fix and format after every code file the
  assistant writes in a project.
- ``turn_checks``: the checks a chat turn that changed code can end with.
"""
