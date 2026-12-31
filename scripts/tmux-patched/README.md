# Patched tmux 3.4 (control-mode crash, incident 2026-12-18)

Stock tmux 3.4 segfaults in `control_write` when a `tmux -C` client is detaching while another one
is half-identified (upstream #4980, fixed in e5a2a25f; 1508bec9 also stops notifying exiting clients).

- `control-notify-3.4.patch`: the 2-line backport (`CONTROL_SHOULD_NOTIFY_CLIENT`).
- `build.sh`: builds tmux 3.4 + the patch into `~/.local/opt/tmux-3.4-cct1/` (no sudo). `--check`
  lists missing build packages and prints the exact `apt install` line.
- `repro.sh [TMUX_BIN] [SECONDS<=120]`: the race on a private `-L repro-<pid>` socket; exit 0 =
  server survived, 1 = crashed. Never touches the default server.
- Use the binary with `CCT_TMUX_BIN=~/.local/opt/tmux-3.4-cct1/bin/tmux` (env or `~/.cct/config`);
  the running server keeps its old binary until a planned restart.
