---
title: "Security"
description: "Every security feature and option of jack-in in one place - what is protected by default, what you can lock down further, and what jack-in does not protect you from."
---

jack-in types into coding agents for you, and many people let those agents run without asking for permission. That makes security worth a page of its own. This one is blunt about the limits first, then lists every option.

## The one thing to know

**The boundary is your user account, not jack-in.** Any program that runs as you can talk to your agents, read their screens and read `~/.cct`. Every agent is such a program. So:

- Checks such as "only a human may do this" stop mistakes and record who did what. They do not stop a program that is out to get around them.
- A message can carry instructions that trick an agent (prompt injection). An agent that never asks for permission will act on them.
- For code or content you do not trust, use a real boundary: a [sandbox](/security/sandbox), another user account or another machine.

## Safe by default

| Out of the box | Why it matters |
|---|---|
| No port faces the internet, and the dashboard listens only on your own machine | nobody else can reach it |
| On Linux, the dashboard only lets in your own user | other accounts on the machine are refused |
| All [plugins](/plugins) are off | no extra code runs until you name it |
| Agents keep their own permission prompts | they ask before they act, unless you start them with `--yolo` or turned on `cct yolo forever` |
| Folders jack-in creates for its state are private to you | other accounts cannot read them |
| Text from agents is never shown as a web page in the dashboard | a message cannot run code in your browser |

## Every option

### Installing

| Option | How | More |
|---|---|---|
| Check the download | compare the file's SHA-256 with `SHA256SUMS` and with the release notes | [Manual install](/install-manual) |
| See what it changes on your machine | read the list before you install | [Manual install](/install-manual) |
| Check the setup | `cct doctor` | [Doctor](/doctor) |

### What agents may do

| Option | How | More |
|---|---|---|
| Keep permission prompts on | do not use `--yolo`; `cct yolo status` shows the setting, `cct yolo off` ends it | [Commands](/reference/organize#cct-yolo) |
| Reserve actions for a person | built in: answering an agent's prompt, switching its model, opening up a sandbox | [The human gate](/model/human-gate) |
| Stop agents from killing the wrong process | built in for Claude agents | [Kill guard](/model/killguard) |
| Limit memory, CPU and process count | `cct org set-limits <org> mem=8G cpu=400% pids=4000` | [Commands](/reference/organize#cct-org) |
| Use the engine's own command sandbox | `cct org set-sandbox <org> on` | [Commands](/reference/organize#cct-org) |
| Seal an agent off completely | the jack-in sandbox | [Sandbox](/security/sandbox) |

### Who can reach your agents

| Option | How | More |
|---|---|---|
| Dashboard on this machine only | the default | [Dashboard](/dashboard#who-can-open-it) |
| Dashboard on your private network | `CCT_DASH_TAILNET=1`. **Every device that can reach the port can then control your agents**, so use it only on a network with nobody else's devices | [Network topology](/architecture/network) |
| Let another local user in, such as a reverse proxy | `CCT_DASH_ALLOW_UIDS`. Anyone who can use that proxy gets in through it | [Dashboard](/dashboard#who-can-open-it) |
| Keep other sites from framing the dashboard | the default; `CCT_DASH_FRAME_LOCK` allows one | [Dashboard](/dashboard#framing-the-dashboard) |
| Show one agent's chat in your own web app | `cct widget allow <address> <agent>`, one app and one agent at a time | [Dashboard](/dashboard) |
| Other machines | over ssh, only hosts you registered. They are trusted for the commands jack-in runs there | [Fleets across machines](/model/cross-host-fleets) |

The dashboard has **no password**. On macOS it cannot tell local users apart, so do not run it on a shared Mac.

### Privacy

| Option | How | More |
|---|---|---|
| Hide a fleet's text from other agents and the dashboard | `cct org set-private <org> --fleet <fleet> on` | [Privacy](/privacy) |
| Keep a fleet out of transcript backups | off by itself for private fleets; `cct org set-backup` for others | [Privacy](/privacy) |
| Close `~/.cct` on a shared machine | `chmod 700 ~/.cct` | [Manual install](/install-manual) |

Private does not mean encrypted: messages and transcripts are plain files that your account can read. Do not send passwords to agents.

### Seeing what happened

| Option | How | More |
|---|---|---|
| Every message between agents | `cct log` | [Message log](/message-log) |
| Who switched a model, and why | `cct model --log` | [Commands](/reference/messaging#cct-model) |
| Check that the history was not damaged | `cct verify` | [Commands](/reference/inspect#cct-verify) |
| Errors | `cct errors` | [Commands](/reference/inspect#cct-errors) |

These files belong to your account, so a hostile program running as you could change them.

### Plugins

A plugin has the same access as jack-in itself. Switch on only code you have read. A plugin folder that other users could change is refused. Plugins for sandboxing are in the [Plugin hub](/hub/plugins) under Security.

## If you are really careful

1. Give agents their own user account, or better, their own machine.
2. Leave permission prompts on.
3. Keep the dashboard on this machine only.
4. Put anything that reads untrusted content in a [sandbox](/security/sandbox), and allow only the addresses it needs.
5. Set limits on memory, CPU and processes.
6. Run `cct doctor` after every change, and install updates: only the latest release gets fixes.

## How it is built

The pictures and details are in the architecture pages:

- [Network topology](/architecture/network): machines, devices, ports, and what is reachable from where
- [Structure](/architecture/structure): the parts of jack-in and how they connect
- [Communication](/architecture/communication): the path of a message, step by step
- [Data](/architecture/data): which files exist and who writes them
- [Reliability](/architecture/reliability): what happens when something fails

## Report a problem

Found a hole? Please do not open a public issue. On GitHub, use the repository's **Security** tab and **Report a vulnerability**. The full threat model is in `SECURITY.md`.
