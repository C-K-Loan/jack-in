---
title: Quickstart
description: "Try cct in a few minutes, starting with the dummy engine and no API key."
---

# Quickstart

## Try it without an API key

The checkout ships a [dummy engine](/engines/dummy) that behaves like a Claude-shaped terminal UI
and costs nothing.

```sh
mkdir -p ~/demo && cd ~/demo               # agents start in ~/Agent if it exists, else here
cct demo --new --detach --engine dummy     # start an agent named "demo"
cct ls
cct send --from me demo "hello"            # says "turn confirmed" when the agent took it
cct peek demo --full                       # its terminal, with your message
cct demo                                   # attach; detach with the tmux prefix, then d
cct kill demo                              # stop it; `cct demo` resumes the same conversation
```

## With a real engine

From a project directory:

```sh
cct dev                             # an agent for this project and the role "dev"
cct api-worker --engine codex       # a named agent on another engine
cct send api-worker "run the tests and report back"
```

## See what is running

```sh
cct who            # managed sessions: live and dormant, with warnings
cct ls             # live, dormant and adoptable
cct top            # live resource view
cct                # on a terminal: the interactive picker
```

## Stop, resume, restart

```sh
cct kill api-worker       # stop the tmux host, keep the mapping
cct api-worker            # later: resume it
cct restart api-worker    # stop and resume in one step
```

## A whole fleet

```sh
cct up myrepo dev reviewer manager       # several roles at once
cct broadcast --fleet myrepo "standup in 5"
cct restore myrepo                       # resume every dormant member
```

`--yolo` turns the engine's permission prompts off for one spawn; `cct yolo forever` does it for
every new spawn, `cct yolo status` shows the setting and `cct yolo off` undoes it.

Next: [Spawn and resolve](/spawn-resolve) and [Send](/send).
