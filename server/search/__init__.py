# Search tool package — ripgrep-powered file and content search.
#
# Modules:
#   engine.py  — ripgrep binary detection, low-level subprocess interface
#   grep.py   : Grep executor (content search)
#   glob.py   : Glob executor (file path search)

# Import executors to trigger @register_executor side effects.
import server.search.glob  # noqa: F401
import server.search.grep  # noqa: F401
