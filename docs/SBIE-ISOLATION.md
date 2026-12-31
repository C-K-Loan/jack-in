# Windows sandbox (Sandboxie): what the isolation is, and what it is not (free Sandboxie-Plus, no supporter cert)

Install flow: an unknown installer is staged, hashed, checked (Check-Untrusted; `check_failed` / `needs_review_ok` always carry the reason, and a REVIEW names the marker `<item>.<sha256>.ok` the user creates (the sha256 is over the WHOLE staged item, every path, size and content, so a changed payload beside the same setup.exe needs a new OK; `.fc-ok` markers use the same hash) plus a `.review.txt` beside it), and run FIRST in **Windows Sandbox** (survivors = running descendants of the installer + other late starters not on the signed Windows Sandbox allowlist at the top of `plugins/sbie/etc/firstcontact.ps1`; survivors are re-scanned for up to 10 s and only the final scan counts; an orphaned signed `conhost.exe` with no living console client is listed as `ignored: orphan conhost` and not counted; `first_contact_dirty` lists `survivor_paths`)
(a disposable VM, no network, stage read-only). Only a clean report unlocks the Sandboxie run. The report is a
heuristic: malware inside that VM can lie in its own report, so "clean" means "nothing alarming", not proof. The report's
nonce does not change that: it ties the report to this run, but the installer runs in the same guest with the same rights and
can read `C:\Guest\nonce.txt`, so a setup written against this scheme can write a clean report first. First contact catches
generic malware, it is NOT a gate against a targeted one. Nothing inside the guest can fix that; what holds against a
targeted setup is the box (no network, closed paths), not the report.

Per-box network control without a certificate is **Windows Firewall rules per exact exe path** (W0's
`New-CellFirewallRule.ps1`, in+out block), added by boxd for the installer and every exe, for both the
Sandboxie-visible path and the copy under `D:\Sandbox\Cell_nn\drive\...`.

What a boxed process can still do:
- **Loopback is not filtered by Windows Firewall.** It can talk to anything listening on the host's 127.0.0.1 (a streaming host's UI,
  local web UIs, the app launcher). We close only what is reachable by name: boxd's pipe, the ssh-agent and Tailscale
  pipes, the app launcher's pipes and the ViGEm device (ClosedIpcPath/ClosedFilePath in `Cell.ini.template`).
- It shares the kernel and the interactive desktop: it can poll keys and capture the screen (hence the idle gate).
- A rule is per exact path: an exe the installer drops and starts from a path boxd never ruled has no rule. boxd rules
  the exes it finds after install and again at every `launch`; `ForceFolder` pulls a stray start back into its box.
- DNS/other-process networking: a boxed process can ask a non-boxed helper on the machine to connect for it.

## The idle gate and the UIA worker (RC7 live-test fixes)

The idle gate reads the REAL files infra's tasks write on the Windows host; a missing or unreadable one is `busy` (`<name>_unknown`):
- **pad**: `C:\ProgramData\cct-box\controllers\activity.txt` (written by the host's own pad task), one line per pad
  `<id>|lx|ly|rx|ry|buttons`, no timestamp. Busy = file modified within 15 min AND a stick off the 0.10 deadzone or a button down.
- **gopher**: the last `gopher -> ON|OFF (manualOff=..., game=...)` line of `controllers\gopher-watch.log`; a non-empty `game=` is busy.
  `game=cell <exe>` (a box app in the foreground, boxd's own) is ignored so boxd cannot lock itself out.
- **stream**: the streaming host's log (path in `sbiewinui.py`), the last of `New streaming session started` / `CLIENT CONNECTED` /
  `CLIENT DISCONNECTED` wins (the RTSP port is not a marker: the stream is UDP).
- **input** uses one clock (GetTickCount64 against `LASTINPUTINFO.dwTime`, 32-bit wrap), so there are no phantom `input_abort`s.

The UIA worker runs at **Medium** integrity as the boxd user (PowerShell cannot start at Low IL), in a Job object: kill-on-close,
768 MiB, 12% hard CPU cap, and after its first compile no child process. The Job sets **no UI restrictions**: on the host
any one of them (clipboard read/write, display settings, exit windows) cut the worker off from the boxed app's windows (empty `ui`,
`worker_failed` on `shot`), so the clipboard etc. are not limited here. `worker_failed`
carries `detail` and `why` (exit code + last stderr line). `act_failed` with `no_pattern` carries a `hint`; `invoke` on a menu item
that only expands expands it; any other exception of a pattern is `detail: failed`. `shot` is DPI-aware (PerMonitorV2), so it is not cropped.

## Input guard when nothing is driven (R2D-1) and no console window (R2E)

`input_abort` acts only on a Cell box that has processes (`api.procs(box)`, or unreadable = occupied): an empty box is not
terminated and nothing is logged, so a user busy on the host with no box in use costs nothing (live log: `Start.exe /terminate` 4-5x per
second, 1084 audit lines in 8 min). A driven box is terminated once; the audit line is rate-limited to one per 60 s with
`count`. An in-flight `ui`/`act`/`key`/`shot` still aborts at once on real input (`InputAbort`, unchanged), and the
`user_busy:input` gate is unchanged.

The `CCT-Boxd` logon task runs `pythonw.exe` (no console, so no window flashes on the user's screen). With no console streams
boxd appends stdout/stderr to `boxd.log` in its data dir; its own console children start with `CREATE_NO_WINDOW`.

## Input that boxd itself causes (RC12 round 2)

The guard (`input_abort`, 15-min busy) reads `GetLastInputInfo`, which moves for ANY input, injected or not. Two things of boxd's
own move it, and both are excused in the tracker, bounded:
- **`act` on a classic Win32 control** (UIA ExpandCollapse/Invoke/... on Notepad's File menu goes through the MSAA proxy, which
  synthesizes input). Each `act` except `set_text` runs inside `tracker.injecting()`: only the call itself, plus the usual
  50 ms / 150 ms slack. Input before the call or after it is the user's; `set_text` is not excused.
- **A Windows Sandbox first contact that boxd started.** During the run, input that arrives while a Windows Sandbox window
  (`WindowsSandbox*.exe`) is the foreground window is the sandbox's; input while ANY other window is foreground is still the user's
  (`input_abort`). Not distinguishable from `GetLastInputInfo`: who made the input (so the user typing into the sandbox window itself
  counts as the sandbox's), and mouse movement while the sandbox window stays foreground. `vmmem` has no window and is never
  foreground, so it is not a signal. A low-level hook (the injected flag) would separate them: a follow-up.

## ActivityWatch presence heartbeat during input actions (`aw`)

boxd's input-sending actions (`ui`, `act`, `key`, `click_xy`, and the `install`/`launch` flows) move the host's input clock, so
the host's ActivityWatch AFK watcher counts them as the user using the machine. While any of those verbs runs, boxd therefore
heartbeats its own presence into the LOCAL ActivityWatch server's bench bucket, and the activity dashboard subtracts that
span instead of counting it as the user. boxd `config.json` (admin-write, never env):

```json
"aw": {"url": "http://127.0.0.1:5600", "host": "host-a"}
```

- `host` names the bucket `aw-watcher-bench_<host>` and is also the bucket's `hostname`; the bucket is created once per boxd
  process with `type` `app.bench` and `client` `boxd` (an existing bucket — aw-server answers 304, or 400 on the python server —
  counts as ready, without an audit line). `url` is the local aw-server's base URL and must be `http` on loopback
  with an explicit port (default `http://127.0.0.1:5600`).
- While the action runs: one heartbeat at once, then one at least every 30 s (`pulsetime` 60, `duration` 60), and one final
  heartbeat when the action or flow ends. The heartbeat `data` is `{agent, task}` only — the wire request's optional `agent`
  field (which agent is calling) and a short task like `install <item>` / `launch <relpath>` / `key <box>`. Never keys,
  coordinates or window titles.
- Best-effort: every POST has a 2 s timeout; AW down or slow never blocks or fails an action, it writes one rate-limited
  `aw` audit line (`aw_unreachable`, with a `count`). A missing or refused `aw` block turns the feature OFF (stranger-safe:
  no config, no traffic at all); a refused block is audited in the `start` record as `aw_error`, and an active one as
  `aw_bucket`.

## protected_boxes (shared boxes)

One box can hold many programs, and `reset` wipes every installed program in it. boxd `config.json` (admin-write): `{"protected_boxes": ["Cell_28", "Cell_46"]}` (a list of `Cell_NN` names; default `[]`). `reset` of a listed box is refused with `box_protected` before anything runs, even while the user is busy. `kill`, `procs`, `install` and `launch` are unchanged. `reset` is the only path that calls `delete_sandbox`; the other `terminate_box` callers (the kill verb, the launch-timeout and STOP-guard kills) never delete. A bad list (not a list, or a name that is not `Cell_NN`) stops boxd from starting (`bad_config`, exit 7). The list is audited in the `start` record.

## Long installs: concurrent pipe, phases, first-contact limit
A big install (14.6 GB: staging ~17 min, Windows Sandbox first contact, install) used to hold boxd's only pipe instance, so every other call, `status` too, got `rpc_failed`. boxd now serves up to 3 pipe instances at once (`sbiepipe.MAX_INSTANCES`; same protected DACL, `PIPE_REJECT_REMOTE_CLIENTS` and boxed-client refusal on each).
- While an install runs, `status`, `items`, `procs` and `kill` are answered; every other verb (install, launch, reset, ui, act, key, ...) answers `busy` at once with `detail` `install <item> into <box> since <time>`; nothing queues behind the install. Outside an install the other verbs still run one at a time (a lock in `Boxd`).
- `status` shows `install_running: {box, item, since, phase}` while one runs; `phase` is `staging` (copy, hash, Check-Untrusted), `first_contact` (Windows Sandbox), `unpack` (7-Zip list/extract in the box) or `install` (the installer run in the box). No key when idle.
- Threads: the audit writer has a lock (whole lines); the input guard already had its own; the Sandboxie API calls (`procs`, `kill`) keep all state in locals, so they are safe beside the install thread; `Installer.running()` is a copy under a lock.
- Client timeouts: boxproxy `INSTALL_TIMEOUT_S` and `cct-box` allow 90 min (staging ~17 + first contact up to 60 + installer cap 30, minus what a normal item needs). After a timeout or `socket hang up` `cct-box` prints that the install may still be running or may have finished in boxd: check `cct-box status` (`install_running`) and never start a second install.
- First-contact limit (Windows Sandbox, installer or extraction): `10 min + 1 min per staged GB (rounded up)`, capped at 60 min. boxd `config.json` keys `fc_base_min` (1..120, default 10), `fc_per_gb_min` (0..60, default 1), `fc_cap_min` (1..240, default 60; not below base); a bad value puts all three back to the defaults. The `start` audit record has `first_contact_min: [base, per_gb, cap]` and `first_contact_error`. boxd writes the seconds to `C:\Guest\limit.txt` for `firstcontact.ps1` (absent or outside 60..14400 s = the old 10 min); the host waits that plus 5 min for `report.json`. `firstcontact.ps1` must be redeployed with boxd.
