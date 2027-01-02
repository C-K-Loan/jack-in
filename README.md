# jack-in

**Jack into your harness. Let it jack into you.**

**A distributed multi-harness. Claude Code, Codex and nine more, each in a named tmux session, across your machines over plain ssh, run as one swarm.**

- **Fleets.** Group or tag agents, message a whole fleet at once, one report card per fleet, written by its manager.
- **Voice.** Dictate in the dashboard. Speech-to-text stays on your own machines. Tick "review before send" to read the text before it goes.
- **Hyperspace (coming, not in 0.0.1).** Develop in Hyperspace: your agents and their work as a grid of workspaces on a TV or in VR, controlled with an Xbox controller.

jack-in runs each agent as a named session in tmux. Send one a message by name and know whether it arrived. Peek at what it is doing, stop it, resume it. The command is `cct`.

## Why

One agent in one terminal is easy. Six of them, across a few windows and machines, is where things slip: which one got the instruction, which one is stuck, which one has been waiting an hour for your answer.

jack-in gives every agent a name and keeps the thread. More agents. Fewer loose ends.

## Jack in, both ways

**You jack into your agents.** Attach, send, peek and resume, all by name.

```sh
cct send demo "hello"
cct peek demo
```

**Your agents jack into you.** When one needs a decision, hits a blocker or wants you to look at something, it puts it in your inbox. With the optional dashboard you answer right there, and the reply goes back to the agent.

That loop is the whole idea: you, your harness and your agents, working as one system.

## Know before you plug in

jack-in types into agents that act on your machine. With `--yolo` they run commands without asking. It also writes to your engine's configuration, and it is not a sandbox: there is no security boundary between processes of one user.

cct adds no `--yolo` unless you ask for it. Whether an engine then asks before it acts is up to the
engine and its settings: `pi` never asks. Read [SECURITY.md](SECURITY.md) before real work.

## Install

Linux, Python 3.10+, tmux 3.2+. macOS and Windows are not verified. You install and log in to the
engines yourself.

Version 0.0.2 is one file, `cct.pyz`. In an empty folder, download it, compare its SHA-256 with
`SHA256SUMS` and with the line in the release notes:

```sh
curl --proto '=https' -fLO https://github.com/C-K-Loan/jack-in/releases/download/v0.0.2/cct.pyz && curl --proto '=https' -fLO https://github.com/C-K-Loan/jack-in/releases/download/v0.0.2/SHA256SUMS && curl --proto '=https' -fL -o release-notes https://github.com/C-K-Loan/jack-in/releases/tag/v0.0.2 && h=$(sha256sum cct.pyz | cut -d' ' -f1) && grep -qxF "$h  cct.pyz" SHA256SUMS && grep -qF "cct.pyz sha256 $h" release-notes && echo "ALL-THREE-OK $h"
```

No `ALL-THREE-OK`: stop, do not install. Then, in the same folder:

```sh
mkdir -p ~/.local/bin && install -m 755 cct.pyz ~/.local/bin/cct   # ~/.local/bin must be on PATH
cct --version
```

Do not install it from a package index by name. From a source checkout instead:
[docs/INSTALL.md](docs/INSTALL.md).

## First run

No model, no account, no API key: `dummy` is a fake engine that only echoes.

```sh
cct doctor       # read-only check of this machine
cct init         # writes ~/.cct/config once
cct selfcheck    # starts a fake agent, sends one message, stops it: GREEN or RED
cct demo --new --detach --engine dummy
cct send demo "hello"
cct peek demo --full
cct ls
cct kill demo
```

Then a real agent, in your project folder:

```sh
cct builder --new --detach --engine claude --brief "fix the failing test"
cct builder          # attach (or resume it after `cct kill builder`)
```

A send to a stopped agent wakes it.

## Inbox and dashboard

Agents post questions, reviews and blockers with `cct inbox post` (Claude Code, Codex and opencode
also get these as tools). `cct inbox` lists them in a terminal. To answer in place, run the
dashboard. It needs a source checkout:

```sh
git clone --branch v0.0.2 https://github.com/C-K-Loan/jack-in cct-src && cd cct-src
CCT_DASH_BIND=1 CCT_DASH_PORT=8765 python3 dash/app.py    # then open http://127.0.0.1:8765
```

It has **no login**: keep it on loopback and off shared machines.

## Fleets

A fleet is a named group of agents and belongs to an org (`cct org add <org>`, then
`cct org add-fleet <org> <fleet>`). With a `web` fleet set up:

```sh
cct lead --new --detach --engine claude --fleet web --role master
cct builder --new --detach --engine codex --fleet web
cct broadcast --fleet web "commit what you have"
cct fleet-report show --fleet web
```

`lead` is the fleet's manager: it keeps the fleet's one report card with `cct fleet-report set`.

## Other machines

Over plain ssh: install cct on each, list your ssh aliases in `~/.cct/hosts`, then address agents
as `host:name` (`cct send host:name "hello"`). See [remote](docs/site/content/remote.md).

## Voice

Optional. Speech-to-text is a separate service (faster-whisper, needs `ffmpeg`) that you run on
your own machine, and `~/.cct/voice.json` points the dashboard at it. By default, stopping a
recording sends it; tick "review before send" to check the text first. Setup: the header of
[cct-stt.service](dash/voice/cct-stt.service) and [dash/voice](dash/voice/README.md).

## Engines

`claude`, `codex`, `opencode`, `vibe`, `gemini`, `qwen`, `pi`, `goose`, `aider`, `crush`, `agy`, and
`dummy` for trying things out. `cct engines` shows which are installed and signed in.

Not every engine is equal. For some, cct finds your message in the engine's own history; for others
it can only see the screen go busy. `crush` cannot resume. The table is in
[docs/ENGINES.md](docs/ENGINES.md).

## Safety

**The boundary is your user account, not cct.** Any process running as you can type into your
agents, read their screens and edit `~/.cct`, so one agent can instruct another. Checks that only
you may answer a prompt or switch a model stop mistakes, not a hostile process. For code you do not
trust, use [a cell](docs/ISOLATION.md): its own user and
container, set up from a source checkout. Full threat model:
[SECURITY.md](SECURITY.md).

Found a vulnerability? Report it privately, as [SECURITY.md](SECURITY.md#reporting-a-vulnerability)
says. Do not open a public issue.

## Uninstall

```sh
cct uninstall           # lists what it would change; changes nothing
cct uninstall --apply   # does it; only you may run this, not an agent
```

Stop your agents first. It deletes none of your data: it moves `~/.cct` into `~/.cct-removed-<UTC>/`
with a file that says how to undo. What it leaves behind is listed in
[docs/INSTALL.md](docs/INSTALL.md#removing-cct).

## More

[Install](docs/INSTALL.md) · [Engines](docs/ENGINES.md) · [Demo](docs/DEMO.md) ·
[Reference](docs/REFERENCE.md) · [Settings](docs/CONFIG.md) · [Plugins](docs/PLUGINS.md) ·
[Contributing](CONTRIBUTING.md) · [Third-party material](THIRD-PARTY.md)

**Licence: MIT**, see [LICENSE](LICENSE).
