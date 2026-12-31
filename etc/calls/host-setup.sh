#!/usr/bin/env bash
#
# =============================================================================
# CCT CALLS: the Claude app's session on the call host (docs/CALLS-BRIDGE.md)
# =============================================================================
#
# Sets up, in the account you run it as, what a voice call needs beside the root-owned files of
# migrate-to-user.sh: the Claude desktop app on a screen of its own (Xvfb), its sound devices, and the cct
# tools in its config. The app is your own Claude app, with your own login and all of its tools.
# Run it as the user the calls run as (the one the dashboard runs as), never as root. It asks for
# sudo for the packages and for lingering only.
#
# USAGE
#   bash host-setup.sh [--agent NAME] [--vnc-port N] [MODE]
#
#   --agent NAME   the call agent (CCT_CALL_NAME; default call-master). cct takes what the app's own
#                  shell does for this agent's, never for the human's
#   --vnc-port N   loopback port of the view for the sign-in (default 5910)
#
#   MODE (default: a dry run, which prints every action and changes nothing)
#     --apply            do it; it can be run again
#     --sign-in          open the VNC view for one visit, with a new password it prints once
#     --check            PASS/FAIL per item, exit 0 only if all PASS
#     --remove           undo, dry run
#     --remove --apply   undo: stops the units and moves their files aside, deletes nothing
#
# WHAT IT LEAVES ALONE
#   * Your default speaker and microphone. Only the app's unit names the call devices.
#   * Your keyring: the app uses it as it is. While it is locked the app is signed out.
#   * Your login: you sign in yourself, over the VNC view; nothing here reads it.
#   * Files that differ are kept beside the new ones as <file>.<date>.
#
# The screen has a cookie file of its own: an empty one would let every local user in, so a bad one
# stops the script. The VNC view is a way to a shell as you: it listens on loopback, ends when the
# viewer leaves or after 30 minutes, and does not start by itself. --apply restarts PipeWire once: your
# own sound drops for a moment.
# =============================================================================

set -euo pipefail
umask 022

DISPLAY_NO=":99"                      # the press helper looks at this one
SCREEN="1280x900x24"
VNC_PORT="5910"
AGENT="call-master"
CONFIG="$HOME/.config"
PRIVATE="$HOME/.cct/calls"            # 0700; the sandbox of an agent's commands denies ~/.cct
COOKIE="$PRIVATE/Xauthority"          # the press helper reads this one
VNC_PASS="$PRIVATE/vnc-password"      # x11vnc removes it once it has read it
UNITS="$CONFIG/systemd/user"
DROPIN="$CONFIG/pipewire/pipewire.conf.d/99-cct-call.conf"
APP_CONFIG="$CONFIG/Claude/claude_desktop_config.json"
MCP="/usr/local/libexec/cct-call-mcp"
LIVE="/run/cct-call/host/live"         # it is there while a call is up
STAMP="$(date +%Y%m%dT%H%M%S)"

HOST_PKGS=(curl gpg xvfb openbox x11vnc xauth pipewire pipewire-pulse wireplumber pulseaudio-utils imagemagick gnome-keyring dbus-user-session iproute2)
APP_PKG="claude-desktop"
APP_BIN="/usr/bin/claude-desktop"
APT_KEY_URL="https://downloads.claude.ai/claude-desktop/key.asc"
APT_KEYRING="/usr/share/keyrings/claude-desktop-archive-keyring.asc"
APT_LIST_FILE="/etc/apt/sources.list.d/claude-desktop.list"
APT_REPO_LINE="deb [signed-by=${APT_KEYRING}] https://downloads.claude.ai/claude-desktop/apt/stable stable main"
APT_KEY_FPR="31DDDE24DDFAB679F42D7BD2BAA929FF1A7ECACE"

UNIT_XVFB="cct-call-screen.service"
UNIT_WM="cct-call-wm.service"
UNIT_APP="cct-call-app.service"
UNIT_VNC="cct-call-vnc.service"

MIC_SINK="cct-call-mic"            # the audio service plays the caller INTO this sink
MIC_SOURCE="cct-call-mic.monitor"  # its monitor (Chromium ignores monitors)
VOICE_SOURCE="cct-call-voice"      # a real source over it: what the app records from
OUT_SINK="cct-call-out"            # the app plays TO this sink; the audio service taps its monitor

die() { echo "$*" >&2; exit 2; }
say() { printf '%s\n' "$*"; }
hdr() { printf '\n== %s ==\n' "$*"; }

MODE="setup" APPLY="false" DRY_RUN="false"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN="true" ;;
    --apply) APPLY="true" ;;
    --check) MODE="check" ;;
    --sign-in) MODE="signin" ;;
    --remove) MODE="remove" ;;
    --agent) [[ $# -ge 2 ]] || die "--agent needs a name"; AGENT="$2"; shift ;;
    --vnc-port) [[ $# -ge 2 ]] || die "--vnc-port needs a number"; VNC_PORT="$2"; shift ;;
    -h|--help) sed -n '2,/^# =*$/!{/^set -/q;s/^# \{0,1\}//p}' "$0"; exit 2 ;;
    *) die "Unknown option: $1 (see --help; the default is a dry run)" ;;
  esac
  shift
done
[[ $DRY_RUN == "false" ]] || APPLY="false"
[[ $(id -u) -ne 0 ]] || die "run it as the user the calls run as, not as root"
[[ $AGENT =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ ]] || die "--agent: not an agent's name: $AGENT"
[[ $VNC_PORT =~ ^[0-9]{4,5}$ ]] && (( 10#$VNC_PORT >= 1024 && 10#$VNC_PORT <= 65535 )) \
  || die "--vnc-port: need a port from 1024 to 65535"

run() { # run <label> <argv...>: printed in a dry run, done with --apply
  local label="$1"; shift
  if [[ $APPLY == "true" ]]; then say "$label"; "$@"; else say "(dry run) $label :: $(printf '%q ' "$@")"; fi
}

put() { # put <file>: its new content on stdin; what differs is kept with the date
  local file="$1" text
  text="$(cat; echo .)"; text="${text%.}"
  if [[ -f $file && "$(cat "$file"; echo .)" == "$text." ]]; then say "ok: $file"; return; fi
  if [[ $APPLY != "true" ]]; then say "(dry run) write $file:"; sed 's/^/    | /' <<<"$text"; return; fi
  mkdir -p "${file%/*}"
  [[ ! -e $file ]] || cp -p "$file" "$file.$STAMP"
  printf '%s' "$text" > "$file"
  say "wrote $file"
}

pkg_installed() { dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -qx 'install ok installed'; }

step_packages() {
  hdr "PACKAGES"
  local missing=() p fpr
  for p in "${HOST_PKGS[@]}"; do pkg_installed "$p" || missing+=("$p"); done
  if [[ ${#missing[@]} -gt 0 ]]; then
    run "refresh the package lists" sudo apt-get update
    run "install ${missing[*]}" sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
  fi
  if pkg_installed "$APP_PKG"; then say "ok: all packages are there"; return; fi
  run "download Anthropic's signing key" sudo curl -fsSLo "$APT_KEYRING" "$APT_KEY_URL"
  if [[ $APPLY == "true" ]]; then
    fpr="$(gpg --show-keys --with-colons "$APT_KEYRING" 2>/dev/null | awk -F: '/^pub/ {n++} /^fpr/ && !f {f=$10} END {print n, f}')"
    [[ $fpr == "1 $APT_KEY_FPR" ]] || die "ABORT: the key file is not the one expected key: $fpr"
  fi
  run "add Anthropic's package source" sudo sh -c 'printf "%s\n" "$1" > "$2"' sh "$APT_REPO_LINE" "$APT_LIST_FILE"
  run "refresh the package lists" sudo apt-get update
  run "install $APP_PKG" sudo env DEBIAN_FRONTEND=noninteractive apt-get install -y "$APP_PKG"
}

cookie_ok() { xauth -f "$COOKIE" list 2>/dev/null | awk -v d="$DISPLAY_NO" '$1 ~ (d "$") {f=1} END {exit !f}'; }

step_screen() {
  hdr "THE APP'S SCREEN"
  # the cookie is on no command line: every local user can read those, and it opens a shell as you
  if [[ -e $COOKIE ]]; then
    cookie_ok || die "ABORT: $COOKIE has no cookie for $DISPLAY_NO, and a screen with such a file lets every local user in. Move it away and run this again."
    say "ok: $COOKIE"
  else
    run "make the cookie of the screen" sh -c 'umask 077; mkdir -p "${1%/*}" && chmod 700 "${1%/*}" && printf "add %s . %s\n" "$2" "$(mcookie)" | xauth -q -f "$1" source -' sh "$COOKIE" "$DISPLAY_NO"
    [[ $APPLY != "true" ]] || cookie_ok || die "ABORT: no cookie was made in $COOKIE"
  fi
  put "$UNITS/$UNIT_XVFB" <<EOF
[Unit]
Description=cct calls: the screen of the Claude app ($DISPLAY_NO)

[Service]
ExecStart=/usr/bin/Xvfb $DISPLAY_NO -screen 0 $SCREEN -nolisten tcp -auth $COOKIE
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
  put "$UNITS/$UNIT_WM" <<EOF
[Unit]
Description=cct calls: the window manager on $DISPLAY_NO
Requires=$UNIT_XVFB
After=$UNIT_XVFB

[Service]
UnsetEnvironment=WAYLAND_DISPLAY
Environment=DISPLAY=$DISPLAY_NO
Environment=XAUTHORITY=$COOKIE
ExecStart=/usr/bin/openbox
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
  # AI_AGENT and CCT_SEND_ORIGIN: the app's own shell inherits them, so cct never takes it for the human.
  # The devices are named here only, so the default ones of the session stay. No Wayland: the app
  # would open on the desktop of the session.
  put "$UNITS/$UNIT_APP" <<EOF
[Unit]
Description=cct calls: the Claude desktop app on $DISPLAY_NO
Requires=$UNIT_WM
After=$UNIT_WM pipewire-pulse.service wireplumber.service

[Service]
UnsetEnvironment=WAYLAND_DISPLAY
Environment=XDG_SESSION_TYPE=x11
Environment=DISPLAY=$DISPLAY_NO
Environment=XAUTHORITY=$COOKIE
Environment=PULSE_SINK=$OUT_SINK
Environment=PULSE_SOURCE=$VOICE_SOURCE
Environment=AI_AGENT=cct-call
Environment=CCT_SEND_ORIGIN=$AGENT
ExecStart=$APP_BIN --password-store=gnome-libsecret --ozone-platform=x11
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
  # no [Install] and no Restart; x11vnc ends with its first viewer
  put "$UNITS/$UNIT_VNC" <<EOF
[Unit]
Description=cct calls: a view of the app's screen for the sign-in (loopback only)
Requires=$UNIT_WM
After=$UNIT_WM

[Service]
UnsetEnvironment=WAYLAND_DISPLAY
Environment=XDG_SESSION_TYPE=x11
ExecStart=/usr/bin/x11vnc -display $DISPLAY_NO -auth $COOKIE -rfbport $VNC_PORT -localhost -passwdfile rm:$VNC_PASS
RuntimeMaxSec=30min
EOF
}

# ---- sound
pw_dropin_content() {
  cat <<EOF
# CCT CALLS: persistent virtual audio nodes for the Claude desktop app.
# Created via context.objects (NOT 'pactl load-module', which vanishes on
# restart).
#   $OUT_SINK : the app's OUTPUT sink; the bridge taps $OUT_SINK.monitor
#               and streams it back to the caller.
#   $MIC_SINK : the bridge plays the caller's mic audio INTO this sink; its
#               monitor is $MIC_SOURCE.
context.objects = [
    {   factory = adapter
        args = {
            factory.name     = support.null-audio-sink
            node.name        = "$OUT_SINK"
            node.description = "CCT Call Out"
            media.class      = "Audio/Sink"
            audio.position   = [ FL FR ]
        }
    }
    {   factory = adapter
        args = {
            factory.name     = support.null-audio-sink
            node.name        = "$MIC_SINK"
            node.description = "CCT Call Mic"
            media.class      = "Audio/Sink"
            audio.position   = [ FL FR ]
        }
    }
]
# $VOICE_SOURCE : a REAL source (Audio/Source) over $MIC_SOURCE. Chromium/Electron
#               ignores monitor sources, so the app records from this one.
context.modules = [
    {   name = libpipewire-module-loopback
        args = {
            node.description = "CCT Call Voice"
            capture.props = {
                node.name           = "$VOICE_SOURCE.capture"
                target.object       = "$MIC_SINK"
                stream.capture.sink = true
                audio.position      = [ FL FR ]
            }
            playback.props = {
                node.name        = "$VOICE_SOURCE"
                media.class      = "Audio/Source"
                audio.position   = [ FL FR ]
            }
        }
    }
]
EOF
}

defaults() { pactl get-default-sink; pactl get-default-source; }
has_node() { pactl list short "$1" | awk -v n="$2" '$2 == n {f=1} END {exit !f}'; }

step_sound() {
  hdr "THE APP'S SOUND DEVICES"
  local before after i
  put "$DROPIN" < <(pw_dropin_content)
  if [[ $APPLY == "true" ]] && has_node sources "$VOICE_SOURCE"; then say "ok: the devices are there"; return; fi
  before="$(defaults 2>/dev/null || true)"
  say "NOTE: PipeWire starts again now. All sound of this account, yours too, drops for a moment."
  run "restart PipeWire" systemctl --user restart pipewire pipewire-pulse wireplumber
  [[ $APPLY == "true" ]] || return 0
  for i in $(seq 1 30); do ! has_node sources "$VOICE_SOURCE" 2>/dev/null || break; sleep 1; done
  has_node sources "$VOICE_SOURCE" || die "ABORT: PipeWire did not make $VOICE_SOURCE"
  after="$(defaults)"
  if [[ -n $before && $before != "$after" ]]; then
    say "the default devices changed; setting them back"
    { read -r i && pactl set-default-sink "$i"; read -r i && pactl set-default-source "$i"; } <<<"$before" \
      || say "WARNING: not set back. They were: ${before//$'\n'/, }"
  fi
}

# ---- the cct tools in the app's config
app_config() { # app_config check|write|remove: only our own entry is added or taken out
  python3 -I - "$1" "$APP_CONFIG" "$MCP" "$STAMP" <<'EOF'
import glob, json, os, sys
word, path, command, stamp = sys.argv[1:]
path = os.path.realpath(path)  # a link stays a link
KEPT = f"{path}.before-cct-call"

def load(name):
    try:
        with open(name, encoding="utf-8") as f:
            text = f.read()
        data = json.loads(text)
        if isinstance(data, dict) and isinstance(data.get("mcpServers", {}), dict):
            return text, data
    except ValueError:
        pass
    sys.exit(f"ABORT: {name} is not a config this can change; nothing was written")

def keep(name):
    """A dated name that nothing has yet."""
    n, new = 0, f"{name}.{stamp}"
    while os.path.lexists(new):
        n += 1
        new = f"{name}.{stamp}.{n}"
    return new

def write(name, text, mode):
    with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "w", encoding="utf-8") as f:
        os.fchmod(f.fileno(), mode)
        f.write(text)

def without(data):
    """The config without our entry, and without a list of servers that is empty then."""
    servers = {k: v for k, v in data.get("mcpServers", {}).items() if k != "cct-call"}
    out = {k: v for k, v in data.items() if k != "mcpServers" or servers}
    return {**out, "mcpServers": servers} if servers else out

there = os.path.exists(path)
text, data = load(path) if there else ("", {})
servers = data.get("mcpServers", {})
ours = any(isinstance(s, dict) and s.get("command") == command for s in servers.values())
if word == "check":
    sys.exit(0 if ours else 1)
mode = os.stat(path).st_mode & 0o777 if there else 0o600
if word == "write":
    if ours:
        sys.exit(print(f"ok: {path} has {command}"))
    if "cct-call" in servers:
        sys.exit(f"ABORT: {path} has another server called cct-call; nothing was written")
    data.setdefault("mcpServers", {})["cct-call"] = {"command": command, "args": []}
    new = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if there:
        write(keep(KEPT), text, mode)
    said = f"added {command} to {path}"
else:
    entry = servers.get("cct-call")
    if not isinstance(entry, dict) or entry.get("command") != command:
        sys.exit(print(f"ok: {path} has no entry of ours"))
    rest, new = without(data), None
    copies = sorted(glob.glob(f"{glob.escape(KEPT)}.*"), key=os.path.getmtime)
    old, was = load(copies[-1]) if copies else ("", {})
    if copies and without(was) == rest:
        new, said = old, f"put {copies[-1]} back as {path}"
    elif rest:  # settings the app or the human changed since then stay
        new, said = json.dumps(rest, indent=2, ensure_ascii=False) + "\n", f"took {command} out of {path}, which has changed since"
    if new is None:
        os.rename(path, keep(path))
        sys.exit(print(f"moved {path} aside: it had nothing else"))
if word == "remove":
    write(keep(path), text, mode)
half = keep(f"{path}.new")
write(half, new, mode)
os.replace(half, path)
print(said)
EOF
}

elsewhere() { # the app runs, and not from our unit: a second start would only wake that one
  ! systemctl --user is-active --quiet "$UNIT_APP" && pgrep -u "$(id -u)" -f "^[^ ]*/claude-desktop" >/dev/null
}

step_start() {
  hdr "START"
  run "keep this session up without a login" sudo loginctl enable-linger "$(id -un)"
  run "read the units" systemctl --user daemon-reload
  run "start the screen and the app, now and at boot" systemctl --user enable --now "$UNIT_XVFB" "$UNIT_WM" "$UNIT_APP"
  hdr "SIGN IN, ONCE, BY HAND"
  say "1. bash $0 --sign-in     (prints a password for one visit)"
  say "2. on your own computer: ssh -L $VNC_PORT:127.0.0.1:$VNC_PORT <this computer>, and a VNC viewer on localhost:$VNC_PORT"
  say "3. Sign in to Claude in the app. Set the cct-call tools and the app's shell to 'always allow', and nothing"
  say "   else: it holds in every chat of the app. Then close the viewer, which ends the view."
  say "4. systemctl --user enable --now cct-call-host.service     (the audio service, from migrate-to-user.sh)"
}

listeners() { ss -Hltnp "sport = :$VNC_PORT"; }
view_is_ours() { # the unit runs, and nobody but it listens on the port
  local pid
  systemctl --user is-active --quiet "$UNIT_VNC" || return 1
  pid="$(systemctl --user show "$UNIT_VNC" --property=MainPID --value)"
  [[ $pid =~ ^[1-9][0-9]*$ ]] || return 1
  listeners | awk -v me="127.0.0.1:$VNC_PORT" -v pid="pid=$pid," '!index($0, pid) {bad=1} $4 == me {ok=1} END {exit bad || !ok}'
}

mode_signin() {
  local word i there
  systemctl --user is-active --quiet "$UNIT_WM" || die "ABORT: the app's screen does not run; --apply comes first"
  ! systemctl --user is-active --quiet "$UNIT_VNC" || die "the view is open already; to end it: systemctl --user stop $UNIT_VNC"
  there="$(listeners)" || die "ABORT: cannot see who listens on port $VNC_PORT"
  [[ -z $there ]] || die "ABORT: another program listens on port $VNC_PORT, and it would get your password: --apply --vnc-port N sets another one, then --sign-in --vnc-port N"
  word="$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"  # VNC looks at 8 characters only
  [[ ${#word} -eq 8 ]] || die "ABORT: no random password"
  (umask 077; printf '%s\n' "$word" > "$VNC_PASS")
  systemctl --user start "$UNIT_VNC"
  for i in 1 2 3 4 5; do ! view_is_ours || break; sleep 1; done
  if ! view_is_ours; then
    systemctl --user stop "$UNIT_VNC" || true
    die "ABORT: the view did not open on 127.0.0.1:$VNC_PORT, or another program listens there; it is stopped (journalctl --user -u $UNIT_VNC)"
  fi
  say "The view is open on localhost:$VNC_PORT for one visit, 30 minutes at most. Password: $word"
}

FAILS=0
ck() { local d="$1"; shift; if "$@" >/dev/null 2>&1; then say "PASS: $d"; else say "FAIL: $d"; FAILS=$((FAILS+1)); fi; }
mode_check() {
  hdr "CHECK"
  local u
  ck "$APP_PKG is installed" pkg_installed "$APP_PKG"
  ck "this session stays up without a login" test "$(loginctl show-user "$(id -un)" --property=Linger --value 2>/dev/null)" = yes
  for u in "$UNIT_XVFB" "$UNIT_WM" "$UNIT_APP" cct-call-host.service; do
    ck "$u runs" systemctl --user is-active "$u"
    ck "$u starts at boot" systemctl --user is-enabled "$u"
  done
  ck "the screen has a real cookie" cookie_ok
  ck "the app's config has the cct call tools" app_config check
  ck "sound device $OUT_SINK" has_node sinks "$OUT_SINK"
  ck "sound device $MIC_SINK" has_node sinks "$MIC_SINK"
  ck "sound device $VOICE_SOURCE" has_node sources "$VOICE_SOURCE"
  ck "the VNC view is not running" test "$(systemctl --user is-active "$UNIT_VNC" 2>/dev/null)" != active
  say ""
  [[ $FAILS -eq 0 ]] || { say "RESULT: $FAILS check(s) FAILED."; exit 1; }
  say "RESULT: ALL PASS. The app's buttons and its sign-in: cct calls check. Its sound: cct calls smoke"
}

mode_remove() {
  hdr "REMOVE (moves files aside, deletes nothing; the app and its login stay)"
  local f
  run "stop the units" systemctl --user disable --now cct-call-host.service "$UNIT_VNC" "$UNIT_APP" "$UNIT_WM" "$UNIT_XVFB" \
    || say "WARNING: not every unit was there to stop"
  for f in "$UNITS/$UNIT_VNC" "$UNITS/$UNIT_APP" "$UNITS/$UNIT_WM" "$UNITS/$UNIT_XVFB" "$DROPIN"; do
    [[ ! -e $f ]] || run "move $f aside" mv -T "$f" "$f.$STAMP"
  done
  if [[ $APPLY == "true" ]]; then app_config remove; else say "(dry run) take $MCP out of $APP_CONFIG"; fi
  run "read the units" systemctl --user daemon-reload
  say "the sound devices go away when PipeWire starts again"
}

if [[ $APPLY == "true" && $MODE != "check" && -e $LIVE ]]; then die "ABORT: a call is up: hang up first"; fi
[[ $APPLY == "true" || $MODE == "check" || $MODE == "signin" ]] || say "DRY RUN: nothing will change. Use --apply to act."
case "$MODE" in
  check) mode_check ;;
  remove) mode_remove ;;
  signin) mode_signin ;;
  setup)
    if elsewhere; then
      [[ $APPLY != "true" ]] || die "ABORT: the Claude app is open in this account. Quit it first: there is one app per account, and it must start on $DISPLAY_NO."
      say "note: the Claude app is open in this account; --apply will refuse until you quit it"
    fi
    step_packages
    step_screen
    step_sound
    hdr "THE CCT TOOLS OF THE APP"
    if [[ $APPLY == "true" ]]; then app_config write; else app_config check || say "(dry run) add $MCP to $APP_CONFIG"; fi
    step_start
    ;;
esac
