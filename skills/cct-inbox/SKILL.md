---
name: cct-inbox
description: Use when you need the human under cct - a question, something to look at, a blocker or a heads-up - because the inbox verbs are the only way to reach them.
---

# Reaching the human

Reach the human ONLY through the inbox. Never type into a pane, and do not leave a question only in
your chat text: nobody is sure to see it.

| you want | command | MCP tool `mcp__cct__inbox_post`, `kind` |
|---|---|---|
| an answer to a question | `cct inbox post --q "<question>"` | `ask` |
| them to look at a result | `cct inbox post --review "<what and what feedback>" --artifact <abs-path>` | `review` |
| to say you cannot continue | `cct inbox post --hard "<what blocks you>"` | `blocker` |
| to tell them something, no action needed | `cct inbox post --fyi "<text>"` | `fyi` |

- One or two full sentences that stand on their own: the subject, the options and what the answer
  unblocks. The human may read it hours later with no context.
- `--artifact` takes an absolute path and can be given more than once.
- The answer arrives as a normal message to you. Do not poll for it; carry on with other work, or take
  the safe default and say which one.
- After a blocker, also run `cct agent-status blocked "<what blocks you>" --on human`.
- `cct inbox` lists your open items; `cct inbox done <id>` closes one that is settled.
