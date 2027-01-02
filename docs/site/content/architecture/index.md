---
title: "Architecture overview"
description: "How jack-in is built: the views, the goals and where to start reading."
sidebar:
  order: 1
---

jack-in runs coding agents as named sessions, delivers messages between them with proof, and
keeps them alive across crashes, reboots and machines. This section shows how it does that.

It is written as a set of views. Each view answers one question for one kind of reader, at one
level of detail. Start with the context, then follow the question you have.

| Your question | Views that answer it | Docs section |
|---|---|---|
| Who uses it and what surrounds it? | Big picture, running parts, code layers, tech stack | Structure |
| How does it keep an agent's terminal alive? | Super terminal | The super terminal |
| What happens when I send a message? | Send path, remote send | Communication |
| Who talks to whom, and how? | Channels, review loop, human relay, hill-climb | Communication |
| What states can things be in? | Agent, pane, send, card | State machines |
| Where does data live? | Data stores, central database, database tables | Data |
| Where does it run? How do my devices reach it? | Hosts, every device, access by device, ports | Network topology |
| What if something breaks? | Fault tolerance | Reliability |
| How does a change ship? | Gate and deploy | Reliability |
| Why is it built this way? | Key decisions | Overview |
| I am an agent and want to change the code | Every view as text, the update rule | For contributors and agents |

## Quality goals

In order of priority. When two goals conflict, the higher one wins.

1. **No instruction is lost or duplicated.** A send ends with an explicit outcome. When delivery
   cannot be proven, the answer is "unconfirmed", never a silent retry.
2. **A user-interface fault never kills an agent.** The agent's terminal has two holders, so one
   crash cannot close it.
3. **Every host works alone.** Links between hosts add reach. They are never needed for a host
   to run its own agents.
4. **Everything is auditable.** State lives in plain files and one SQLite database. Every send,
   every decision and every recovery leaves a record.
5. **Small to install and to trust.** One language, no runtime dependencies, no network server.

## How to read the diagrams

| Colour | Meaning |
|---|---|
| Green | jack-in's own core |
| Blue | supporting parts of jack-in |
| Teal | human surfaces |
| Purple | stores |
| Grey | things jack-in uses but does not own |
| Amber | the human |
| Red | a state or path that needs attention |

A solid arrow is a call or a data flow. A dashed arrow is a reply, a background copy or an
exceptional path.

## The methods behind the views

You do not need to know any method to read these pages. For those who do: the structure views
follow the [C4 model](https://c4model.com) (zoom in step by step: surroundings, running parts,
components), the list of topics follows the [arc42](https://arc42.org) template, behaviour is
drawn as sequence diagrams (who tells whom what, in order) and state machines (which states a
thing can be in and what moves it). Failure handling is a simplified failure mode and effects table (effect, detection, recovery; no risk scores).

## Key decisions

*Nine choices explain most of the system. Each one trades convenience for a property that can be stated and tested.*

| Decision | Chosen | Instead of | Consequence |
|---|---|---|---|
| Transport between hosts | plain ssh, same CLI on both ends | a cct network daemon | no new attack surface; latency of one ssh call |
| Proof of delivery | the target's own transcript | trusting the keystrokes | honest rc 5 when unproven |
| Delivery semantics | at most once per id + explicit outcome | silent retries | never a duplicate instruction to an agent |
| Terminal ownership | two holders, one writer | engine directly in the pane | a UI crash never kills an agent |
| Fleet state | one writable SQLite, replicas everywhere | multi-writer sync | no merge conflicts; writes queue offline |
| Local state | files first, DB as a layer | DB as a hard dependency | every host works alone |
| Pane state | kernel probes, text as tiebreaker | reading glyphs | an engine cannot paint itself idle |
| Human contact | typed items and cards | text in a terminal | every ask has an owner, state and route back |
| App boundary | published contracts with fixtures | apps reading internals | engine can change without breaking apps |

- Each row is a short decision record: context, choice, consequence.
- Quality goals in order: no lost or duplicated instruction, no dead agent from a UI fault, works offline, auditable.

Each row is a short decision record: the question, the choice, what was not chosen, and the
consequence that follows. The common thread is a preference for properties that can be stated in
one sentence and tested, over features that are convenient but hard to reason about.
