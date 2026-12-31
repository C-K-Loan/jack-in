# notes-sync

A user timer that copies `NOTES.md`, `HANDOFF.md` and `CLAUDE.md` of one agent's folder to the same
user's folder on a second host every 10 minutes, for a twin of that agent there. One way only.

## What it does

- **Nothing is deleted.** A file that is missing or refused at the source stays as it is on the
  other side. A changed file's previous copy is COPIED to `.history/<name>.<UTC>.<random>` before
  the new one is renamed into place. History grows without bound, on purpose (worst case: three
  files of 1 MiB changing every run, 432 MB a day); its size is in `LAST-SYNC`.
- **`CLAUDE.md` lands as `CLAUDE.from-<tag>.md`**, so that the reader does not load a stale copy as
  its own instructions. `AGENTS.md` and `.claude` are never in the list.
- **No links.** Both folders and every file are opened without following a link; a symlink, a
  second hard link, a non-file, another owner, more than 1 MiB or non-UTF-8 content is refused.
  A file that changes while it is read waits for the next run.
- **`LAST-SYNC`** in the destination folder says when a run was last good, the sum of each copy,
  what the source side said of it and the history's size. **Read it first**: an old time means the
  notes are old.
- **Quiet** when nothing changed: one log line per copy. A refusal or an unreachable host is a
  journal line per run and a failed unit; the next run is the retry.

## Known limit

A file matching one of cct's token shapes (`cct.payloadgate.TOKEN_SHAPES`) is not sent; the log
names file, line and kind, never the value. This is a net for tokens of a known shape, **not proof
that a file is clean**: a password in a sentence passes, and the stored secret values are not looked
for. It is acceptable between two machines and folders of the same user. **Do not widen it to a
third place on the strength of this check.**

## Install (on the source host, as its user; the other host must work with `ssh -o BatchMode=yes`)

`~/.config/notes-sync.json` holds every name; nothing of your setup belongs in the repo:

    {"host": "twinhost", "source": "~/work/agent", "dest": "work/agent/from-main", "tag": "main"}

`dest` is relative to the home folder there, and its parent must exist. Then, with `ROOT` the cct
checkout:

    mkdir -p ~/.config/systemd/user
    sed "s|@CCT_ROOT@|$ROOT|" $ROOT/etc/notes-sync/notes-sync.service > ~/.config/systemd/user/notes-sync.service
    cp $ROOT/etc/notes-sync/notes-sync.timer ~/.config/systemd/user/
    systemctl --user daemon-reload
    systemctl --user enable --now notes-sync.timer

Log: `journalctl --user -u notes-sync`.
