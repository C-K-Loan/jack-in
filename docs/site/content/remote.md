---
title: Remote & cross-host
description: "Reach agents on other machines over plain ssh, address them as host:name or name@host, and let cct pick the host for a new agent."
---

# Remote sessions over ssh

cct reaches agents on other machines over **plain ssh**: no daemon, no protocol. `ssh <alias> cct
<same args>` is the whole transport.

```
cct send <host>:<name> "<msg>"     verified send to a remote agent
cct <host>:<name>                  attach to a remote session
cct who <fleet> --host <h>         list a fleet's agents on a remote host
cct hosts check                    probe every configured host
cct ls --host <h>                  that host's agents: from the central database's local copy when
                                   it has any of them, else asked over ssh
```

When the link of a remote attach drops, cct retries and re-attaches the same session. It never
starts one: an agent that was killed, renamed or retired in the meantime is reported as such, and
`cct <host>:<name>` opens it again if you want it. After about two hours of tries it stops.

`<host>:<name>` addressing works anywhere a local name does. Configure host aliases in
`<CCT_DIR>/hosts`. Every ssh call injects `BatchMode=yes` and a short `ConnectTimeout`, so an
unreachable host fails fast instead of hanging.

A typed `host:name` is checked against that file. With any host listed, a host that is not listed
is refused before any ssh, and the message says how to list it. With an EMPTY (or missing) hosts
file there is no list to check against, so the address still goes to ssh, like `--host`.

Another name people type for a listed host counts as listed. Put it in the profile as
`CCT_DASH_HOST_ALIASES=<typed>=<listed host>,...` (the dash reads the same line), or, when it is
what that host calls itself, as `label=<name>` on its line in the hosts file. A pair that names
this host makes the typed name mean this host, unless the hosts file gives that name to another
machine: then the pair is ignored, and cct says so.

### `--host auto`: let cct pick the machine for a NEW agent

```
cct <name> --new --host auto       the awake host with the most headroom; says which and why
```

Opt-in: only a spawn that says `--host auto` is placed this way, and only with `--new` (an existing
agent stays on its host). `CCT_HOST_AUTO_EXCLUDE=alias,alias` names hosts that are off limits:
they (this machine too) are never probed or picked; `--host <alias>` is not affected. The
candidates are this machine plus every alias in `<CCT_DIR>/hosts`;
each remote host is asked once over ssh for its load, free memory and CPU count. Headroom is the
smaller of the free CPU share and the free memory share; a host under 1 GB free is skipped, ties go
to the host running fewer agents. A host that does not answer is asleep or unreachable: it is listed
as skipped and **never woken**. cct prints every host's numbers and the winner; if nobody
qualifies the spawn fails and names `--host <alias>`. The dash's **Machines** tab shows the same
numbers per host from its last poll.

### `@`: the same address, either way round

`@` is accepted anywhere `:` is, and in **either order**: `laptop@dev` and `dev@laptop` both mean
session `dev` on host `laptop`. Which side is the host is decided by your configured aliases, not by
position: exactly one side must match one.

```
cct send dev@laptop "<msg>"           same as  cct send laptop:dev "<msg>"
cct peek dev@laptop                   same as  cct peek laptop:dev
```

If **both** sides name a configured host, or **neither** does, cct refuses and tells you what is
configured. It will not guess which machine you meant. The match is exact: with only `laptop`
configured, `laptop2@dev` refuses rather than being read as `laptop`.

`:` stays the canonical spelling and is **positional**: `dev:laptop` is always host `dev`, session
`laptop`, even when `laptop` is a configured host. Use `:` when you want the exact form, `@` when you
want the forgiving one.

## What the other host needs

- **A login without a prompt.** `ssh <alias> true` must work with no password or passphrase question
  (a key, or an agent that holds it): cct never prompts.
- **`cct` on the PATH of a non-interactive ssh command.** cct runs plain `cct` there. Check it with
  `ssh <alias> 'command -v cct; cct --version'`. If `~/.local/bin` is not on that PATH, add it where
  that shell reads it for non-interactive commands.
- **The right `cct`.** The PROJ map tools install a program of the same name. If that one answers,
  `cct hosts check` says `no-cct ... impostor banner` and exits 3.
- **The same integration contract**, and tmux and the engine installed there.
- **For the way back**, the same again from the other side: its own `<CCT_DIR>/hosts` line for this
  host and a working ssh login to it.

```sh
echo "build-box label=<its hostname>" >> ~/.cct/hosts
cct hosts check                                          # ok  build-box  (cct ..., contract v1)
cct tester --host build-box --new --detach --fleet web --cwd <dir there>
cct send build-box:tester "hello"                        # cct: sent to 'tester' (turn confirmed)
cct peek build-box:tester
cct kill build-box:tester
```

`turn confirmed` means what it means locally: the far host saw the agent take the message.

## Bare names that live on another host

A name this host does not know, which a peer does, is routed there automatically, so `cct send
some-agent "..."` and `cct some-agent` reach it without the `host:` prefix. The host comes from a
small per-host cache of name sets under `~/.cct/cluster/index/<host>.json`, refreshed by the
cheap `cct ls --names` query; on a cache miss cct asks every configured host in parallel before
concluding the name does not exist anywhere. A cached view older than `CCT_CLUSTER_TTL` routes only if
its host still answers and lists the name; if that host does not answer, cct refuses instead of
creating a second agent of the name (use `host:name`, or `--new` for a fresh local one).

Three things it deliberately will **not** do:

- **It never overrides this host.** A name with a local record or a live pane stays local, so
  routing can only ever ADD reach, never redirect a session you already have.
- **It never picks between claimants.** If two hosts carry the name, cct refuses and lists both
  with the age of each view, and `host:name` remains the way to say which one you mean. The cache
  records names, not liveness, so choosing for you would be a guess about which session receives
  your message.
- **It never re-sends an unconfirmed message.** A routed send that the far end REFUSES (rc 3)
  is retried once elsewhere only if that host answers that it no longer has the name, and the one
  elsewhere is on record in the same fleet. Otherwise it may be a different agent, and cct
  refuses and names the hosts. An rc-5 outcome is not retried: the message may already be in
  that pane.
- **It never follows a name to another agent.** A bare name with a record here (asleep or
  archived) goes to a peer only when the fleets do not differ; for a private fleet they must be
  known to be the same. `<this-host>:foo` always means the one here.

`cct foo --engine codex` (or any flag that shapes a new session) is read as an instruction to
CREATE and is never routed.

| knob | default | effect |
| --- | --- | --- |
| `CCT_CLUSTER` | on | `off` reverts to pure-local resolution: the single rollback for all of the above |
| `CCT_CLUSTER_TTL` | `900` | seconds a cached view may route a name; older, the host must answer and still list it |

With no hosts configured (`~/.cct/hosts` absent or empty) none of this runs: no ssh, no cache, no
new files.

## Safety and robustness

- A hostile remote name or message body is shlex-quoted as a single token, never shell-split or
  parsed as an ssh option.
- With ssh multiplexing off, cct injects `ControlMaster=no ControlPath=none`; with it on (the default
  outside tests) `ControlPath` is the socket of a live cct-owned master, so a persistent master the
  user started can never inherit and hold cct's captured pipes (which would hang the command). Combined
  with `stdin=DEVNULL` on the non-interactive path, remote calls always complete.
- A remote handshake checks the peer's **integration contract**: a same-contract version skew just
  warns (once per host per day); a genuinely different contract is refused loudly.

## Cross-host attribution (the `@`-asymmetry)

A remote send attributes the **origin** at the sending host: the target pane shows `[from
<session>@<host>]` (the host label comes from `CCT_HOST`, defaulting to the hostname). This rides a
`--from` flag and is **pane-only**: the remote's bus record still logs the RAW message.

This is where `@`-in-addresses came from. Attribution has always written `<session>@<host>`, so an
agent reading a `from` field and addressing it back was typing the one shape addressing refused,
which is why `@` addressing accepts the name-first order rather than only the host-first one. The
old asymmetry (`host:` for destination, `@host` for source) survives only in `:`, which stays
positional; `@` now reads the same in both places.

## Human channel

`cct send-human` never relays: it writes the local bus row and a typed Inbox item the dash reads.

The wider picture (moving agents, queued sends, handing over files) is in
[Cross-host fleets](/model/cross-host-fleets).
