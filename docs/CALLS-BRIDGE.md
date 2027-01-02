# CALLS S2: the WebRTC audio bridge (dash <-> the call host's PipeWire pair)

The `calls` plugin (`plugins/calls`, docs/PLUGINS.md). Off unless `calls` is in `CCT_PLUGINS` (restart the dash after adding it); nothing else switches it. Design: `reviews/CALLS-2026-12-21.md`. The call button, the in-call bar and the press of the app's call button (S3) are described below; so is the optional press helper.

## What it does
`plugins/calls/dash.py` adds five routes to the dash, only when the plugin is enabled:

| route | |
|---|---|
| `POST /api/calls/on` `{}` | -> `{ok}`; takes back the request of `cct calls off`, the first half of "Turning calls on" below |
| `GET /api/calls/state` | `{enabled, active, call_id, age_s, outside, off}`; `outside` = a program that is not this dash holds the call audio, `off` = the kill switch is on (the Call button is grey and says so) |
| `POST /api/calls/offer` `{type:"offer", sdp}` | -> `{ok, call_id, type:"answer", sdp, lease_s, app, app_error?, limit_s}`; 409 while a call is up; 503 names the fix (no aiortc, no audio service, calls switched off, a refused candidate) |
| `POST /api/calls/ping` `{call_id}` | renews the lease (the id is required, else 404); the page sends one every ~5 s |
| `POST /api/calls/hangup` `{call_id?}` | ends the call |
| `POST /api/calls/feed` `{call_id, after?}` | -> `{ok, lines, next}`: what the call's agent did, see "The tool lines" |

One call at a time. A call ends on: hangup; no ping for `LEASE_S` (20 s: closed tab, crash, off the tailnet); the peer connection failing
or closing; the caller's audio track ending; the helper dying; the audio service ending it (60 minutes, `cct calls off`, `parec` or `pacat` ending, its own stop). The page also hangs up on `pagehide` (`fetch(..., {keepalive:true})`);
the lease is the backstop.

Media runs in ONE CHILD PER CALL: the same file, `plugins/calls/dash.py`, started by the dash as a script with `python -I`, an env of PATH/HOME/LANG and nothing
else. JSON lines over its stdin/stdout. The caller's Opus is decoded to 48 kHz mono s16 and sent to the audio service, and the app's sound comes back from it.

## Host setup (`etc/calls/host-setup.sh`)
**The calls run as the human's own user** (a human's decision, 2026-12-27): the Claude app, its screen, the audio service and the press helper all run as the account the dashboard runs as. The app is the human's own Claude app on that computer, with their login, a normal shell and all of its tools.
That user is the line `user = ` in `/etc/cct-call-press.conf`; it has no default, and no other file names it.

`bash etc/calls/host-setup.sh` sets up that account: the desktop app on a screen of its own (Xvfb `:99`), the PipeWire devices `cct-call-out`, `cct-call-mic` and `cct-call-voice` (a real source the app can record from; Chromium ignores monitor sources), and `cct-call-mcp` in the app's config (only that entry is added; the file as it was stays beside it as `claude_desktop_config.json.before-cct-call.<date>`; a file that is not valid JSON is refused). Run it as that user. It is a dry run unless you add `--apply`; `--check` says PASS or FAIL per item; `--remove --apply` moves its files aside and deletes nothing.
The human's default speaker and microphone stay as they are: only the app's unit names the call devices (`PULSE_SINK`, `PULSE_SOURCE`). The root-owned files come from `migrate-to-user.sh` ("Deploy").

## Signing in
There is one app per account, so **the `cct-call` connector is then in every chat of the human's app**, not only in calls (outside a call its tools answer that no call is up). Quit a Claude app that is open on that computer's own desktop first. The human signs in once; cct never reads or copies the login.

1. `bash etc/calls/host-setup.sh --sign-in` opens a view of the app's screen and prints a password for one visit. The view is a way to a shell as the human: it listens on loopback, ends when the viewer leaves or after 30 minutes, and never starts by itself.
2. On your own computer: `ssh -L 5910:127.0.0.1:5910 <call computer>`, and a VNC viewer on `localhost:5910`.
3. Before you sign in, take the picture `signin` once ("New pictures"): with it `cct calls check` can say "signed out".
4. Sign in. Set the `cct-call` tools and the app's shell to "always allow", **and nothing else**: this holds in every chat of the app, not only in calls. A permission question during a call cannot be answered: the click holds the call.

**After a reboot** the app is signed out until the human's login keyring is open again, which a login on that computer's desktop does. `cct calls check` says `SIGNED OUT` then, and with `--alert` the dash's Inbox does.

**What the app's own shell is not.** It has `AI_AGENT` and `CCT_SEND_ORIGIN` of the call agent, so cct takes it for an agent, never for the human. But it is not in the call log, it has no refusal for credential files (`cct-call-mcp`'s shell has), and a command it started runs on after `cct calls off`.

**Private agents on a call.** cct's listings, readers and cards leave them out or say "not shown". Free text an ordinary agent wrote (a headline, a task title, a pane that `peek` shows) may still name one, and the call's shell is no wall: it can read tmux, `ps` and files.
So **calls to a voice clone are refused on such a host**: a clone may use no shell, and only cct's own tools can refuse one.

## The audio service (`etc/calls/cct-call-host`)
Runs on the call host as the same user as the dash and the app, in that user's systemd session, installed by root. No sudo line is needed.

- It listens on `/run/cct-call/host/audio.sock` and serves only its own user, checked by the kernel (`SO_PEERCRED`).
- **One client at a time.** A second one is told so and gets no sound: nobody can listen in on a running call, or talk into it, through this service.
- It plays the client's sound into the sink `cct-call-mic` and returns what the sink `cct-call-out` plays. It knows two sink names and no program: the desktop app and
  claude.ai in a browser of the same user are the same to it. The press helper is made for the desktop app: a browser's page title changes in another way, and such a call is held.
- It runs the press helper (below) when a client comes and when it leaves, for whatever reason: hung up, dash or helper killed, 15 s without a byte in either
  direction, the time limit, the kill switch, a call that is held (next point), its own stop. If it dies itself, its next start presses end.
- **The call stays in the chat it began in, or it is held.** See "The call and its chat" below.
- A call ends after **60 minutes**. The bar counts down the last five.
- **Kill switch:** one file, `/var/lib/cct-call/ask/off`. `cct calls off` makes it, and the service ends a running call at once and starts none while it is there, also after a restart or a reboot. A missing or unreadable folder means off too. Anyone may switch off. `cct calls on` needs the human check and removes the file.
- 20 connect-and-leave cycles use up the press helper's 20 presses; for up to 10 minutes after that every call is refused.
- Sound that cannot be delivered is dropped after 200 ms, so a call never falls behind. Nothing is recorded.

`cct calls` shows whether calls are on, whether one is up, the last test call and the last rows of the call log, `~/.cct/calls.jsonl`: one row per start, end and refused try, with the time, the
asking device, what the app's button did and why it ended. No sound, no text, and it is never pruned. The service writes its own start, end and refusal lines to
that user's journal, so a call that goes around the dash is on record too. Every open dashboard page shows a banner while a call is up that it does not hold itself.

**What it does not solve.** Agents run as the same user as the app, the dash and the audio service. So any agent can take the free slot and open a call of its own (visible in the banner and the journal, not prevented), can remove the file of the kill switch, can reach the app's screen and its login, and can ask the tool socket for the brief before the real call does,
which then hears "another conversation has this call". `cct calls on` refuses an agent, but that is a rule, not a wall. Only the commands of an agent that runs in cct's command sandbox are kept from `/run/cct-call` and `~/.cct`.

## Dependencies, and why these
- The dash stays stdlib-only; it imports nothing new. A stdlib WebRTC (ICE + DTLS + SRTP + Opus) does not exist.
- The helper needs ONE package, `aiortc` (pulls aioice, PyAV with bundled ffmpeg/opus wheels, pylibsrtp, cryptography), in a venv of the
  call user: `python3 -m venv ~/calls-venv && ~/calls-venv/bin/pip install aiortc==1.18.0`, then `CCT_PLUGIN_CALLS_PYTHON=~/calls-venv/bin/python`.
  No root, no apt, no GStreamer typelibs (`webrtcbin` needs `gir1.2-gst-plugins-bad` and friends from apt). Without it the offer answers 503.
- Audio devices: `parec`/`pacat` from `pulseaudio-utils`, which S1 already installs, started by the audio service. No python audio library.
- Rejected: audio over a WebSocket (no jitter buffer, echo cancellation or congestion control; PCM/Opus framing by hand); `pw-cat` (node names
  differ from S1's `cct-call-out.monitor` spelling).
- S2 was verified against real aiortc 1.18 / aioice 0.15 in a scratch venv (both directions carried audio, one host candidate on the bound address). The gate venv has no aiortc, so the committed tests use a stand-in
  (`dash/tests/_fakertc`).

## Where it listens
Nothing new for HTTP: the routes ride the dash's own listeners (loopback, and this node's tailnet address only with `CCT_DASH_TAILNET=1`). The helper's ICE UDP sockets
are bound to those same addresses and no others: it replaces aioice's interface scan with `--bind` (what the dash passes) and has no
STUN/TURN server (aiortc's default would ask a public STUN server). The answer SDP is then checked: any candidate that is not a host candidate
on a `--bind` address fails the call. Never `0.0.0.0`. The browser must reach the tailnet address over UDP (tailscale gives it that).

## Attack surface this adds (for the security review)
1. **Six dash routes** (only with the plugin on; the offer is refused with 503 unless `CCT_DASH_LOCAL_CHECK=enforce` and the machine has `/proc/net/tcp` to check against (not macOS), so no other local user can get a microphone into the app). Auth is the dash's own `_guard`, unchanged: no proxy headers, local-user check, tailnet-owner
   check, `Host` check, and for POST same-origin + `Content-Type: application/json` + the per-boot `X-Dash` token. `state` is a GET without a
   token like every dash GET and reveals only active/call id/age. Body limit is the dash's 16 KB.
2. **SDP parsing is not ours.** Offers are limited to 12 KB and exactly one `m=audio` line (no video, no data channel/SCTP) before the
   helper sees them, counted with aiortc's own line rule (`str.splitlines`, so a bare CR hides nothing); the helper then checks that the library itself found one audio stream and no SCTP; aiortc/aioice/pylibsrtp/PyAV then parse the rest. A bug there is reachable by anyone who passes (1).
3. **Offered ICE candidates are filtered**: before aioice sees the offer, every `a=candidate` line is dropped unless its address is loopback or a tailnet address (100.64.0.0/10, fd7a:115c:a1e0::/48); `.local` (mDNS) and every other address are removed, so an offer cannot aim our UDP checks at another host or make aioice open an mDNS socket on all interfaces. The call still connects (the browser checks our host candidate; the browser's address is learned from that check).
3b. **A UDP port per call**, on loopback and the tailnet address, open for the call's life; ICE accepts media only from a peer that completes
   the DTLS handshake with the offered fingerprint (the page's own key, exchanged over (1)).
4. **A child process per call** running the aiortc venv's python with a stripped env and `-I`. It runs as the human's user, like every process of the dash.
5. **The audio service's socket.** Any local user can connect, only the dash's user is served, one at a time. What a client can do is send sound, get sound, and by
   connecting and leaving make the app's New chat and call buttons be pressed. It cannot choose a device, a position or a command.
5b. **The tool socket**, only while a call is up: the dash answers questions about the fleets and runs the commands of the call session, a native cct agent, as its own user; only for the same user, each command in the call log (`docs/CALLS-MCP.md`).
   **An agent runs as the dash's user, so it can answer the app in place of the dash at any time, also during a call, with any sender name, and nothing of what it
   says is in the call log.** The call bar says so when the socket at the path is not the dash's own; an agent that puts it back between two pings is not seen.
6. **Resource use**: one call at a time (the slot is taken before the child starts, so concurrent offers cannot stack children); the lease and
   the child's exit both free it; a child that ignores its stdin closing is killed after `STOP_S` (46 s: the end press gets its time). Only the child the dash started is ever signalled.
7. **Eavesdropping/injection by design**: whoever passes (1) can talk into the app and hear it. That is the feature; it is why the routes sit
   behind the owner-only guard and are off by default.

## Keys
Profile keys declared by the plugin: `CCT_PLUGIN_CALLS_PYTHON` (the venv python; default the dash's own), `CCT_PLUGIN_CALLS_PROJECT` and
`CCT_PLUGIN_CALLS_FLEET` (the identity below; both read from the profile file only; no default).

## Deploy
0. FIRST of all: `CCT_DASH_LOCAL_CHECK=enforce` must be live on the dash (it is the default; `report` and `off` are not enough): the offer answers 503 otherwise. Only then:
1. add `calls` to `CCT_PLUGINS` in the dash host's `~/.cct/config` (e.g. `CCT_PLUGINS=...,calls`). Without it the dash simply has no call routes (no crash: a dash without the plugin never runs this code).
2. `python3 -m venv ~/calls-venv && ~/calls-venv/bin/pip install aiortc==1.18.0`; set `CCT_PLUGIN_CALLS_PYTHON` to its python.
3. `cct calls off`, and root, on the call host (the dash must run on the same machine: the socket is local). `/etc/cct-call-press.conf` comes first (below); the script puts its `user` line in. A checkout is writable for every agent, so the script and the files it installs go into a folder of root, and the script is compared with the **sha256 in the deploy note**, not with one from the checkout; it then compares the other files itself:

   ```
   C=<the reviewed commit>; SUM=<the sha256 of migrate-to-user.sh in the deploy note>
   D="$(sudo mktemp -d /root/cct-calls.XXXXXX)"
   for f in migrate-to-user.sh cct-call-press cct-call-recal cct-call-host cct-call-mcp cct-call-smoke-ticket cct-call-host.service cct-call.tmpfiles.conf; do
     git show "$C:etc/calls/$f" | sudo tee "$D/$f" >/dev/null; done
   echo "$SUM  $D/migrate-to-user.sh" | sudo sha256sum -c && sudo bash "$D/migrate-to-user.sh" --user <the dashboard's user> --from <the old voice user>
   ```
   That was the dry run; the last command again with `--apply` does it. `--from` is for a host where the calls ran as a user of their own: its session ends and does not start at boot any more; its account, home and unit files stay. Without one, leave `--from` out. `--from` ends the **whole** session of that name, so it is refused unless `/etc/cct-call-press.conf` names it as the `user` now and still has its `dash_user` line; the dry run says how many processes that ends. Each file that is replaced stays beside the new one as `<file>.<date>`. What the old user left directly in the folders below goes to the new one. What it changed, with the old owners, is in `/etc/cct-call-migrated.<date>`. It writes nothing in anybody's home. **Calls are off afterwards.**
   The folders the sockets and the switch lie in belong to the user; `/run/cct-call` and `/var/lib/cct-call` themselves stay root's, or an agent could put a `smoke/` of its own there. The press helper also needs its images (below); **without the helper, its config or its images every call is refused**.
4. As that user, from the same commit: `bash etc/calls/host-setup.sh --apply` (not during a call; PipeWire starts again, so the human's own sound drops for a moment), then "Signing in", then `systemctl --user enable --now cct-call-host.service` and `host-setup.sh --check`.
5. Restart the dash. A web server that had a `location = /api/calls/release` loses it: nothing listens there any more.
6. `cct calls check` (new pictures only when one is wrong), then the human runs `cct calls on` (it refuses agents), then `cct calls smoke`.
7. **Once, by hand:** call, and have the app's **own** shell run `id -un; echo "$AI_AGENT $CCT_SEND_ORIGIN"; cct calls on`: the user of the dashboard, `cct-call` and the call agent, and a refusal. **When the two names are missing the app does not hand its environment to its shell: `cct calls off`, and stop here.** Then `pactl get-default-sink` says the same as before the setup.

### After the move
The move leaves calls **off**. In this order; stop at the first that fails.
1. `cct calls check`: every picture it can look at says `MATCH`.
2. The check of `empty.ppm` against every other kind of chat ([press helper](#the-press-helper-etccallscct-call-press-not-installed-by-anything-in-this-repo)).
3. The human runs `cct calls on` (it refuses agents).
4. Step 7 above, whole: in the app's own shell `id -un`, both names (`$AI_AGENT`, `$CCT_SEND_ORIGIN`) and the refusal of `cct calls on`. **A name missing: `cct calls off`, and stop.**
5. `cct calls smoke` by hand: `PASS`.
6. Only then the [nightly block](#the-nightly-test), with calls on.

### A host that was not migrated yet
While the calls still run as a user of their own (`/run/cct-call/host` and `/run/cct-call/dash` have different owners), this cct works with the old `etc/calls` files: `cct calls` and the page show the switch that the old service holds, `cct calls on` prints the root step that is left, `cct calls check` asks that user's check unit, and `cct calls smoke` expects the dashboard's user. The migration ends this by itself.
`cct-call-press` MAY be installed there on its own, and `cct-call-recal` together with it, the presser first (recal loads it; both look for the display's cookie in both places). **Install no other single file of `etc/calls` there.**

### The way back
In this order. `<date>` is the one the migration printed (it prints these lines also when it stopped halfway), and `$D` its folder of root:

```
cct calls off
bash etc/calls/host-setup.sh --remove --apply      # as the user, if it ran: stops the units, takes our entry out of the app's config
sudo bash "$D/migrate-to-user.sh" --back <date> --apply
                                                   # the dash goes back to the cct of before; then with that one:
cct calls on
sudo rm /var/lib/cct-call/held/off                 # the old audio service holds the switch there
cct calls check
```
The third line undoes what the record of that date has: it puts the copies and the old owners back, moves a file that was new aside, runs `systemd-tmpfiles`, and starts the old user's session again, now and at every boot; its units were never disabled, so they start with it. Without `--apply` it only says what it would do.
**The old cct is needed** for the last three: this one does not know `held/off`, so it would say "on" while the old service keeps calls off, and its `cct calls check` and **turn on** in the call bar do not fit the old service either.
Tested as root of a throwaway container (`test/test_calls_migrate_podman.py`, where podman is): after `--back` every file that was there before has its bytes, owner and mode again, also after a run that stopped at the third file. What stays behind: the dated copies, the record, and `ask/off` (calls are off). `loginctl`, `systemd-tmpfiles` and `pgrep` are stand-ins there.
`host-setup.sh --remove` puts the copy of the app's config back when nothing else in it has changed since; else it takes out only our entry.

## The hand test
The page uses only standard browser calls (`getUserMedia`, `RTCPeerConnection`, an `<audio>` element) and asks for echo cancellation, noise suppression and gain control.
A browser gives the microphone only to a secure page: open the dashboard by its **https** name, not by `http://<tailnet address>`, or the bar says so. The device must be
on the tailnet.

| device | browser | hear | talk | no echo on speakers | hang up ends the app's call |
|---|---|---|---|---|---|
| iPhone | Safari | | | | |
| Mac | Safari, Chrome, Firefox | | | | |
| Linux desktop | Chrome, Firefox | | | | |

Once, on any of them:
1. `cct calls` says on, no call. Tap **Call** in the `call-master` chat: the app opens a new chat and enters voice mode by itself (or the call is refused and the bar says why), and you hear it answer.
2. A second dashboard page shows the banner; its **hang up** ends the call.
3. Call again, close the tab: within 25 s `cct calls` shows the end, "the page went away", and the app has left voice mode.
4. Call again, run `cct calls off` in a terminal: the call ends within a second and the bar says why; a new tap is refused. Then `cct calls on`.
5. Restart the dash during a call: the app leaves voice mode.
6. In voice mode, ask for the harmless local tool (PR 1).

## Turning calls on
Anyone may switch calls off. The human switches them on: `cct calls on` in a terminal, or **turn on** in the call bar, which removes the file of the kill switch through the dash (`POST /api/calls/on`, a row in the call log). The page says "calls are on" only after the state does. No call starts by itself.

## The call button (S3)
The chat header of `call-master`, and only that chat, has a green **Call** button when the plugin is loaded. Until the move has happened (no `call-master` row yet) the chat of its former name (`call_names` in `cct/legacy-names.json`) has it instead, so the press that migrates can be made. On a desktop the home page's header has a plain **Call** button too (same press, shown to the owner only), and a phone's "All" chats list `call-master` first (from the first press on: before it, the old name is not pinned). While the kill switch is on, both buttons are grey and say **Calls off**; a tap asks for no microphone and shows a bar that says calls are off, with **turn on** (see "Turning calls on"); when that does not work the bar says why and how to do it in a terminal (`cct calls on`). Otherwise a tap asks for the microphone, posts the offer and shows a one-line bar:
`connecting...` until the call is up, then only the timer, **mute** (the page stops sending your microphone) and **hang up**. Up means the connection is established; an offer is answered only after the app's button was pressed.
A notice ("registered in fleet X") shows for 2 s; a newer one takes its place. The bar stays when the chat is closed.
During a call the browser's BACK moves within the dashboard and never leaves it (leaving unloads the page, which hangs up). The older 🎧 button in the message bar is hands-free dictation, not a call;
starting one stops the other.

## The test call (`cct calls smoke`)
One real call without a person at the phone, to learn after a deploy whether calls and their tools work. Run it on the call host, in a terminal, with calls on: `cct calls smoke`. It asks for the sudo password each time and leaves none behind. It takes one to two minutes.
It never switches calls on or off.

The right answer of `id -un` is the line `user = ` of `/etc/cct-call-press.conf`, the user the calls run as; `--user <name>` says another. Without either the test is not run.

A caller of its own (`plugins/calls/smokepeer.py`, aiortc from the calls venv, on 127.0.0.1 only) posts a real offer to the dash. From there everything is the way of every call: the media child, the audio service, the press in a new chat, the app. It plays
`plugins/calls/smoke.ogg`, a synthetic voice: "Please test your tools. Run fleet overview. Run cct ls. Run a shell command: id -un. And tell me each result." Then it reads the call log, and what the dash's speech service heard the app say.

| step | passes when |
|---|---|
| offer | the dash took the ticket and the app's call button was pressed |
| answer | the connection stands within 15 s |
| audio in | the clip was played, and sound frames came back from the audio service |
| reply heard | the app spoke after the clip. It is played again when nothing happens for 15 s; sound from the app while it plays may be our own clip coming back, and does not count |
| tools | the call log has `fleet_overview` and `cct ls` as worked, in this call and after its start, and **no tool of this call answered an error** (the test names the tool and the error). "call call_brief first" with the brief right after it is no error: so the brief comes by itself |
| transcript | the reply has all three results: the name of a fleet that only `fleet_overview` can have given, the count of live sessions from the header of `cct ls`, and the user of `id -un`; and the app does not say that a tool did not work |
| hang-up | the press helper found the app's call ended, and the dash shows no call |

**`id -un` is proven by the words alone when the app used a shell of its own**: that one is not in the call log. The test then says `by the transcript only`, else `our shell ran it`.

It prints `PASS`, or `FAIL at <step>: <why>`, and to the terminal what the app said. Exit 0 is PASS, 1 FAIL, 2 "not run": no user, no ticket, no aiortc, no speech service on this computer or the tailnet, no calls fleet or a private one. `~/.cct/calls.jsonl` gets one row with the result and a reason from a fixed list, never the words;
`cct calls` shows the last test, and when the last one that passed was if it is not that one.

**Who may start it.** The offer has a ticket in place of a `target`. Only root's `/usr/local/libexec/cct-call-smoke-ticket` makes one: it prints 32 random bytes and leaves their sha256 in `/run/cct-call/smoke/ticket`, in a folder only root can write.
The dash takes a ticket once and for 60 s. There is no lasting key, since every agent could read one the dash can check with, and there must be **no sudoers line** for this program: it would hand it to every agent. This is no wall: an agent can make a normal
call already (see "What it does not solve"). It keeps the test from adding to that. The device lists are not touched.

**What a test call may do.** Nobody listens, so the dash answers only what the clip asks for (`toolsock.py`, `_as_smoke`), and what runs is written there, not by the app:

| the app asks | what it gets |
|---|---|
| `call_brief` | the code and the rules of the test. No profile, no notes, no lines of earlier calls |
| `fleet_overview` without an argument | per fleet its name, the number of open questions and of blocked agents. **No headline and no other text that an agent wrote** |
| `cct` with `ls` | `cct ls` of this computer's agents in the calls fleet. The whole list names private agents too |
| `cct` with `calls off` | as in every call |
| `shell` with `id -un` | that command |
| anything else | "a test call may not do this", and the test fails |

**`cct ls` and `cct who` on a call never list a private agent**, in any form (`--json`, `--names`, filters, or typed in the call's shell): a call hears it aloud. It always says `private agents are not listed on a call`, whether there is one or not. Other computers' agents are left out and their computer is named: this one cannot say which of them are private. `ls --archived`, `ls --no-fleet`, `ls --write-cache` and `who --host` are refused. It is a filter against saying a name by chance, no wall: the call's shell can still find names (tmux, ps, files).

**The other readers on a call.** `top` lists name, engine, fleet, state, age, pid and memory only. `peek` and `draft` answer a private name exactly like one that nobody has, so once a private fleet exists a session that cct cannot place looks like none. `task ls/show` and `project ls/show` leave out whatever names a private agent or fleet; `task status` of such a task answers like an unknown number, and `project register` is refused on a call.

It registers no agent (when the call agent is not registered, the tools say so and the test fails) and leaves no line in any cct chat. That does not switch off the connectors of the app's own account. The dash ends it
about 90 s after the answer, plus the end presses, whatever the caller does. It hangs up only its own call: when one is up already the test fails at `offer` and touches nothing. Each test leaves one new chat in the app.
It goes to no private, project or cloud chat, once the check of `empty.ppm` below was done.

**The remaining risk: the app's own shell and connectors.** The allow list limits our tools, not those: the app has a normal shell as the human's user, also at 04:40, which the human accepted with that setup. In a test call it is limited by what it is asked: it hears only our fixed clip and gets only our filtered answers, with no text an agent wrote except agent and fleet names, one word each. So no new key in `SMOKE_KEYS` and no new tool in `_as_smoke` without a security review.

**A "sim" call.** The jank sim, a program that plays the human to find what feels bad in a call, makes test calls with other clips. Its offer has `"mode": "sim"` beside the ticket (any other mode, or a mode without a ticket, is refused with 400). The mode is fixed at the offer and stands in every row of the call log. Such a call may also run `cct send <name> <text>`, `cct kill <name>` and `cct restart <name>`, and has no `shell` (`plugins/calls/simcall.py`):

- `<name>` is exactly `jsim-one` or `jsim-two`. Right before each command cct looks at the records of this computer: that agent and the caller `jsim-caller` must be of the fleet `jsim`, with the engine `dummy`, not archived and not private. While `CCT_ENGINE_CMD_DUMMY` is set nothing runs, since the engine may then be any program.
- The text is one line of at most 200 letters, digits, spaces and `.,?!'-`. The commands speak as `jsim-caller`, an agent, never as the human or the call agent.
- The app gets fixed words back (`sent`, `stopped`, `restarted`, `refused: ...`), never cct's output. `cct ls` lists the fleet `jsim` only. Four commands that act per call, then it refuses.

**Its risk is larger than that of a smoke call.** The app has a shell of its own, as the human's user, and a sim call asks it to stop and restart agents. When our tool refuses or the app misheard, it could try that shell, where every agent is in reach. Its rules forbid that, but nothing in cct prevents it. So whoever makes sim calls looks at cct's log after each one, and makes no more when anything reached another agent; and a clip never names a real agent or fleet.

**What it does not test:** the page's JavaScript, a phone's microphone, https, the tailnet's UDP path, the other tools.

### The nightly test
A timer of root's makes the same call at 04:40 each night: `cct-call-smoke.timer` and `cct-call-smoke.service`, both system units. After each deploy of calls run the same: `sudo systemctl start cct-call-smoke.service`, then `cct calls`.

Root runs its own ticket program and `setpriv`, and nothing else. The ticket goes through a pipe, so it is in no argument, no environment and no file. cct runs as the user of the calls, never as root: agents can write it. **What an agent can still do:** it is the same user, so it can take the ticket from that process and use it first. It gains one test call, less than the normal call it can make anyway, and that night's test fails.

- **Skipped, exit 0:** a call is up, or calls are switched off. The nightly test never switches them on: only the human runs `cct calls on`. One row in the call log; `cct calls` shows it with the date of the last test that passed.
- **FAIL, or not run:** one item in the human's Inbox, and none for the same reason again until a PASS.
- **Seven nights without a real test call:** one item that says so.
- Its output is the system journal, which keeps it. So it prints steps and fixed reasons, never the app's words or an error's text. Run `cct calls smoke` by hand to see those.

**Install it only after one `cct calls smoke` by hand has passed, and with calls on** (the human runs `cct calls on`): a skipped test is no failure, so with calls off the block would turn the timer on untested. `/etc/cct-call-press.conf` needs the line `cct = <the full path of that user's cct>` under its `user` line. The block takes both from this file only, and refuses every value that a root shell could read as more than a word. The two sums are those of the **deploy note**, not of the checkout, which every agent can write. It makes one test call by the unit; when that one fails the timer stays off:

   ```
   ( set -euo pipefail; export LC_ALL=C
   C=<the reviewed commit>; REPO=<the cct checkout>; CONF=/etc/cct-call-press.conf
   SERVICE_SUM=<the sha256 of cct-call-smoke.service in the deploy note>; TIMER_SUM=<the sha256 of cct-call-smoke.timer there>
   die() { echo "STOP: $*" >&2; exit 1; }
   src() { git -C "$REPO" show "$C:etc/calls/$1"; }
   SERVICE="$(src cct-call-smoke.service)"; TIMER="$(src cct-call-smoke.timer)"
   [ "$(printf '%s\n' "$SERVICE" | sha256sum)" = "$SERVICE_SUM  -" ] || die "cct-call-smoke.service is not the reviewed file"
   [ "$(printf '%s\n' "$TIMER" | sha256sum)" = "$TIMER_SUM  -" ] || die "cct-call-smoke.timer is not the reviewed file"

   [ -r "$CONF" ] || die "cannot read $CONF: it comes first"
   U="$(sed -nE 's/^user *= *//p' "$CONF")"; CCT="$(sed -nE 's/^cct *= *//p' "$CONF")"
   [[ $U =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "user in $CONF is missing or not a plain user name"
   uid="$(id -u "$U")" || die "there is no user $U"
   [ "$uid" -ne 0 ] || die "$U is root"
   G="$(id -gn "$U")"; H="$(getent passwd "$U" | cut -d: -f6)"; P="${CCT%/*}:/usr/local/bin:/usr/bin:/bin"
   for w in "$G" "$H" "$P" "$CCT"; do [[ $w =~ ^[A-Za-z0-9_./:-]+$ ]] || die "not a plain word: '$w'"; done
   for w in "$H" "$CCT"; do [[ $w == /* ]] || die "not a full path: '$w'"; done

   SERVICE="$(sed -e "s|@CALL_USER@|$U|g" -e "s|@CALL_GROUP@|$G|g" -e "s|@CALL_HOME@|$H|g" -e "s|@CALL_PATH@|$P|g" -e "s|@CALL_CCT@|$CCT|g" <<<"$SERVICE")"
   put() { printf '%s\n' "$2" | sudo install -o root -g root -m 0644 /dev/stdin "$1"; printf '%s\n' "$2" | cmp - "$1" || die "$1 is not what was to be installed"; }
   put /etc/systemd/system/cct-call-smoke.service "$SERVICE"
   put /etc/systemd/system/cct-call-smoke.timer "$TIMER"
   sudo systemctl daemon-reload
   sudo systemctl start cct-call-smoke.service || die "the test call did not pass: cct calls"
   sudo systemctl enable --now cct-call-smoke.timer )
   ```
To take it back: `sudo systemctl disable --now cct-call-smoke.timer`.

## A call into a session

**Its three parts at the computers exist: the way there, that computer's sound, and the clicks. So does the page.** Nothing installs them, and without the pictures that the human takes at the computer every call is refused. Without `CCT_PLUGIN_CALLS_INTO` nothing here runs, and the page has no button for it.

An offer whose `target` is on that list is a call into a desktop session on another computer. The list is in the profile **file** only (an environment variable does not count): `CCT_PLUGIN_CALLS_INTO=desk-session=deskbox:/run/user/1000/cct-call-into/audio.sock`, comma separated, each session once. One entry that is not usable refuses every target but the call agent. The page names a session, never a computer or a path.

- **One ssh per call** forwards one unix socket (`plugins/calls/into.py`). Nothing listens on the other computer's network. ssh runs as the dash's user, with that user's key; its host key must be known already.
- All ssh options are on the command line, because `~/.ssh/config` applies too. No shared connection (`ControlMaster=no`, `ControlPath=none`): a forward in one would outlive the call. **A forward that `~/.ssh/config` names for that host is opened as well**: use a host entry that has none, and no `ForkAfterAuthentication` either: ssh would leave our process and outlive the call.
- The socket on this side lies in a new folder of mode 0700, takes one connection, and is unlinked at once. The media child starts ssh and ends it; when the child is killed, the kernel ends ssh.
- **The leg is up only with the far service's first record**, `{"hello": "cct-call-into 1"}`, within 6 s. ssh does not tell whether anybody listens at the other end. After it the protocol is that of `etc/calls/cct-call-host`.
- The kill switch is looked at before ssh starts and each second in the call. A switch that cannot be looked at means off. The one-call slot is the same as for every call.
- The session has its own tools and its own transcript: such a call opens no tool socket, asks for no transcript and leaves no line in the call agent's chat. The call log has its start, end and refusals.

| what the caller is told | when |
|---|---|
| the computer is not answering ... Nothing was started there | ssh is not let in within 6 s |
| the computer answers, but its call service does not. Nothing was started there | ssh is up, the hello does not come |
| the computer stopped answering; the app's call may still be on there | the leg breaks after the hello. A frozen computer is noticed after about 6 s |

After the hello, only an end that the far service itself has said, without an `app_error`, is told without "the app's call may still be on there".

### The page
The call state names the listed sessions (names only; `into_bad` for a list that is not usable). The page shows a **Call** button for each, in the header and on a phone at the top of the chats. In such a call a cover takes the whole page and only **Hang up** works, held for a second: the screen is kept on (a wake lock, where the browser has one), and a phone in a pocket must not press anything else. A locked phone may still lose the microphone. **A connection that is lost is taken up again** ("reconnecting...", a tone every 3 s): the same call and the same leg, so nothing is pressed a second time. Only the device that started it can, with a key that the answer to the offer gave and that each new connection replaces; an older connection is told that the call moved, and its page stops. **The call still ends after 20 s without a ping**, so a longer gap ends it. The page hangs up when it is closed or reloaded, so only a page that died without a word finds its call again. Each refusal or loss is also spoken, with a fixed clip that the page fetched before (`plugins/calls/clips/`, made with ffmpeg's `flite` voice `slt`; no speech is made during a call, and the microphone is off while one plays). There is no mute in such a call, and at a desktop browser the whole page is covered too. A refusal shows fixed words with the far side's reason below. **"The app's call may still be on there"** is a notice of its own that stays, over a reload too, until a person presses it away.

### The sound there (`etc/calls/cct-call-into`)
A service of the human's own user on the computer with the app, nothing of root's. It loads `cct-call-host` from beside it: the socket, one client, the ask/ok watch and the limits are the same. In front of it is a **switch**. The app always uses two devices, `cct-into-mic` and `cct-into-out`, that lie in the sound server itself (`cct-call-into.pipewire.conf`); what is behind them changes.

| | the app hears | what the app plays goes to |
|---|---|---|
| desk | the human's default microphone, **only while the app records** | their default speaker |
| call | the caller, and nobody else | the caller |
| parked | nothing | nowhere |

- Every change goes through parked. The two ways of the desk are children that the kernel ends with the service, so **when the service dies the app is parked**, never on the room.
- **A call begins only** when the app runs once, was started with both devices (`PULSE_SOURCE=cct-into-mic PULSE_SINK=cct-into-out`; of its environment only these two are looked at), records from nothing, plays to no other device, and nothing plays into its microphone.
- **No sound passes, in either direction, until the app was seen after the press to record from our device**, all its streams are on ours, and only the caller plays into its microphone. That is looked at at every change of the sound server and at least each second. Anything else holds the call. A look that is older than 3 s is no look.
- The app may have a microphone of its own chosen in its settings. During a call such a stream is moved to our device at once; when it does not stay there, it is muted until the desk is back. Streams of other programs are never touched, and at the desk nothing is moved.
- **A call is open from before the press until the end button was seen gone, or that app process is gone.** So the way out in every case is to quit the app. While it is open (`~/.cct/calls/into-open`, so after a crash or a restart of the service too) the app stays parked and every new call is refused. A start of the service presses end once more, once for a call and only when that began less than 10 minutes ago. Otherwise the app has no sound at the desk until it is quit; a notice on the desktop says so.
- The kill switch here is the file `~/.cct/calls/into-off`; the one of the dash's computer counts as well.

**What it cannot do.** Between the moment the app opens another microphone and the move there is a short time, a fraction of a second, in which it hears that one. When the sound server starts again in a call, its session manager may put the app's stream on the default microphone for as long. The call is held then, but the app's own call is still on until the end button was pressed. There is no wall against a program of the same user: it can take the name of a stream or the pid of one. The first second of a dictation at the desk may be lost while the way to the microphone opens.

**Everything the app starts inherits the two variables:** a browser or a player opened from it, or from a session's shell, also gets our devices. It then has a silent microphone in a meeting, and its sound goes into a phone call. The file that starts the app must say so when it sets them; a way without this is still looked for.

**Not tried on a real sound server.** To look at there before the first call: `pactl -f json list` has `application.process.id` for the app's streams and `node.name` for ours; a stream that the app opened is moved by `pactl move-source-output`; the default devices are the same before and after the new file; `pw-loopback` ends or stays silent when our device goes; what the app's streams do when PipeWire is restarted; the delay at the desk; whether the session manager remembers a move or a mute of the app's stream (its next one would then start muted at the desk, and nobody unmutes it); whether `application.process.id` is the real pid when the app's sound process runs in a sandbox (a wrong one ends the call as "does not listen").

### The clicks there (`etc/calls/cct-call-into-press`)
It loads `cct-call-press` from beside it and makes two clicks on the human's own X11 desktop: **Talk to Claude** once and **End call** once. It has no code for keys, raises no window, opens no lock and wakes no screen. The display and its cookie stand in the config, `~/.cct/calls/into/press.conf`; folder 0700, files 0600.

**`start` clicks only when all of this holds, else nothing is clicked:** a call waits right now; the session is not locked and the screen not dark (no answer counts as locked); no key, button, wheel or touch for 60 s; exactly one visible window of the app's class, of the app that was started with our devices; it is the active one, has the keyboard and the size of the pictures; no window that takes clicks lies over any part of it (one that lets every click through, as a compositor's own over the screen, does not count); no key or button is held; **the name of the session in its header is the picture of it, to the last byte;** the button is there, and no end button. The window's title says nothing on that desktop. All but the first two are looked at again with the pointer over the button, at most 0.2 s before the click.

- **After the click** no sound passes until a second full look showed the same window and session, and the end button. In the call the screen is looked at about once a second. Any input, a pointer that is not where we left it, a lock, another window or name = the call stops. So does a banner over the header: turn on Do Not Disturb.
- **`end` needs** all of that but the session's name, and 5 s without input. The end button is where the button that starts a call was, so its picture is looked at again just before the click, with the pointer over it. One run clicks once. When it may not click, nobody tries again later: quit the app. Somebody at the computer stops it at once, without further tries.
- **The screen is held** only to look, 0.5 s at most. A second process kills the helper after that, and lets go the mouse button when the helper died between down and up.
- **Exit 40 = no button went down.** Every other end but 0 means that a call may be on.
- **A window that closes while it is asked about** (a tooltip) is an X error, not the end of the display: nothing is clicked on such a look, and in the call one more look decides; twice in a row stops the call.
- It hears that a key was pressed, never which. Its pictures are the configured areas of the app's window, nothing else.

**Setup, by the human at the computer, in a terminal of their own.** Give the session a name that no other session has, best a made-up word: **the header proves a name, not a session.** In `press.conf`, under `[press]`, set `display`, `cookie`, `app` (the real path of the app's program) and `class`. Then `enrol session`, `enrol rest` (a free place in the window), `enrol talk`; start a voice call by hand and `enrol end`; end it; open another session and `enrol other`, which must differ, or `start` never clicks. `check` looks at everything and does nothing.

**What the session knows.** A call brings no tools and no text to the session, so what it should know must be in its context before the call. Claude Code loads a `@path` import of `CLAUDE.md` together with that file, without a tool call ([memory docs, "Import additional files"](https://code.claude.com/docs/en/memory#import-additional-files)). So, in the `CLAUDE.md` of the session's working folder, on lines of their own and not in backticks (imports in code are skipped):

```
@NOW.md
NOW.md is the current state; trust it over older turns.
```

A relative path is read from the folder of that `CLAUDE.md`; a file outside the working folder is an "external" import and asks for approval first. The docs do not say that a change of `NOW.md` reaches a session that is already running: start the session, or `/compact` it, after the file was written.

**The first run on a real desktop is `check` alone** (it moves and clicks nothing): once with a notification banner over the header and once with the Activities view open. Both times it must say no.

**`enrol` keeps mistakes out, not a program of the same user;** a change of the config or the pictures shows afterwards in the sum that each call writes to the service's log. A session that is changed on the screen without any input is seen up to a second late, and that sound has gone to the other one.

## The identity the fleet tools speak as
The tools need `call-master` as a pane-less identity (`cct register --headless`). The first **Call** press makes it (`cct calls adopt`, run by the dash before the
call starts). A dormant agent holding the name is renamed to `call-master-standin` (or `-standin-2`, ...); nothing is deleted. A running one is not touched: the bar
says to stop the stand-in first. Project and fleet come from the two profile keys only, never from the stand-in: an agent can change its own mapping. Both keys are needed, and the fleet must be in an org: else
nothing is moved or registered and the bar says which key. The press that registers says "registered in fleet X" once. If the registration fails, the stand-in gets its
name back. A press after you archived `call-master` registers nothing: use `cct unarchive`, or `cct register --headless` at a terminal. Known limit: the profile file
is writable by the dash's user, so an agent can change these keys before your first press. The call itself starts in every case. A second press does nothing. The audit row is `calls-adopt` in `isolation-audit.jsonl`.

The agent had another name before (`call_names` in `cct/legacy-names.json`). A press that finds it registered moves it to `CCT_CALL_NAME` (default `call-master`) and into the fleet of `CCT_PLUGIN_CALLS_FLEET` (rename, history and inbox kept, nothing deleted), idempotent, and only on the human's press: an agent, a tool or a timer is refused and nothing changes. A fleet that is unset or in no org is said on the bar and nothing changes. Until the first press has moved the agent, the call lines stored so far do not show in the chat of the old name; nothing is lost, they appear in the chat of `call-master` after the press.

Only a press from the dashboard's own page asks, with the dash's one-time proof (`cct/dashproof.py`). This is the legacy proof: a same-uid agent can forge it, as it can
for `cct answer`. With the strict root proof installed the press registers nothing, and the bar says to run the register command.

Without the press helper there are no calls: nothing else can start one in a new chat, or tell which chat hears it. The dash never has access to the app's display.

## The tool lines
While a call is up the page shows, above the call bar, one line per tool call of the app: the tool, its argument (cut to 120 characters) and `running`, `ok`, `exit N` or `failed`.
**Never the output or the answer.** A page that only watches the call (the banner) shows them too. They come from the rows the tool socket writes to the call log
(`plugins/calls/feed.py`); the list above the bar is held in memory, at most 500 lines per call, and the call log is as before. The list hides while the call agent's chat is open: the chat shows the same lines.

**The call agent's chat keeps them for good.** Each call is a `call at HH:MM (N min)` header with its lines below, stored in `<CCT_DIR>/calls-chat.jsonl` (mode 0600, append only, never pruned).
Every row carries its call id. The rows, for a reader: `{ts, call, ev: "start"}`, `{ts, call, ev: "end", secs}` and `{ts, call, n, role, text, bad?}` (`ts` in epoch seconds; tool lines have `role: "call"`, the only role the chat shows: any other row is skipped. Spoken lines have roles of their own, `heard` and `said` (below), never `user`, which the page shows as typed by the human; a later row with the same
`(call, n)` replaces the earlier one). `plugins/calls/feed.py` `mask(text)` is the masking; `History.add` applies it to `text`. No tool output is stored, a refused command is stored as its tool and `failed` only, and what looks like a key, token or password is replaced by `[masked]` (by shape: it can miss one).
**Every agent of this user can read the file.** A stored line records what was done or heard; it is never the human's yes, and nothing may act on it. The app's own tools
and connectors do not pass cct's tool socket, so they are not listed. `call_status` asks the dash nothing and is not listed either.

## The spoken words
When the dash has a speech service (the one its mic button uses: `~/.cct/voice.json` or `CCT_STT_URL` + `CCT_STT_TOKEN`, `dash/voice/`), a call's words appear in the call agent's chat, a few seconds after they are said: `heard: ...` is
the caller's microphone, `said: ...` the app's voice. **The lines are heard by cct's transcriber; they may differ from what the app heard**, and names are often wrong. A call that has such lines says so in its header.
They are for display only: the conversation stays the app's own realtime voice, and nothing of the text goes back into the call.
No app data is read and no new access is needed. The sound goes to that service only when its address is this computer or the tailnet (a host name: every address it resolves to), checked at each call's start; the whole call then uses the checked number, without any proxy, so a changed `voice.json` counts from the next call; else the call bar
and the dash's log say once that there is no transcript. Each line is one line of at most 1000 characters. The media child cuts each stream at its pauses (at most 8 s a piece) and the dash sends each piece to that service; the sound itself never waits for it, and when the
service falls behind the oldest waiting piece is dropped. Nothing of the sound is kept. The lines are stored like the tool lines (masked by shape, `calls-chat.jsonl`, never pruned). At the hang-up or `cct calls off` it stops:
words not yet transcribed are not stored. **A `heard` line is never the human's yes.** Without a speech service a call is as before.

## The call and its chat
The app's voice follows the chat **on its screen**: whoever opens another chat during a call moves the live voice into it, and that chat's session hears the caller. So **never touch the app during a call.** When somebody does, the call is **held**.

- `cct-call-press start` stays for the whole call and watches; it clicks nothing any more. The audio service asks it at least every 100 ms, also when nobody speaks, and a piece of sound, **in either direction**, moves on only after an `ok` to a question asked after that piece came. Before the start press is done no sound moves at all.
- An `ok` means: nobody pressed a key or a button, turned the wheel or touched the screen on the app's display since the start, other than the helper's own clicks (moving the pointer is allowed); the app's window is still the same one; and its title is still the call's. The title may change once, from exactly `Claude` to `<name> — Claude`: the app names a new chat after its first words.
- **Any** click or key holds the call, also one that opens no other chat: two chats can have the same title, and the title changes only after the click. So a permission question of the app cannot be answered during a call: set the **cct call tools, and only them**, to "always allow" before the first call. Never the app's other tools.
- No answer for 1 s, a wrong answer, an answer nobody asked for, or a helper that ended holds the call too.

Held is final. Both sound streams stop at once, the dash refuses every tool of the call and writes no more words down, the call bar says why, and then the end button is pressed. Nothing goes on by itself, also not when the old chat is opened again; a new **Call** starts a new chat. The reason is one of a fixed list and never has a chat's title, a key or a button in it.
Up to about 0.1 s of sound that was let through just before a click can still reach the app.

**What it cannot see:** a switch of the chat with no click and no key (a program of the app's own user that opens a link of the app) looks like the naming while the chat has no name yet, and like nothing at all when both chats have the same title.

## The press helper (`etc/calls/cct-call-press`, not installed by anything in this repo)
The audio service runs it as `cct-call-press start` or `cct-call-press end`, as its own user and with no sudo. It drops the caller's environment, reads the X cookie in
`~/.cct/calls/`, and left-clicks configured points. It runs only as the `user` of its config, and never as root.

**Every call starts in a new app chat.** The app's voice button runs in the chat that is open, so without this a call continues an old one. `start` clicks the app's "New chat"
button (not when the empty new chat page is already there, as after a call in which nobody spoke), waits for that page (up to 10 s), and clicks that page's voice button (the centre composer) only when the page is confirmed: its
own picture matches **exactly, not one pixel off**, and the voice button's picture matches too. No confirmation: nothing but "New chat" was clicked, and the call is refused.
Before its first click it waits 1 s in which nobody may touch the display, and an End button in any of its places refuses the start: `a voice call is still on in the app` (the end press that follows ends it; call again).
That page has an animation (snow), and a flake on the picture is a miss. So the empty page is looked at up to **3 times, about 0.5 s apart** (`TRIES`), before `start` goes on to "New chat"; a page
whose title names a chat gets one look. After "New chat" it is looked at until it is there, for up to 10 s, as before. A try is a whole look with every check, and the picture must match to the pixel in that one look: more tries accept nothing that one look would refuse.
The "New chat" button scrolls with the chat list, so it is looked for up to 40 pixels above and below its configured point; the nearest place that looks like it is clicked.
No keyboard shortcut is used: the helper has no way to type.

**`end` knows three places**, because the app draws "End call" by the state of the page. It tries them in this order, each only when its own picture matches: `end_bar` (the bar that floats
at the bottom right while another chat is open), `end` (the composer at the bottom of a chat), `end_empty` (the centre composer of an empty page). `end_bar` and `end_empty`
are optional; a place the config does not name is not looked at. A button is looked for up to 3 s and clicked **once**. Then no place may show an end button (5 s to get there), and still none 2 s later: the app may have ended the call just before the click, which then started a new one. When a button was there but could not be clicked (the pointer was moved, a window covers it), the line says `an end button is there but was not clicked`. When none is found, or one is still or again there, the helper says `THE APP'S VOICE CALL MAY STILL BE ON` and the call log gets that line with the call's end: look at the app. `cct calls off` does not depend on this
press: the audio service stops both sound streams before it presses end, so the app hears nothing of the caller even if it stays in voice mode.

A click is made like a person's: the pointer moves to the point, the button goes down 0.1 s later and up 0.05 s after that. A pointer that someone moved in between stops the click, the motion and the button-down are sent together, no button goes down with under 1 s of the deadline left, and the deadline waits from down to up.

A point is clicked only when all of this holds:

- exactly one visible window has the configured title;
- the point and the whole reference image are inside it, and it is the topmost window at the point;
- the screen there matches the reference image: at most 2 % of its pixels may differ (none for the empty-page picture). This catches a permission dialog drawn inside the app, which is not a window of its own.

The server is grabbed only while the helper looks (milliseconds), never while it clicks: the app did not take a click made under the grab. After the pointer arrived, the window checks are made once more (not the pictures: the button now shows the pointer over it). So a window or an in-app dialog that appears in the last moment before the click is not seen. The grab ends with the process, a deadline of 15 s (1 s for each grab) ends the process (it is off while the helper watches a call, which has no click and no grab), and the caller's terminal cannot stop it. It cannot type, and it never prints or saves the screen. Limits: one run per word every 3 s and
20 per 10 minutes, refused runs included. The config and the images must be owned by root and writable by root only.

The display must have the XInput extension, version 2.1 or later; without it the start is refused.

**A start that does not work refuses the call**: no sound, no tools, and the bar says why. If the helper was cut off or gave no answer, the bar also says to look at the app.
End is pressed after every refused start and every hang-up: the app may still be in an older voice call. A helper that is not installed, or cannot run, refuses the call too. Each button needs its own matching image, so a wrong guess clicks nothing; the images of composer and end must therefore differ.

**With the helper, any of our agents can hold a whole call with no human there.** Every agent runs as the dash's user, so it can connect to the audio service, which starts voice mode for it, then speak to the app and hear its answers. The call session has the trust of a native cct master agent and keeps the account's connectors (a human's decision, 2026-12-24), so what the app does on that voice's word reaches as far as those and its shell do. Without the helper, a human has to start voice mode first. The helper itself shows nothing of the app's screen, cannot type, and clicks nothing but its configured buttons.

`/etc/cct-call-press.conf` (positions are relative to the app window's top left corner; `title` is a regular expression for the whole title. Leave it out: the built-in one, `(.* — )?Claude`, fits the empty page and every named chat, and no browser window such as `Claude - Google Chrome`. A `title = Claude` from an older config must go, or a call is held as soon as the app names its chat; `user` is the user the calls run as: without it, or with an odd name, every press is refused; `cct` is for the nightly test only):

```
[press]
user = <the user the dashboard and the app run as>
cct = <the full path of that user's cct>
newchat = 40,60
empty = 640,330
composer = 900,420
end = 640,812
end_bar = 1100,780
end_empty = 640,420
signin = 640,500
```

`/usr/local/share/cct-call-press/` holds `newchat.ppm`, `empty.ppm`, `composer.ppm` and `end.ppm`, and `end_bar.ppm`, `end_empty.ppm` and `signin.ppm` (a still part of the sign-in page; only `check` looks for it) when the config names those places: binary PPM (P6) crops of 12 to 200 pixels a side, centred on those points (the pixel at width/2, height/2 is the point), taken with
the pointer away from the button. A nearly flat image is refused.

To take them, once, by hand, with the app window at the size it keeps:

1. Open any chat in the app, the side bar open. Move the pointer away. Crop `newchat.ppm` around the "New chat" button (its icon and word).
2. Click "New chat". Move the pointer away. Crop `composer.ppm` around the voice button of the centre composer.
3. On the same page crop `empty.ppm` from a part that **no chat page shows and that never changes**: the centre composer's placeholder is a good one. Not the greeting (it changes with the time of day) and not where the text cursor blinks. It must match to the pixel.
4. Start a voice call by hand, move the pointer away, crop the button that ends it in each of its places, the button alone (nothing next to it that moves): `end_empty.ppm` on the empty page, `end.ppm` at the bottom composer once the chat has a message, and `end_bar.ppm` on the floating bar after opening another chat.

**Then prove `empty.ppm`, once:** open a short old chat and a long one, crop the same place in each, and `cmp` each with `empty.ppm`: both must **differ**. The helper cannot know whether the picture shows something only the new page has.
Then the same for every other kind of chat: open a project's page, the new-chat page **with a project chosen**, and each other kind of chat or tab the app offers there (cloud, incognito), crop the same place in each, and `cmp`
each with `empty.ppm`: all must **differ**. The helper does not click "New chat" when the page already matches, so a project chosen there earlier would stay chosen. If one is equal, crop a place that shows the choice. **No `cct calls smoke` before this
was done**, and again after every update of the app that needs new pictures.

The crop tool is `cct-call-recal grab` (next section), or any that writes P6 (`import -window root -crop WxH+X+Y out.ppm`, with `-depth 8`, on the app's display). An update of the app, a theme or a window size change means taking them again; until then **every call is refused**.

## Do the pictures still fit? (`cct calls check`)
`cct calls check` says, without a call and without a click, what a press would find now. One line per picture: the verdict, how many pixels differ, and where it looked. Exit 1 when one is wrong. It works while calls are off and does not switch them on.

The command runs `cct-call-press check` (up to 25 s). The helper's word `check` uses the same matching function,
places, search for "New chat" and tries as `start`. It gives up its way to move or click before the first look, so it does not move the pointer either; a pointer that lies on a picture is said. It has the limits of the other words (one run per 3 s, 20 per 10 minutes) and prints numbers, never what is on the screen.

| verdict | meaning |
|---|---|
| `MATCH` | the picture is there |
| `NO MATCH` | it should be on this page and is not: a press would be refused |
| `WRONG MATCH` | it is there and must not be: `empty` in a chat with a name (a call could start in an old chat), or an End button without a call |
| `SIGNED OUT` | the app shows its sign-in page (the picture `signin`), or none of its pages while the login keyring is locked: see "Signing in". No other line is shown |
| `NOT SHOWN` | the app shows this picture only on another page, so nothing was checked; the line has the date of its last match |

**No single look can check all pictures**, because the command never opens a page: a chat shows only "New chat", the empty page also `empty` and `composer`, a call one End button. On the empty page the app draws "New chat" as chosen, so there a miss of `newchat` alone is `NOT SHOWN`: a call starts from that page without it. A chat that has no name yet looks like the empty page to this command and gives a `NO MATCH` though nothing is wrong.

`--alert`, for a timer, also posts one item to the human's Inbox when something is wrong, and not again until that picture matched in between. No answer from the helper is a failure too.

## New pictures (`etc/calls/cct-call-recal`)
1. On the app's display open the page that shows the button. As the user the calls run as: `/usr/local/libexec/cct-call-recal grab --to <dir> <name> ...`, for example `--to /var/tmp/cct-call-pictures newchat`. Again for the next page, with the same folder. It moves the pointer to the corner, as a press does, and clicks nothing.
2. Open each `<name>.compare.png`: the installed picture on the left, the proposed one on the right. The place it proposes is the most similar one up to 40 pixels above or below the old one; `--at <name>=x,y` and `--size <name>=WxH` choose another.
   Each place is watched for 6 s. `empty` is refused when one pixel moves in that time: choose a part the animation does not reach, such as the inside of the composer.
3. The tool says for each file of the set whether it is the installed one, new, or was left in the folder before. Then it prints the command for root, `sudo /usr/local/libexec/cct-call-recal install <dir> <sha256>`. The number is that of `SHA256SUMS` in the folder, which has the sums of the pictures and of the config with the new positions. Root's step takes only files with those sums, only pictures the press helper accepts,
   and only a config in which the press helper reads nothing else than other positions. It moves the old set to `/usr/local/share/cct-call-press.<date>.0` and the old config to `/etc/cct-call-press.conf.<date>.0`. Nothing is deleted.
4. `cct calls check`. After a new `empty.ppm` do the proof above again, by hand: `cct calls check` says `WRONG MATCH` in a chat with a name, but a chat without one looks right to it.

**One more look, without new pictures.** A picture may have several known looks: `newchat.ppm` and every `newchat-*.ppm` next to it (up to 8, same size, root's and writable by root alone, like the rest; the same holds for the other names). A match with any of them counts, by the same rule as before. When a call does not start because the "New chat" button looks different, the refusal ends with `sudo /usr/local/libexec/cct-call-recal add <sha>, look first: <home>/.cct/calls/newchat-seen.ppm`. That file is the piece of the screen the helper compared (0600, only the last one). It is the most similar piece within 40 pixels, so it can be something else, such as the title of a chat in the side bar, and after `add` every local user can read it. Open it, and run the command only when it shows the "New chat" button and nothing else. To take a wrong one back, as root move `newchat-<digits>.ppm` out of `/usr/local/share/cct-call-press/`. `add` takes only that file with that sum. `install` carries the other looks over when their picture did not change.

**The same at the hang-up.** `end` looks for an end button for 8 s, as the app may draw it another way while it talks, always at the configured points and by the same rule. When it finds none, the refusal starts with `THE APP'S VOICE CALL MAY STILL BE ON` and keeps the place most like an end button in `<home>/.cct/calls/<name>-seen.ppm` (`end`, `end_bar` or `end_empty`), with `cct-call-recal add <sha> <name>`. **Add it only when it shows the END button of a running call, not the voice or send button.** Such a picture can hold a piece of a chat, and `add` makes it readable for all local users. When the call was over already, that place shows the voice button: `end` keeps no picture that looks like a known look of `composer` or `newchat`, and `add` refuses one. The voice button at the bottom of a chat has no picture of its own, so look before you add. A button that has a known look within 40 pixels of its point is said as moved: take new positions with `grab`, nothing is kept.

The helper finds the display's cookie by the host's own facts: where `/run/cct-call/host` and `/run/cct-call/dash` have two owners (not migrated) it is `~/.Xauthority`, where they have one `~/.cct/calls/Xauthority`; when that cannot be told, the second when the file is there.

The folder must be your own and writable by nobody else; another one, or a link, is refused, because what lies in it goes into the set. Every local user can read it, and a picture can show more than the button, such as a chat's title next to it: look at them before you leave them there.

All six call routes refuse a peer that `X-Cct-Peer` says is not the owner's, even while the dash's peer check only logs (`CCT_DASH_PEER_CHECK=log`). "Owner only" keeps out other people and
other local users, not the owner's own agents: they run as the dash's user and can post their own offer. So a voice heard in the app is not proof of the human.
