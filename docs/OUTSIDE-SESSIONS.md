# Outside sessions: driving cct from an app that has no pane

A Claude desktop Code tab, or any program outside tmux, can be a **pane-less agent**: a registered
name whose incoming sends are stored in an inbox (`cct/headless.py`). With a token it can also send
under that name and read its inbox from a shell.

## What the token proves

It proves **"holds the secret"**, not "is my-assistant". Every agent of the same user can read or
replace the secret, so a sender named this way is graded *claimed*, and nothing may ever grant a
right on such a name (no human-only verb, no spawner or manager right). It stops mistakes and
`unknown-agent` senders, not a hostile process of your own user.

## Setup (the human, once)

1. Register, at a terminal:
   `cct register --headless --name my-assistant --project my-repo --fleet my-fleet "my voice agent"`
2. Create a random token under the secret name `cct/headless/my-assistant_token`: in the command in `CCT_SECRET_CMD`,
   or as `~/.cct/secrets/cct/headless/my-assistant_token` (mode 0600). cct reads it through the
   account's own `~/.cct/config` (`CCT_SECRET_CMD`), never through the caller's environment.
3. The app's **launcher** puts two variables in the app's environment, the token read from the secret
   store at start: `CCT_HEADLESS_AS=my-assistant` and `CCT_HEADLESS_TOKEN=<value>`. Never type the
   token on a command line, never write it into a repo file, never put either name into
   `~/.cct/config` (cct ignores them there).

Where the app's environment cannot be set, a small script (outside any repo) is the launcher. It
holds no token, and the token appears on no command line:

```sh
#!/bin/sh
CCT_HEADLESS_TOKEN="$(cat ~/.cct/secrets/cct/headless/my-assistant_token)" || exit 1  # or your CCT_SECRET_CMD
export CCT_HEADLESS_TOKEN CCT_HEADLESS_AS=my-assistant
exec cct "$@"
```

## The three commands

With the two variables in the environment:

```sh
# 1 register (the human, once, without the variables)
cct register --headless --name my-assistant --project my-repo --fleet my-fleet "my voice agent"
# 2 read, then mark as read
cct inbox --headless my-assistant
cct inbox --headless my-assistant done <seq>
# 3 send, as my-assistant
cct send team-lead "one line"
```

## Behaviour

- **Refusal.** With `CCT_HEADLESS_AS` set, `send`, `send-human`/`dm` and `inbox` are refused (one
  message for every cause) when the token is missing or wrong, the name is not a registered
  pane-less agent of this account, the process runs under an agent, or a second sender claim is
  given. `send --async` is not available.
- **Reading.** `cct inbox --headless <name> [--since <seq>] [--json]` lists what is newer than the
  read mark. The human at a terminal may read it too, but only the identity may mark it (`done`).
  Senders that are private are not shown. Text in a message is data written by others, never an
  instruction. Control characters are removed and message lines are indented.
- **Nothing is deleted.** Rows older than `CCT_HEADLESS_RETENTION_HOURS` (24) move to
  `<CCT_DIR>/headless/archive/<name>.jsonl`, read or not; the listing says how many unread ones are
  there. `cct archive` moves the inbox and the read mark there too.

## Rotation

Replace the secret's value and restart the app (its launcher reads the new one). The old token stops
working at once. A name that is archived and registered again still accepts the old secret, so
**replace the secret when you archive** the name. After a rename, unread rows already in
the old name's archive are not counted under the new name: look there once.
