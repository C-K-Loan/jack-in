# Plugin `home`: last messages from the human

Optional. Off until `CCT_PLUGINS` lists `home`. Needs the dash, on Linux or macOS. Rows from remote hosts
also need key-based ssh to each of them and `cct` on that host's PATH.

## What it does

Adds one read-only dash route that fills the "last messages" list at the bottom of the fleet report: one
row per human prompt (newest first, last 7 days, at most 60 rows from the 20 most recently active agents)
with the agent's first prose reply. `cct human-log` decides which messages are the human's, so bench and
harness traffic and agent-to-agent messages never count. The list is built in the background and cached
for 2 minutes; a poll never builds it and a hidden tab never fetches it. The route is `/api/human-last`; the
older route name is still served, so installed clients keep working.

Without the plugin the route does not exist and the fleet report falls back to rows from `cct human-log`.
A remote host that cannot be reached is skipped; nothing crashes.

## Settings

None of its own. It uses the dash's own remote host list, the ssh aliases in the cct hosts file; with
no such file only this machine is read, and no host is built in.

## What it may touch

- Runs `cct human-log` and reads chat transcripts through the dash's own chat parser, locally and on
  each configured remote host (read-only).
- Network: ssh to the dash's configured remote hosts (port 22), only for those hosts.
- Files and secrets: none written; no secret read. Nothing is sent anywhere.
