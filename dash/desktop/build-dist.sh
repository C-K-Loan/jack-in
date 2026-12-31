#!/bin/sh
# Build the desktop installers for THIS machine and drop them, renamed, into the dash's download folder (~/.cct/desktop-dist by default).
# Linux: .deb + AppImage. macOS: .dmg. Windows (Git Bash): .msi + setup .exe. Nothing is uploaded; no signing. Heavy: run it under nice (the script does).
# Usage: sh dash/desktop/build-dist.sh --public|--lab [DEST]
#   --public  the app anyone may have: opens http://127.0.0.1:8765, trusts no private DNS suffix. Takes no setting from this machine.
#   --lab     an app for your own dash. Needs all three settings, from the environment or as KEY=value lines in ~/.config/cct-dash-desktop/build.env:
#               CCT_DESKTOP_URL               the dash the app opens
#               CCT_DESKTOP_TRUSTED_SUFFIXES  comma list of private DNS suffixes the app also trusts
#               CCT_DESKTOP_ID                app identifier; keep it the same from build to build, the OS knows the app by it
# The settings are fixed in the app when it is built; a built app reads none of them.
set -eu
MODE="${1:-}"
case "$MODE" in --public|--lab) shift ;; *) echo "usage: build-dist.sh --public|--lab [DEST]" >&2; exit 2 ;; esac
[ -f "$HOME/.cargo/env" ] && . "$HOME/.cargo/env"
cd "$(dirname "$0")/src-tauri"
DEST="${1:-$HOME/.cct/desktop-dist}"
# one target folder per kind, so an old installer of the other kind is never picked up below
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$HOME/.cache/cct-dash-desktop-target}/${MODE#--}"
case "$(uname -s)" in Linux) OS=linux ;; Darwin) OS=macos ;; MINGW*|MSYS*|CYGWIN*) OS=windows ;; *) echo "unsupported OS" >&2; exit 1 ;; esac
case "$(uname -m)" in x86_64|amd64) ARCH=x86_64 ;; aarch64|arm64) ARCH=aarch64 ;; *) echo "unsupported CPU" >&2; exit 1 ;; esac
unset TAURI_CONFIG
if [ "$MODE" = --public ]; then
  unset CCT_DESKTOP_URL CCT_DESKTOP_TRUSTED_SUFFIXES CCT_DESKTOP_ID
  set --
  echo "building the public app"
else
  CONF="$HOME/.config/cct-dash-desktop/build.env"
  # read as text, never run
  setting() { [ ! -f "$CONF" ] || sed -n "s/^$1=//p" "$CONF" | tail -n 1 | tr -d '\r'; }
  bad() { echo "--lab: $1 is missing or not valid: '$2' (environment or $CONF)" >&2; exit 2; }
  URL="${CCT_DESKTOP_URL:-$(setting CCT_DESKTOP_URL)}"
  SUFFIXES="${CCT_DESKTOP_TRUSTED_SUFFIXES:-$(setting CCT_DESKTOP_TRUSTED_SUFFIXES)}"
  ID="${CCT_DESKTOP_ID:-$(setting CCT_DESKTOP_ID)}"
  case "$URL" in *[!A-Za-z0-9.:/_-]*) bad CCT_DESKTOP_URL "$URL" ;; http://?*|https://?*) ;; *) bad CCT_DESKTOP_URL "$URL" ;; esac
  case ",$SUFFIXES," in *[!A-Za-z0-9.,-]*|*,,*|*..*|*,.*|*.,*) bad CCT_DESKTOP_TRUSTED_SUFFIXES "$SUFFIXES" ;; esac
  case "$ID" in ''|*[!A-Za-z0-9.-]*) bad CCT_DESKTOP_ID "$ID" ;; esac
  export CCT_DESKTOP_URL="$URL" CCT_DESKTOP_TRUSTED_SUFFIXES="$SUFFIXES"
  set -- --config "{\"identifier\":\"$ID\",\"build\":{\"frontendDist\":\"$URL\"}}"
  echo "building your own app: dash $URL, trusted suffixes $SUFFIXES, id $ID"
fi
command -v cargo-tauri >/dev/null 2>&1 || cargo install tauri-cli --version "^2" --locked
if [ "$OS" = linux ]; then BUNDLES="deb,appimage"; elif [ "$OS" = macos ]; then BUNDLES="dmg"; else BUNDLES="msi,nsis"; fi
nice -n 19 cargo test
nice -n 19 cargo tauri build --bundles "$BUNDLES" "$@"
OUT="$CARGO_TARGET_DIR/release/bundle"
mkdir -p "$DEST"
for f in "$OUT"/deb/*.deb "$OUT"/appimage/*.AppImage "$OUT"/dmg/*.dmg "$OUT"/msi/*.msi "$OUT"/nsis/*.exe; do
  [ -f "$f" ] || continue
  ext="${f##*.}"
  cp "$f" "$DEST/cct-dash-desktop-$OS-$ARCH.$ext"
  echo "-> $DEST/cct-dash-desktop-$OS-$ARCH.$ext"
done
