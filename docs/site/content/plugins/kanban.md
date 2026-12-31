---
title: "kanban plugin: a task board in the dashboard"
description: The kanban plugin adds a Board tab that shows cct tasks in status columns, with automatic placement from agent activity and merged PRs.
---

The `kanban` plugin adds a **Board** tab to the dashboard that shows your [`cct task`](/model/handoff#tasks-and-status) rows in one column per status. It is off by default.

## Enable it

```ini
# ~/.cct/config on the dashboard host
CCT_PLUGINS=kanban
```

Restart the dashboard.

## What it needs

- Linux or macOS, Python standard library only.
- `cct` on the dashboard's PATH, to move cards.
- `gh` with read access to your repos, only for pull request state.

## What works today

- Columns: To do, Claimed, In progress, Blocked, Review, Done. Done shows the newest 25 cards.
- A To do or Claimed card is shown in In progress while its assigned agent is working.
- A card is shown in Done when a pull request it names (`PR #N` or `pull/N`) is merged. This needs the project mapped to a repo in the dashboard's fleet repo file (`CCT_DASH_FLEET_REPOS`, default `fleet-repos.json` under `~/.cct`).
- These automatic moves are **display only**. The task status is not changed.
- A failed lookup shows "PR status unavailable".
- On your own devices you can drag a card, which runs `cct task status`. Other viewers can only look.

**Limit:** dragging sends no project name. It works only for cards of the project that the dashboard's working directory belongs to, and is refused for the others. A fix, together with real status changes on agent and pull request events, is in review and not merged.

## Settings and routes

| Setting | Meaning |
|---|---|
| `CCT_PLUGIN_KANBAN_GH_TOKEN_FILE` | token file, mode 0600, owned by the dashboard user |
| `CCT_PLUGIN_KANBAN_GH_TOKEN_CMD` | command that prints the token (no shell, 5 s), used when no file is set |

With neither set, `gh` uses its own login. Routes: `GET /api/kanban` and `POST /api/kanban/move`.

## Security notes

- A token from either setting is passed only to the `gh` process.
- `CCT_PLUGIN_KANBAN_GH_TOKEN_CMD` runs as the dashboard user. Anyone who can edit your config file can change it.
- Task titles are visible to anyone who can open the dashboard.

## Questions

### How do I see my tasks on a board?

Add `kanban` to `CCT_PLUGINS`, restart the dashboard and open the Board tab.

### Why was moving a card refused?

Either your device is not one of the owner's, or the card belongs to another project than the dashboard's working directory. Run `cct task status <id> <status> --project <project>` instead.

## Related

- [Plugins](/plugins)
- [Dashboard](/dashboard)
- [Handoff and tasks](/model/handoff)
