---
title: "Agent hierarchy and structure"
description: "The recommended way to arrange your agents: orgs, fleets and agents, with a master at each level."
---

Two agents are easy to keep track of. Twenty are not, unless they have a shape. jack-in gives you three levels to give them one:

```
org                      a whole area of your work
 └─ fleet                a team working on one project or goal
     └─ agent            one named session (claude, codex, ...)
```

## The recommended mapping

| Level | What it is | Example | Who runs it |
|---|---|---|---|
| **Org** | a group of fleets that belong together: your job, a side business, a hobby | `work`, `studio` | an **org master**, when the org has more than two or three projects |
| **Fleet** | a group of agents working on one project; one report card | `web`, `api` | a **fleet master** (every fleet has one) |
| **Agent** | one conversation under one name | `web-dev`, `web-research` | its fleet master |

- **Every fleet has a master.** It is the one agent that keeps the fleet's report card (`cct fleet-report set`), sets work for the others and talks to you. Name it `<fleet>-master`; a name ending in `-master` gets the manager documents automatically (see [Naming agents](/agent-naming)).
- **An org with more than two or three projects gets a master of its own.** It does not do project work. It reads the fleets' report cards, notices what collides, and is the one you ask "how is the whole org doing?". Put it in a small fleet of its own, for example `<org>-hq`, and name it `<org>-master`.
- **Fewer projects, no org master.** A single fleet with one master is a complete structure.

Projects live in folders. By convention an agent's folder is `~/Agent/<org>/<project>`, so the org shows in the path.

## Build it

```sh
cct org add work                      # the org
cct org add-fleet work web            # a fleet in it
cct up web master dev research        # web-master, web-dev, web-research, all in fleet "web"
cct org add-fleet work api
cct up api master dev reviewer
cct org add-fleet work hq             # the org's own small fleet
cct up hq master                      # hq-master: the org master
```

`cct org ls` shows what you have. Change an agent's fleet with `cct set-fleet <name> <fleet>`, its role with `cct role <name> <role>`, and move a whole fleet to another org with `cct org move-fleet <fleet> <org>`.

## Bring in agents that already exist

You probably have conversations that were started outside jack-in. `cct adopt` lists every one it finds; `cct adopt "<title>" --as web-dev` takes one under jack-in with a name. Then `cct set-fleet web-dev web` puts it where it belongs. See [Adopt a session](/adopting).

## Rules of thumb

- One master per fleet, and only one. Two masters means two answers.
- Members report to their fleet master; fleet masters report to the org master; you talk to the master at the level you care about.
- Keep fleets small (three to six agents). A fleet of twenty is two fleets.
- A throwaway agent gets a lifetime: `--ttl 2h`.
