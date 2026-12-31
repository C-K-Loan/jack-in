---
title: Cross-host fleets
description: "How a fleet spans machines over ssh and how names resolve across hosts."
---

# Cross-host fleets

A fleet may span machines. cct reaches them over plain ssh: `ssh <alias> cct …` is the whole
transport. List one ssh alias per line in `~/.cct/hosts`. When a host calls
itself something else (its `CCT_HOST`, else its hostname), add that name: `<alias> label=<name>`.
A bare name is only routed to a host this file knows; `#` starts a comment.

```sh
cct hosts check                        # probe every configured host
cct send build-box:tester "run it"     # verified send to a remote agent
cct build-box:tester                   # attach
cct who <fleet> --host build-box       # without a fleet: the current project's agents
cct top --host build-box
cct <name> --host build-box            # spawn a new agent over there
```

Address forms and automatic routing of bare names are described in [Remote](/remote). A name that
two hosts claim is refused, never guessed. The peer must speak the same integration contract, and
ssh must find `cct` there without a prompt: see
[What the other host needs](/remote#what-the-other-host-needs).

## Moving an agent

```sh
cct move <name> <host>                 # dry run: prints the plan
cct move <name> <host> --apply
cct move --fleet <fleet> <host> --apply
```

A move copies the working directory, the transcript (checksummed on both ends) and the mapping,
then spawns the agent on the target and archives the source only after that. It refuses an agent
that is mid-turn or has a human attached (unless `--force`), never deletes during the copy, does
not carry credential files, and restores the source if the target fails to start.
