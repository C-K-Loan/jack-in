#!/usr/bin/env bash
#
# =============================================================================
# CCT CALLS: the root-owned files on the call host (docs/CALLS-BRIDGE.md, "Deploy")
# =============================================================================
#
# Installs the press helper, the picture tool, the audio service, the app's tool server and the
# test call's ticket program for the user the calls run as: the human's own, the one the dashboard
# runs as. Root runs it, from a folder only root can write: a checkout is writable for every agent, so
# neither this file nor its sums prove anything there. The docs have the lines that put this file and
# the seven beside it into such a folder and compare this file with the sha256 of the deploy note.
#
#   bash migrate-to-user.sh --user NAME [--from OLD] [--apply]
#   bash migrate-to-user.sh --back DATE [--apply]
#
#   --user NAME   the user the calls run as. It goes into /etc/cct-call-press.conf, which must exist
#   --from OLD    a user of its own that ran the calls until now. Its session is ended and does not
#                 start at boot any more. Its account, home and unit files stay as they are.
#                 It must be the user the config names now: root ends the WHOLE session of this name
#   --back DATE   undo the run of that date by its record, /etc/cct-call-migrated.DATE, also one that
#                 stopped halfway: the copies are put back, a file that was new is moved aside, what
#                 lay in the call folders gets its old owner, and OLD's session starts again
#   --apply       do it. Without it every check is made and nothing is changed
#
# Nothing is deleted: a file that is replaced is kept as <file>.<date>. When it is done, calls are
# switched off, whatever they were before; `cct calls on` is the last step of the person.
# It checks everything before it changes anything, and stops at the first thing that is wrong. From the
# first change on it prints the way back, also when it stops.
# =============================================================================
set -euo pipefail
export LC_ALL=C
umask 022

ETC=/etc
LIBEXEC=/usr/local/libexec
STATE=/var/lib/cct-call
RUN=/run/cct-call

SUMS="
2c24a5c8d824a162851488ea9a8383e5fcec5a10561f3628d08b23ac2e87c99f cct-call-press
2449057162ac1b01a98ca6d3e7771a7fe018148203591d587d61b6811efdd565 cct-call-recal
5021190ddcdf642770a437565c635d9e13c1d11658afcecd64f359b48f9e8adc cct-call-host
66f38a972ff6f0b5674c0c75c4173405586cd11debd7f833dab95e68726f14a7 cct-call-mcp
c4d61b15f6dc1efc3bd4e6ec29e118337feb907b4b5b08a86db38342cb8e3711 cct-call-smoke-ticket
afd135dc1bf6a1e496e3a95ba6b7a4979a2e77f8fe264678121b473b6e72d37d cct-call-host.service
3dc726ede20eb18fe6c32fd5394ed6a0cb226707fd92504e3337c2029de429e3 cct-call.tmpfiles.conf
"
HERE="$(cd "$(dirname "$0")" && pwd)"
CONF="$ETC/cct-call-press.conf"
STAMP="$(date +%Y%m%dT%H%M%S)"
die() { echo "STOP: $*" >&2; exit 1; }
record() { echo "$ETC/cct-call-migrated.$1"; }

NEW="" OLD="" BACK="" APPLY="false"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) NEW="${2:-}"; shift 2 || die "--user needs a name" ;;
    --from) OLD="${2:-}"; [[ -n $OLD ]] || die "--from needs a name"; shift 2 ;;
    --back) BACK="${2:-}"; [[ $BACK =~ ^[0-9]{8}T[0-9]{6}$ ]] || die "--back needs the date of the copies, like 20260102T030405"; shift 2 ;;
    --apply) APPLY="true"; shift ;;
    *) die "unknown option $1 (see the head of this file)" ;;
  esac
done
act() { if [[ $APPLY == "true" ]]; then echo "+ $*"; "$@"; else echo "(dry run) $*"; fi; }
number() { # number <name>: the uid of a user that may be used here
  local uid
  [[ $1 =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "not a plain user name: '$1'"
  uid="$(id -u "$1")" || die "there is no user $1"
  [[ $uid -ne 0 ]] || die "$1 is root"
  echo "$uid"
}

if [[ -n $BACK ]]; then
  STAMP="$STAMP.back" # never the name of a copy of the run itself
  [[ $(id -u) -eq 0 ]] || die "root runs this"
  [[ -z $NEW$OLD ]] || die "--back takes the names from the record: leave --user and --from out"
  [[ -r $(record "$BACK") ]] || die "there is no $(record "$BACK"): no run of that date changed anything"
  [[ ! -e $RUN/host/live ]] || die "a call is up: hang up first"
  mapfile -t RECORD <"$(record "$BACK")"
  for line in "${RECORD[@]}"; do
    read -r word rest <<<"$line"
    case "$word" in
      user) NEW="$rest"; [[ ! -d $STATE/ask ]] || act runuser -u "$NEW" -- touch "$STATE/ask/off" || die "cannot switch calls off" ;;
      from) OLD="$rest" ;;
      file)
        [[ ! -e $rest ]] || act mv -T "$rest" "$rest.$STAMP"
        [[ ! -e $rest.$BACK ]] || act cp -p "$rest.$BACK" "$rest" ;;
      owner) # only what is still the new user's: the folders are theirs to write
        read -r owner path <<<"$rest"
        act chown -h --from="$NEW" "$owner" "$path" || echo "($path is not there any more)" ;;
      *) die "$(record "$BACK") has a line this does not know: $line" ;;
    esac
  done
  [[ ! -e $ETC/tmpfiles.d/cct-call.conf ]] || act systemd-tmpfiles --create "$ETC/tmpfiles.d/cct-call.conf"
  [[ -z $OLD ]] || act loginctl enable-linger "$OLD"
  [[ $APPLY == "true" ]] || { echo "DRY RUN: nothing was changed. Use --apply to act."; exit 0; }
  echo "Done; calls are off. What this took away is kept as <file>.$STAMP."
  echo "Then, with the cct of before: 'cct calls on', as root 'rm $STATE/held/off', and 'cct calls check'."
  exit 0
fi

# ---- every check first
[[ $(id -u) -eq 0 ]] || die "root runs this (docs/CALLS-BRIDGE.md, \"Deploy\")"
[[ "$(stat -c '%u %a' "$HERE")" == "0 700" ]] || die "$HERE must be a folder of root with mode 0700"
new_uid="$(number "$NEW")"
getent group "$NEW" >/dev/null || die "there is no group $NEW: the call folders need one"
if [[ -n $OLD ]]; then
  old_uid="$(number "$OLD")"
  [[ $old_uid -ne $new_uid ]] || die "$OLD and $NEW are the same user"
fi
[[ -r $CONF ]] || die "cannot read $CONF: it comes first"
[[ "$(grep -c '^\[press\]$' "$CONF")" == 1 ]] || die "$CONF needs one line [press]"
[[ ! -e $RUN/host/live ]] || die "a call is up: hang up first"
named() { # named <key>: its value in the config, or nothing
  sed -nE "s/^[[:space:]]*$1[[:space:]]*[=:][[:space:]]*(.*[^[:space:]])[[:space:]]*\$/\1/Ip" "$CONF"
}
dash="$(named dash_user)"
[[ -z $dash || $NEW == "$dash" ]] || die "$CONF says that the dashboard runs as $dash, not as $NEW"
if [[ -n $OLD ]]; then
  # a wrong name here would end the dashboard, every agent and tmux
  [[ -n $dash ]] || die "$CONF has no dash_user line (a host that was moved has none): no session is ended"
  runs="$(named user)"
  [[ $OLD == "${runs:-cct-voice}" ]] || die "the calls run as ${runs:-cct-voice} by $CONF, not as $OLD: its session is not ended"
  [[ $OLD != "${SUDO_USER:-}" ]] || die "$OLD is who runs this: its session is not ended"
  [[ $OLD != "$dash" ]] || die "$OLD is the user of the dashboard: its session is not ended"
  echo "ends the session of $OLD (uid $old_uid): $(pgrep -c -u "$old_uid" || true) processes"
fi

# the reviewed bytes, read once: what is checked is what is installed
declare -A TEXT
while read -r sum name; do
  [[ -n $sum ]] || continue
  TEXT[$name]="$(cat "$HERE/$name"; echo .)"
  [[ "$(printf '%s' "${TEXT[$name]%.}" | sha256sum)" == "$sum  -" ]] || die "$name is not the reviewed file"
done <<<"$SUMS"

put() { # put <mode> <file> <text>
  local mode="$1" file="$2" text="$3"
  if [[ $APPLY != "true" ]]; then echo "(dry run) install $file"; return; fi
  # the record comes after a whole copy: for --back, a file in it without a copy was new
  if [[ -e $file ]]; then cp -p "$file" "$file.$STAMP.part"; mv -T "$file.$STAMP.part" "$file.$STAMP"; fi
  echo "file $file" >>"$(record "$STAMP")"
  printf '%s' "$text" | install -D -o root -g root -m "$mode" /dev/stdin "$file"
  printf '%s' "$text" | cmp - "$file" || die "$file is not what was to be installed"
  echo "+ installed $file"
}
mine() { local t="${TEXT[$1]%.}"; printf '%s.' "${t//@CALL_USER@/$NEW}"; }

# ---- from here on something changes, and what does is in the record
way_back() {
  cat <<EOF
Way back (docs/CALLS-BRIDGE.md, "The way back"), in this order:
  as $NEW, if it ran already:   bash etc/calls/host-setup.sh --remove --apply
  as root:                      bash $HERE/migrate-to-user.sh --back $STAMP --apply${OLD:+
    (it starts the session of $OLD again: loginctl enable-linger $OLD)}
  with the cct of before (this one does not know held/off, so "cct calls check" and "turn on" in the
  call bar need the old one too):   cct calls on;   as root: rm $STATE/held/off;   cct calls check
EOF
}
if [[ $APPLY == "true" ]]; then
  trap 'echo "STOP: it did not reach its end; some files may be new and some old." >&2; way_back >&2' EXIT
  printf 'user %s\n%s' "$NEW" "${OLD:+from $OLD$'\n'}" >"$(record "$STAMP")"
fi

# ---- the old user's session ends, now and at every boot
if [[ -n $OLD ]]; then
  act loginctl disable-linger "$OLD"
  act loginctl terminate-user "$OLD" || echo "($OLD had no session)"
  if [[ $APPLY == "true" ]]; then
    for _ in $(seq 1 60); do pgrep -u "$old_uid" >/dev/null || break; sleep 1; done
    rc=0; pgrep -u "$old_uid" >/dev/null || rc=$?
    [[ $rc -eq 1 ]] || die "$OLD still has processes; nothing was installed"
  fi
fi

# ---- the config: one user, everything else as it was
conf="$(grep -viE '^[[:space:]]*(user|dash_user)[[:space:]]*[=:]' "$CONF" | sed "s/^\[press\]\$/[press]\nuser = $NEW/"; echo .)"
put 0644 "$CONF" "${conf%.}"

# ---- the files
for name in cct-call-press cct-call-recal cct-call-host cct-call-mcp cct-call-smoke-ticket; do
  put 0755 "$LIBEXEC/$name" "${TEXT[$name]%.}"
done
unit="$(mine cct-call-host.service)"; put 0644 "$ETC/systemd/user/cct-call-host.service" "${unit%.}"
tmp="$(mine cct-call.tmpfiles.conf)"; put 0644 "$ETC/tmpfiles.d/cct-call.conf" "${tmp%.}"
act systemd-tmpfiles --create "$ETC/tmpfiles.d/cct-call.conf"
# as that user: the folder is theirs, so root must not write into it
act runuser -u "$NEW" -- touch "$STATE/ask/off"

# ---- what the old user left in the folders that are the new user's now. Never the two parents and never
# smoke/. The new user can write there meanwhile: so chown looks again that a file is the old user's, and
# nothing deeper is touched, where a folder on the way could be swapped for a link.
if [[ -n $OLD ]]; then
  for dir in "$STATE/ask" "$RUN/host" "$RUN/dash"; do
    [[ -d $dir ]] || continue
    while read -r owner path; do
      [[ $APPLY != "true" ]] || echo "owner $owner $path" >>"$(record "$STAMP")"
      act chown -h --from="$old_uid" "$NEW:$NEW" "$path"
    done < <(find "$dir" -xdev -mindepth 1 -maxdepth 1 -user "$old_uid" ! -path $'*\n*' -printf '%U:%G %p\n')
  done
fi

[[ $APPLY == "true" ]] || { echo "DRY RUN: every check passed, nothing was changed. Use --apply to act."; exit 0; }
trap - EXIT
cat <<EOF

Done; calls are off. Next, as $NEW from the checkout: bash etc/calls/host-setup.sh --apply, and what it prints.
EOF
way_back
