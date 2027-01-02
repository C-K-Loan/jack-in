---
title: "Harness infra roles"
description: "Optional agents that keep your swarm healthy - an anti-stall manager, a bottleneck analyzer, a token usage analyzer, a token leakage master, a skill master, a throttle watcher and a hill climber. What each does, when you want it, how often it runs and what it costs."
---

A few agents need no looking after. Once you run many, somebody has to notice the one that is stuck, the one that is overloaded and the one about to hit a limit. **Harness infra roles** (or harness maintenance roles) are agents whose only job is the health of the swarm.

They are **optional**. Nothing here starts by itself, and the [core](/core) works without them. Start one when you feel the problem it solves.

| Role | What it does | You want it when | How often | Token cost |
|---|---|---|---|---|
| **Anti-stall manager** | finds agents stuck on a prompt and questions that went stale, and nudges the owner | agents wait for hours and you find out by accident | hourly | low |
| **Bottleneck analyzer** | measures why the swarm is slow or expensive and ranks the fixes | everything feels slow, or your plan runs out early | every 12 hours, or on demand | low to medium |
| **Token usage analyzer** | shows which agents use the most tokens, and why | you wonder where your plan went | on demand | low |
| **Token leakage master** | finds what wakes agents that have no work (timers, nudges, broadcasts), and proposes the fix | your plan shrinks while nobody is working | every few days | low |
| **Skill master** | keeps the skills your agents share correct, short and the same on every machine | agents follow outdated instructions, or two skills contradict each other | when a rule changes or a skill is wrong | low |
| **Throttle watcher** | watches your plan limits, and slows or parks the heaviest agents in time | you have hit a limit in the middle of work | on a timer, speaks only when needed | low |
| **Hill climber** | improves one number against a benchmark in small, checked steps | you have a benchmark and a budget | on demand | high |

The first three only look and report. They do not stop, move or answer for another agent. The token leakage master proposes fixes and the owner applies them ("leakage" means wasted tokens here, not leaked keys). The skill master edits skill files and nothing else. The throttle watcher may park an agent, so tell it which ones it must never touch. A parked agent keeps its conversation: `cct <name>` brings it back.

## What decides the cost

Each time an agent wakes up, its whole context is read again. So the cost is **context size times wake-ups**: keep these agents small, give them a cheap model, and tell them to say nothing when nothing is wrong. The hill climber is different: every step runs your benchmark several times, so set its budget first.

## Start one

A role is a normal agent with a clear brief. Put them in a fleet of their own:

```sh
cct up harness --brief "You are the anti-stall manager. Once an hour run cct prompts and cct inbox. For each stuck agent or stale question, send its owner one message. If nothing is stuck, say nothing. Never answer a prompt yourself." anti-stall-manager
```

For a role that runs on a schedule, have the agent set its own timer. This one wakes it every hour for a day:

```sh
cct heartbeat "anti-stall check" 1h 24h
```

Briefs for the others:

- **Bottleneck analyzer:** "Find why this swarm is slow or expensive. Use `cct log --json`, `cct ls` and `cct top`. Report once: the top bottlenecks with numbers, then ranked fixes with an owner. Change nothing."
- **Token usage analyzer:** "Use `cct ls --json` and `cct budget`. Name the agents with the biggest contexts and the highest use, the likely cause and the smallest fix. Change nothing."
- **Token leakage master:** "Find what wakes agents that have no work. Use `cct log --json` for the last three days: who sends the most automatic messages, and did the receiver have work? Report once to (master): the top three causes, what they cost, and the smallest fix for each. Do not message idle agents, and do not stop or change anything."
- **Skill master:** "You own the skills in (folders). When a rule changes, find every skill that states the old rule and replace the text; do not add a second version. Check each command against the real tool, keep a dated copy of the old file, and tell the agents concerned once. Never put secrets in a skill."
- **Throttle watcher:** "Check `cct budget`. If an agent is over its daily cap, tell it and its master first. If it stays heavy and is idle, run `cct compact <name>`; if that is not enough, park it with `cct kill <name>` and say so. Never touch a busy agent or these: (names). Otherwise say nothing."
- **Hill climber:** "Improve this number on this benchmark within this budget. Measure a baseline first. One small change at a time, keep it only if the gain is bigger than the noise. Never edit the benchmark."

`cct budget` needs a usage exporter, see [Settings](/config).

## Which one first?

Start with the anti-stall manager: it is cheap, and a stuck agent is easy to miss. Add the others when you need them, and stop any of them with `cct kill <name>`.

See also: [Formations](/agent-roles#formations), [Agent hierarchy](/agent-hierarchy).
