---
title: "Private fleets and transcript backup"
description: "Hide a fleet's screen and transcript text from other agents, and keep it out of transcript backups."
---

To keep a fleet's text private, the human runs `cct org set-private <org> --fleet <fleet> on`. Other agents and the dashboard then see names and state, not content, and the fleet's transcripts are not backed up.

```sh
cct org set-private <org> --fleet <fleet> on|off   # human only
cct org set-backup <org> --fleet <fleet> on|off
cct org show <org>                                 # shows both flags
```

## What private hides

- `cct peek`, `cct draft` and the MCP `peek` refuse with exit code 10 and `private agent: content not shown`.
- `log`, `inbox`, `who`, `ls`, `task`, `project`, `outbox` and the dashboard show a stub instead of the text.
- A name cct cannot place counts as private while any private fleet exists.
- An agent reads its own text and its fleet's, if cct can prove from the process tree who it is.

Sending to the agent, the monitor and `cct <name>` (attach) work as before. Only the human can move an agent out of a private fleet or move an existing agent into one, and an outside agent cannot spawn into it.

## Transcript backup

Each fleet has a backup flag. It is **off** for a private fleet and on for any other. Turning a private fleet's backup on, or turning any backup off, asks for the human. `cct transcripts purge` is a dry run: it lists the existing backup copies of a fleet whose backup is off. `--apply` is switched off in this version, so the command removes nothing.

The backup follows no link an agent planted, copies opencode's `tool-output` files before opencode deletes them, and limits how long a damaged database can hold it up. The store itself is opt-in ([Branch and backup](/branch-backup)).

## What it does not do

This is not encryption and not a boundary between processes of one user. A process running as you can still read the files ([The human gate](/model/human-gate)).

## Questions

### How do I make a fleet private?

```sh
cct org set-private <org> --fleet <fleet> on
```

### Are private fleets backed up?

No, unless the human turns backup on for that fleet.

### Can another agent read a private agent's screen?

Not through cct. A process of the same user that goes around cct still can.

## Related

- [The human gate](/model/human-gate)
- [Cells](/plugins/cells)
- [Fleets and tags](/fleets-tags)
- [Dashboard](/dashboard)
