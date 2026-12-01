# Whisper Studio Plugins

Drop `.py` files here to add custom tools and executors.

Plugins are **opt-in**: a new file starts off. Enable it in
Settings > Tools and automation > Skills and plugins > Plugins.

## Bundled plugin

`security_checks.py` comes with the app and is off by default, the same as
each other plugin. When you enable it, it examines the content of each file
write (`ws_write_file`, `ws_edit_file`, `ws_create_file`) and blocks a write
that contains a risky pattern, for example an `eval(` call, an `os.system(`
call, an `.innerHTML =` assignment, or a secret in the code. It can block an
ordinary edit of a web page or a script, so enable it only if you want that
check. If you disable it, restart the app to fully unload it.

## Plugin interface

```python
__version__ = '1.0.0'
__description__ = 'My custom plugin'

def register(app, executor_registry):
    # Register a new executor tool
    def my_tool(tool_input, transcript, attachments):
        return 'Hello from plugin!'
    executor_registry['my_tool'] = my_tool
```
