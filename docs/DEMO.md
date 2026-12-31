# The demo: a full run on the fake engine

`scripts/demo.sh` starts two agents, sends messages, looks at the dashboard, stops one agent and wakes
it again. It uses cct's fake engine (`test/dummy-engine`): no account, no model, no network. Run it
from a checkout, in a plain terminal:

```sh
scripts/demo.sh            # removes its throwaway folder at the end
scripts/demo.sh --keep     # keeps the folder and prints where it is
scripts/demo.sh --no-dash  # skips the dashboard step
```

Every step prints what it is about to show, then the real command and its real output.

| Step | Command | What you see |
|---|---|---|
| 1 | `cct doctor` | the read-only host checks |
| 2 | `cct init --human you --root <dir> --yes` | one profile file written |
| 3 | `cct alice --new --detach --engine dummy`, then `bob` | two agents are up |
| 4 | `cct ls` | both listed as live |
| 5 | `cct send --from you alice "..."` | `sent to 'alice' (turn confirmed)` |
| 6 | `cct send --from alice bob "..."` | agents use the same verb to talk to each other |
| 7 | `cct peek bob 8` | bob's terminal tail and the last messages, read only |
| 8 | the dashboard on loopback | the names it lists, `alice, bob`; it is stopped again |
| 9 | `cct kill bob`, `cct ls` | bob is dormant, its conversation kept |
| 10 | `cct send --from you bob "..."` | the send wakes bob and resumes the conversation |

## What it touches

- It sets its own `HOME`, `CCT_DIR`, agent root, engine folders and tmux socket inside one folder
  made with `mktemp -d`, and starts from an empty environment. Your `~/.cct`, your engines' settings
  and your tmux server are not written to.
- At the end it stops only what it started: its own tmux server (by socket name) and the dashboard
  (by its pid), then removes the folder. Nothing is left outside it. A test runs the script on every
  change and fails if anything is written outside the folder.
- **One read you cannot move.** cct reads your account's own `~/.cct/config`, read only, to learn who
  the human is, even when `CCT_DIR` points somewhere else. This is on purpose: if the caller could
  choose it, any process could choose who counts as the human. The demo reads that file and the
  account's session records, and writes nothing there. If you have no `~/.cct`, nothing is read.
  Messages in the demo can name your own session if you start it from inside a cct agent, so run it
  from a plain terminal.

## Recording the demo

A recording (asciinema, screenshots or video) is made under a throwaway user, or in a box with an empty
home, never in your own account: the reads described above and your shell's own prompt, history and
folder names would end up in it.

## Next

With a real engine (installed and signed in by you), the same commands work: replace `--engine dummy`.
See [INSTALL.md](INSTALL.md) and [ENGINES.md](ENGINES.md).
