---
title: "Adopting sessions into {{product}}"
description: "Bring an agent that was started outside {{product}} under {{product}}, so you can message, peek at, stop and resume it by name."
---

Some of your agents were not started by {{product}}: a `claude` you opened in a plain terminal, a Codex chat from yesterday. **Adopting** gives such a conversation a name and puts it under {{product}}, so everything else works on it: `cct send`, `cct peek`, fleets, the dashboard, `cct kill` and resume.

Adopting starts no second copy of the conversation. An agent that {{product}} already owns is never adopted again.

## See what can be adopted

```sh
cct adopt
```

Lists the conversations {{product}} does not manage yet. It changes nothing.

## Adopt one from outside

```sh
cct adopt "fix the parser" --as parser-dev
```

Pick a conversation by its id or its title, and give it a name with `--as`. If the conversation is still running somewhere else, quit it first, or add `--i-quit-it` to say you have. From then on, `cct parser-dev` attaches or resumes it.

## Adopt the session you are in

An agent can adopt itself:

```sh
cct adopt --self --as parser-dev [--fleet web]
```

The agent runs this inside its own conversation. It records the conversation under that name, starts nothing and types nothing. Inside tmux the session takes the name; outside tmux it tells you to quit and run `cct parser-dev`. This works for Claude Code and Codex (the others are refused). The conversation's own id is checked against the engine process above the caller, so a made-up id is refused. On a host with private fleets add `--fleet`.

## Give an agent the skill

The repository's `skills/` folder holds Claude Code skills that teach an agent how to use {{product}} (see [Skills](/skills)). Today `install-cct` installs {{product}} and asks you first; it does not adopt. Adopting is a command the agent or you run, as above.


See also: [`cct adopt`](/reference/spawn#cct-adopt), [Fleets and tags](/fleets-tags).
