---
title: "The hubs"
description: "Everything you can add to jack-in in one place - plugins for the tool, skills for your agents, and ready-made agent roles and teams."
---

| Hub | What is in it | Count |
|---|---|---|
| [Plugin hub](/hub/plugins) | extras that add a feature to jack-in itself | 8 |
| [Skills hub](/hub/skills) | how-to files you give an agent, so it knows how to do something | 5 |
| [Agent hub](/hub/agents) | roles an agent can have, and teams of agents that fit together | 18 roles, 5 teams |

The engine itself is not in a hub: starting agents, sending messages and the rest of the [core](/core) are always there.

## What you get by default

- **Agents:** jack-in starts no agent by itself. An agent you start is a **dev** unless its name or `--role` says otherwise. The Agent hub shows the others.
- **Plugins:** all off until you name them in `CCT_PLUGINS`.
- **Skills:** copied to your agents when you run the installer for them, see [Skills](/skills).

## How they fit together

A **skill** is what an agent knows how to do. A **role** is who it is. A **formation** is the team. This starts a project lead and points it at two skills:

```sh
cct myrepo-master --new --brief "You run this project. Use the cct-spawn skill to start a dev and a reviewer, and the cct-inbox skill when you need me."
```
