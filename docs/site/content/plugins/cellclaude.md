---
title: cellclaude plugin
description: "A claude inside a cell with its key kept on the host. The host side exists, but no cell can use it yet."
---

# `cellclaude`: a claude in a cell, its key on the host

**Not in use yet:** the host side is there, but no [sandbox cell](/plugins/cells) can be switched to
it, so the proxy refuses every call.

One proxy per cell holds the model key; the cell only has a placeholder. The proxy passes the two
Messages calls and nothing else, checks every request against a list of allowed fields, stops at a
daily budget in dollars and logs one line per call, without any content.

```
cct sandbox-model claude-unit <org> <fleet>   # print the cell's two user units (writes nothing)
```

```ini
CCT_PLUGINS=cellclaude
```

| Setting | Meaning |
|---|---|
| `CCT_PLUGIN_CELLCLAUDE_HIDE` | colon list of more folders the proxy must not read: the secret provider's own store |

The key of a cell is the secret `cellclaude_key_<cell>`. Full reference: `docs/ISOLATION.md`.
