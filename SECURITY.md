# Security policy

jack-in (the command is `cct`) hosts coding agents in tmux and types into them on your behalf.
Many of those agents run with their permission prompts switched off (`--yolo`), and the dashboard
can send, answer, kill and upload. A flaw here can therefore turn into code running as you. We
take reports seriously.

## Threat model: what cct does and does not protect

**The boundary is your user account, not cct.**

- **Any process running as you is trusted.** It can run `cct` to send text into any agent, read
  its screen, spawn and stop agents, and read or edit the files under `~/.cct`. Every agent is
  such a process, so one agent can instruct another. A message can carry a prompt injection into
  an agent that runs commands without asking.
- **The "human only" checks are not a boundary against a hostile same-user process.** This
  includes the gate on `cct answer` and `cct model`. Such a process can drive the tmux socket
  directly, without cct, in every mode, including the root-proof mode (`scripts/cct_human_proof.py`,
  `cct/humanproof.py`). The checks stop mistakes and record who
  did what. A real boundary needs another user id, or a cell that does not have the tmux and PTY
  sockets.
- **The dashboard has no password.** On Linux it admits a connection from the machine itself only
  from your own user (and the uids or user names in `CCT_DASH_ALLOW_UIDS`), and refuses one whose
  owner it cannot tell. If you run a reverse proxy as another user, list that user there; anyone who
  can use a listed proxy gets in through it. To find the user first, run a while with
  `CCT_DASH_LOCAL_CHECK=report`, which logs what would be refused and serves it anyway, so local
  users are not kept out meanwhile (`off` skips the check). Requests carrying `X-Forwarded-For`,
  `X-Real-IP`, `Forwarded` or `X-Forwarded-Host` are refused in every mode. On systems without
  `/proc` (macOS, BSD) any local account can use the dashboard. It speaks plain HTTP. Do not
  expose it through a proxy or port forward that other people can use.
- **The dashboard listens on loopback only, unless you set `CCT_DASH_TAILNET=1`.** That also puts
  it on this machine's Tailscale address, and there **every device that can reach the port can
  drive your agents**: the page itself carries the token for sending, answering and killing, so
  whoever can open the page can use it. Set it only on a tailnet that holds your own devices and
  nobody else's, and treat a lost phone like a leaked key. A pairing step that keeps this token
  out of the page does not exist yet. The `/api/v1` routes need a paired device token, apart from
  pairing itself and listing or revoking devices from the web page.
- **State directories are private only when new.** The `cct` command creates new state directories
  0700, except two that sandbox cells must reach (the egress socket folder and the folder of the
  shared seccomp profile). The dashboard and plugins do the same for their state directories; the
  sandbox plugin's Windows-side install folders keep their default permissions. An existing directory is
  never changed, and most files follow your umask. `cct doctor` notes a `~/.cct` that group or
  others can write. On a shared machine run `chmod 700 ~/.cct`, unless a sandbox cell or service
  user needs access to it (then `chmod go-w ~/.cct`).
- **cct changes engine configuration.** It marks the start directory as trusted before a spawn
  (so you are not asked), and for Claude installs a hook and, for bypass launches, may accept
  cross-session messages. See [docs/INSTALL.md](docs/INSTALL.md#what-cct-writes). Start agents
  only in directories whose contents you trust.
- **Plugins have full access.** A plugin runs inside cct (and can add routes to the dashboard) and sees every send, spawn and status.
  Enable only code you have read.
- **The kill guard and similar guards are safety nets for mistakes**, not containment.
- **Other hosts you register are trusted** for the ssh commands cct runs on them.

## Reporting a vulnerability

**Do not open a public issue, pull request or discussion for a suspected vulnerability.**

Report it privately through GitHub private security advisories: the repository's **Security** tab, **Report a vulnerability**. There is no security email address.
Read the [threat model](#threat-model-what-cct-does-and-does-not-protect) above first: it says what cct does not protect against.

Please include:

- the cct version (`cct --version`) and how it was installed (`bin/cct`, `cct.pyz`, pip);
- your OS, Python version and tmux version;
- the engine involved, if any (claude, codex, opencode, ...);
- the smallest steps that reproduce it, and what an attacker gains.

What to expect: an acknowledgement, a fix or a written decision, and credit in the changelog if you want it. We ask for coordinated disclosure: please give us time to ship a fix before you publish details. Response times are best effort, set by the maintainer.

## Supported versions

| Version | Supported |
|---|---|
| v0.0.2 | yes |
| v0.0.1 | no, please update |

Only the latest release gets fixes; the table changes with each release.

## Scope

In scope:

- **Sandbox cells** (isolated agent cells: the container/box boundary, the cell user, the seccomp profile, the egress broker and its allowlist, key and secret handling inside a cell). Escaping a cell, widening its network or filesystem access without the human-only audited commands, or reading a secret the cell should not hold.
- **`cct send` and the outbox** (message delivery, replay, the inbound gate, forged sender prefixes, sending into a pane a human is typing in, a message that runs as a command instead of being typed as text).
- **Dashboard authentication and guards** (`dash/`): the local-user check and the own-Tailscale-login restriction, the per-boot `X-Dash` token on every POST from the web page, same-origin and proxied-request refusal, and anything that lets another local user, a web page or another network device send, answer, kill or upload as you.
- **State and credential handling**: files cct writes under its state directory (permissions, symlink or path tricks), and any leak of a key or token into a log, a status line or a message.
- The build and release path (`scripts/build_pyz.py`, the reproducible `cct.pyz`).

Out of scope:

- Anything that needs you to run an agent with `--yolo` and then ask it to do something harmful. That mode is documented as trusting the agent; report it only if cct itself bypasses a boundary it claims.
- Vulnerabilities in the engines themselves (claude, codex, opencode, ...), tmux, podman or the operating system. Report those upstream.
- The limits listed in the threat model above.
- Attacks that need an attacker who already has your user account, or write access to your state directory or to a tree cct is run from.
- Denial of service by a local user on a shared machine, and findings from unconfigured scanners with no working exploit.

## What NOT to post publicly

Until a fix is released, keep these out of issues, pull requests, discussions, logs and screenshots:

- exploit steps or proof-of-concept code for an unfixed flaw;
- keys, tokens, cookies, the `X-Dash` token, or the contents of any secret file;
- `cct doctor` or log output you have not read through for hostnames, addresses, usernames, paths and secrets;
- screenshots of the dashboard showing real agent names, messages or paths.

For ordinary bugs (no security impact), a public issue is fine, but still redact the items above.
