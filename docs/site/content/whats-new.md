---
title: "What changed in cct recently"
description: "User visible changes since 2026-12-23: human only actions, private fleets, cells, backups and upgrade notes."
---

Since 2026-12-23, {{product}} has tightened who may do what, hidden private fleets from every reader, hardened sandbox cells and transcript backup, and added several commands. These changes are on the main branch and not all are in a tagged release.

## Upgrade notes

- **Cells:** reinstall the root helper. Run `cct org provision-runner <org> --fleet <fleet> --script` for every cell (`cct-enter` v21). Restart a cell to pick up the new seccomp profile.
- **Plugins:** an installed plugin must not be writable by others: `chmod go-w ~/.cct && chmod -R go-w ~/.cct/plugins`. Security plugins load only from the checkout.
- **Human only actions:** after root installs the proof marker, some gated commands need `sudo cct-human-proof cct <same arguments>` ([The human gate](/model/human-gate)).
- **Deprecated:** `cct dm` is now `cct send-human` and `dm` goes away in 1.3.0.

## Who may do what

- Every human only action uses one check, and it no longer trusts environment variables.
- Widening a fleet's network access is human only, with or without a cell.
- Moving an agent out of a private fleet, cell or container is human only, as is moving an existing agent into a private fleet.
- A change of role that adds rights is human only (`cct role`).

## Privacy and backup

- [Private fleets](/privacy) are hidden from every reader and are not backed up by default.
- Transcript backup follows no planted link and copies opencode's tool output files.

## Safety

- A Claude agent can no longer run git writes (merge, checkout, reset, commit, stash) in the checkout the live cct runs from. Worktrees of it are free to use.
- cct's own git commands ignore `GIT_*` variables and do not run commands set in a repository's config.
- A damaged limits row, or an isolation row for a single agent, is refused instead of silently using looser settings.
- The dashboard refuses other local users and never renders agent text as HTML.
- `--apply` together with `--dry-run` is refused.

## New things

- `cct role <name> <role>`: change a running agent's role without a restart.
- `cct wait --idle <name>`: wait for any peer to go idle.
- `cct pr open|ready|status`: the pull request of your branch, shown on tasks. It never merges.
- `cct <name> --new --host auto`: place a new agent on the host with the most headroom, plus a Machines tab.
- State and ready hooks (`CCT_HOOK_STATE`, `CCT_HOOK_READY`), off by default.
- Starter roles such as `--role fix-a-bug`.
- The `kanban` and `calls` [plugins](/plugins).
- `cct mcp --profile voice`: a reduced tool set for the human's own front end.

## Recovery

- Agents alive at a tmux server crash are revived, including when a new server starts right after it.
- The tmux server no longer starts inside a service's cgroup; `cct doctor tmux-cgroup` checks.

## Questions

### Do I need to redo anything after upgrading?

If you use cells, rerun the provisioning script. If you install plugins by hand, fix their file modes.

### How do I see all commands?

See the [command reference](/reference/cli) or run `cct --help`.

## Related

- [Command reference](/reference/cli)
- [Privacy](/privacy)
- [The human gate](/model/human-gate)
- [Cells](/plugins/cells)
