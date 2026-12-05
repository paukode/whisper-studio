# Memory

Memory is a set of plain files. The assistant reads and writes them with the
ordinary file tools (`Read`, `Write`, `Edit`, `DeleteFile`). There is no
memory tool and no background job that writes memory.

## Folders

| Memory | Folder | Contents |
|---|---|---|
| Global | `<data root>/memory/` | Facts about the user, for every project |
| Project | `<data root>/projects/<project>/memory/` | Facts about one workspace |

`server/infrastructure/session_paths.py` gives the folders. A project folder
has the name of the workspace folder and 8 characters from a hash of its path.

## Files

Each fact is one markdown file with a header:

```
---
name: <short name>
description: <one line that says what the fact is>
type: user | feedback | project | reference
---
<the fact>
```

`MEMORY.md` in each folder is the index: one line for each fact file, in the
form `- [Name](file.md): one-line hook`. Only the indexes go into the context
of a turn. The assistant reads a fact file when a line of an index applies to
the task.

## The switch

The Memory row of the composer menu is the only switch (the config key
`memory`, default on).

- On: the memory instructions are in the system prompt (the DYNAMIC layer)
  and the indexes are in the turn state of the user message.
- Off: neither is in the prompt. The files stay on disk.

## Rules in code

| Rule | Where |
|---|---|
| A write or a delete in a memory folder needs no approval card | `server/security/permissions.py` |
| The file tools reach the memory folders of the turn | `server/workspace/paths.py` |
| A file tool writes memory in plan mode | `server/tool_executor.py` |
| A write that contains a secret is refused | `server/approval/executors.py`, `server/memory/secret_scanner.py` |

## Modules

| File | Purpose |
|---|---|
| `memdir.py` | The folders, the index, the instructions and the index block of a turn |
| `scan.py` | Reads the header of each fact file |
| `secret_scanner.py` | The secret rules |
| `router.py` | `/api/memory`, for the Memory viewer in the app |

The Memory viewer lists, edits, deletes and promotes fact files. After a
change it makes the index of the folder agree with the files
(`memdir.sync_index`).
