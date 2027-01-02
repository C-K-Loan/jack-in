---
title: "Install jack-in"
description: "The short way: have one coding agent installed, give it the jack-in skill, and let it do the rest."
---

## What you need

**One coding agent, installed and signed in.** Claude Code, Codex, OpenCode, Vibe, Gemini or any other engine on the [engines list](/engines). That is the only thing you have to bring. jack-in itself needs Python 3.10 or newer and tmux 3.2 or newer on Linux; your agent checks both and tells you if one is missing.

## Three steps

1. **Pick a harness.** Whichever coding agent you like best. Run `cct engines` later to see which ones are installed and signed in.
2. **Install it** and sign in, the way its own documentation says.
3. **Give your agent the skill.** The jack-in skill, `install-cct`, tells your agent how to install jack-in. It is a short text file (read it first if you like: it is about twenty lines). For Claude Code:

   ```sh
   mkdir -p ~/.claude/skills/install-cct
   curl --proto '=https' -fsSL https://github.com/C-K-Loan/jack-in/raw/v0.0.2/skills/install-cct/SKILL.md -o ~/.claude/skills/install-cct/SKILL.md
   ```

   Then tell your agent: **"install jack-in"**. Another agent? Tell it: "Read https://jack-in.sh/install-for-agents and follow it exactly", which is all the skill says.

That is the whole job. The agent then:

- tells you what it is about to run and what it changes, and **waits for your yes** before every step that writes anything;
- downloads jack-in, and installs it **only if the file's checksum matches in two places**;
- runs a read-only check of your machine and a self-test with a fake agent that needs no account;
- shows you the result: green or red.

It never uses `sudo`, never pipes a download into a shell, never changes another tool's settings, and stops and tells you if its instructions ask for anything beyond installing jack-in.

## Then

```sh
cct demo --new --detach --engine dummy
cct send demo "hello"
cct peek demo
```

To bring in conversations you already have, see [Adopt a session](/adopting). To arrange your agents into orgs and fleets, see [Agent hierarchy and structure](/agent-hierarchy). To start a ready-made set of agents, see [Formations](/agent-roles#formations).

## Rather do it by hand?

You really want to do it manually? Here is the full guide: [Install, the nitty-gritty way](/install-manual).
