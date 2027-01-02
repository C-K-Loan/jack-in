---
title: "Agent hub"
description: "Ready-made agent roles and teams for jack-in, each with the command that starts it - developers, a project lead, reviewers, researchers and agents that look after your swarm."
---

Copy a command and put your project's name in place of `myrepo`.

## Roles

| Role | What it does | Tags | Start it |
|---|---|---|---|
| **dev** | Builds and fixes. The default: an agent with no other role is a dev. | Everyday | `cct myrepo dev` |
| **master** | Runs a fleet: plans, hands out work, talks to you. | Everyday | `cct myrepo master` |
| **research** | Finds things out and writes them down. | Everyday | `cct myrepo research` |
| **manager** | Keeps one long-lived area running, such as a machine or a site, and answers for it. | Name and brief | `cct myrepo manager --new --brief "You keep the website running and answer for it."` |
| **reviewer** | Reads a change or a report with fresh eyes and says what is wrong. Fixes nothing itself. | Name and brief | `cct myrepo reviewer --new --brief "Review the last commit. Report, change nothing."` |
| **designer** | Look, layout and design review for one area. | Name and brief | `cct myrepo designer --new --brief "Review the layout of the start page."` |
| **fix-a-bug** | One bug, from cause to fix. | Role file | `cct myrepo-fixer --new --role fix-a-bug` |
| **review-a-pr** | Reads a change and says what is wrong with it. | Role file | `cct myrepo-reviewer --new --role review-a-pr` |
| **write-tests-for-a-file** | Tests for one file. | Role file | `cct myrepo-tester --new --role write-tests-for-a-file` |
| **refactor-safely** | Cleans up code without changing what it does. | Role file | `cct myrepo-refactor --new --role refactor-safely` |
| **orchestrator** | Takes in a fleet's tasks, gives each one to a worker, and follows it until there is proof that it is done. For when a master spends its time handing out tasks. | Role file | `cct myrepo-orchestrator --new --role orchestrator --brief "You are the orchestrator of fleet myrepo. myrepo-master decides."` |

`cct roles` lists the roles on your machine.

- **Role file** roles bring a short instruction file, which you pick with `--role`. It gives the agent instructions, not extra rights.
- **Name and brief** roles have no file and no `--role`: they are made by their name and what you tell them; change the brief to fit your task.

## Harness infra roles

Optional agents that look after the swarm itself. Each one starts with a brief you can copy from [Harness infra roles](/harness-infra-roles).

| Role | What it does | Tags |
|---|---|---|
| **Anti-stall manager** | Finds agents and questions that are stuck. | Harness infra |
| **Bottleneck analyzer** | Finds out why the swarm is slow or expensive. | Harness infra |
| **Token usage analyzer** | Shows which agents use the most tokens, and why. | Harness infra |
| **Token leakage master** | Finds what wakes agents that have no work, and proposes the fix. | Harness infra |
| **Skill master** | Keeps the shared skills correct, short and the same on every machine. | Harness infra |
| **Throttle watcher** | Keeps the swarm inside your plan limits. | Harness infra |
| **Hill climber** | Improves one number against a benchmark. | Harness infra |

## Formations

A formation is a team for one project. One command starts all of its agents.

| Formation | Use it for | Agents | Start it |
|---|---|---|---|
| **solo** | One task. | dev | `cct up myrepo dev` |
| **pair** | A change a second agent should read. | dev, reviewer | `cct up myrepo dev reviewer` |
| **crew** | A normal project. | master, dev, research, reviewer | `cct up myrepo master dev research reviewer` |
| **desk** | Questions and reports, no code. | master, research, analyst | `cct up myrepo master research analyst` |
| **studio** | Pages, docs, a demo. | master, designer, dev, writer | `cct up myrepo master designer dev writer` |

More teams: [Formations](/agent-roles#formations). Several projects at once: [Agent hierarchy](/agent-hierarchy). Names: [Naming agents](/agent-naming).
