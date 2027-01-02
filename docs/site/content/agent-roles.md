---
title: "Agent roles and formations"
description: "The role profiles jack-in ships, which names count as managers, and ready-made sets of agents for a project."
---

A role decides which documents a new agent reads first. Pick one with `--role`; list them with `cct roles`.

```sh
cct reviewer --role review-a-pr --brief "review change 42"
```

## The shipped profiles

| Role | When you get it | Documents it reads at start |
|---|---|---|
| `dev` (the worker) | the default | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md) |
| `master` | picked for a manager name | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md) |
| `research` | picked for a research or scout name | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md), [research role](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/research.md) |
| `fix-a-bug` | `--role fix-a-bug` | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md), [fix-a-bug recipe](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/fix-a-bug.md) |
| `refactor-safely` | `--role refactor-safely` | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md), [refactor-safely recipe](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/refactor-safely.md) |
| `review-a-pr` | `--role review-a-pr` | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md), [review-a-pr recipe](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/review-a-pr.md) |
| `write-tests-for-a-file` | `--role write-tests-for-a-file` | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md), [write-tests-for-a-file recipe](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/write-tests-for-a-file.md) |
| `orchestrator` | `--role orchestrator` | [agent cheat sheet](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/cct-agent.md), [orchestrator role](https://github.com/C-K-Loan/jack-in/blob/v0.0.2/etc/roles/orchestrator.md) |
| `empty` | throwaway agents | nothing |

The role comes from the last word of the name, so name a researcher `myrepo-research`, not `myrepo-researcher`. For a recipe, spawn it by hand: `cct myrepo-reviewer --new --role review-a-pr`.

There is no separate security role; `review-a-pr` includes a security pass. Starting helpers is a skill, not a role.

## Skills per role

No role loads a skill of its own. A role only picks the documents above. The bundled skills are the same for every role, once installed: [cct-send](/skill-hub#cct-send), [cct-inbox](/skill-hub#cct-inbox), [cct-agent-status](/skill-hub#cct-agent-status), [cct-spawn](/skill-hub#cct-spawn), [install-cct](/skill-hub#install-cct). See the [Skill hub](/skill-hub) for what each does.

## Manager roles

`manager`, `master`, `lead`, `architect` and `co-manager` count as manager roles. Making an agent that is not a manager into one is for the human only. See [`cct role`](/reference/organize#cct-role).

## Your own roles

Put a `roles.json` file in the cct folder, for example `{"master": ["~/notes/team-rules.md"]}`. A profile with the same name replaces the shipped one.

## Formations

A **formation** is a set of agents that work well together on one project. {{product}} does not need a special command: `cct up` spawns one agent per role word, all detached, in one fleet.

```sh
cct up myrepo master dev research reviewer
```

This starts `myrepo-master`, `myrepo-dev`, `myrepo-research` and `myrepo-reviewer`. The fleet is named `myrepo` unless you pass `--fleet`. Add `--engine`, `-m`, `--brief` as for any spawn.

### The default structure

One manager runs a fleet. It sets work, keeps the fleet's report card (`cct fleet-report set`) and is the one who talks to you. Members do the work: developers, a reviewer, a researcher. Larger fleets add a gate that checks changes before they merge and a comms agent that talks to you and to other fleets. Members tell the manager what is stuck; the manager tells you.

A **bottleneck tracker** completes the default fleet: one agent that is not part of any task. Every 12 hours or so it looks at where the fleet loses time (agents waiting on an answer, the same blocker twice, a gate that is always red, work queued behind one slow member), checks the numbers rather than guessing, and proposes one or two changes to the manager and to you. It follows a bottleneck-optimization skill and changes nothing itself. Name it `<fleet>-bottleneck` and wake it on a schedule, for example with [`cct heartbeat`](/heartbeat).

### Named formations

| Formation | Members | Use it for |
|---|---|---|
| **solo** | `dev` | one task, no overhead |
| **pair** | `dev` `reviewer` | a change that should be read by a second agent |
| **crew** | `master` `dev` `research` `reviewer` | a normal project: someone plans and answers you, someone builds, someone looks things up, someone checks |
| **desk** | `master` `research` `analyst` | questions and reports with no code |
| **studio** | `master` `designer` `dev` `writer` | something people will look at: pages, docs, a demo |
| **full fleet** | `master` `architect` `dev` `designer` `research` `reviewer` `gate` `comms` `docs` `bottleneck` | a long project with several lanes |
| **hill-climb** | `manager`, `optimizer`, `cheat detector` (the anti-cheat role); your master is the owner | making a score better without overfitting it: measure, change, check for cheating, then one final run |
| **organization** | one `hq` master for the org, then per fleet: `master` + its members | several projects under one roof; each fleet has a master and the org has one above them, see [Agent hierarchy and structure](/agent-hierarchy) |

```sh
cct up myrepo dev                                       # solo
cct up myrepo dev reviewer                              # pair
cct up myrepo master dev research reviewer              # crew
cct up myrepo master research analyst                   # desk
cct up myrepo master designer dev writer                # studio
cct up myrepo hillclimb-manager hillclimb-optimizer     # hill-climb; the cheat detector starts fresh, see below
cct up hq master                                        # organization: the org master; add a fleet and `cct up <fleet> master dev` per project
```

**Hill-climb** has three roles, each with the [hill-climb](/skill-hill-climb) skill (not bundled: copy it from that page):

| Role | What it does | Skills |
|---|---|---|
| **manager** | runs the loop: charter, scorecard, ledger, baseline, confirmations, final run | [hill-climb](/skill-hill-climb) |
| **optimizer** | proposes small generic changes and checks each one; one per iteration | [hill-climb](/skill-hill-climb) |
| **cheat detector** | reads the diff, logs and scorecards and gives a verdict per change; starts fresh for every audit, without the optimizer's reasoning | [hill-climb](/skill-hill-climb) (its cheat checks) |

Start every cheat detector new: `cct myrepo-detector --new --detach --brief "audit the diff in ..."`, or as a subagent of the manager.

Every member starts empty-handed except for the role documents. Give them work with `cct send`, or start them with `--brief`.

## Related

- [Start agents](/spawn-resolve)
- [Skill hub](/skill-hub)
