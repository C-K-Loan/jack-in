#!/usr/bin/env bash
# Build tmux 3.4 from the upstream tag plus the 2-line backport of upstream e5a2a25f (issue #4980,
# control_write NULL deref on a half-identified control client) and 1508bec9 (#5357, never notify a
# client that is exiting). Installs into ~/.local/opt/tmux-3.4-cct1/ (no sudo, nothing on PATH).
#
#   scripts/tmux-patched/build.sh            build + install
#   scripts/tmux-patched/build.sh --check    only check the build dependencies
#
# The source archive is pinned by SHA256: anything else is refused before it is unpacked.
#
# Env: PREFIX (default ~/.local/opt/tmux-3.4-cct1), TMUX_TARBALL (a local copy of that same archive
# instead of the download), JOBS (default 4). Use the result with CCT_TMUX_BIN=$PREFIX/bin/tmux.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/.local/opt/tmux-3.4-cct1}"
JOBS="${JOBS:-4}"
URL="https://github.com/tmux/tmux/archive/refs/tags/3.4.tar.gz"
# of the archive of tag 3.4 = commit 9ae69c3795ab5ef6b4d760f6398cd9281151f632 (fetched 2026-12-23)
SHA256="ec7ddf021a0a1d3778862feb845fd0c02759dcdb37ba5380ba4e0038164f7187"
PATCH="$HERE/control-notify-3.4.patch"

missing_pkgs=()
need_cmd() { command -v "$1" >/dev/null 2>&1 || missing_pkgs+=("$2"); }
need_pkg() { dpkg -s "$1" >/dev/null 2>&1 || missing_pkgs+=("$1"); }

need_cmd gcc build-essential
need_cmd make build-essential
need_cmd bison bison
need_cmd autoconf autoconf
need_cmd automake automake
need_cmd pkg-config pkg-config
need_pkg libevent-dev
need_pkg libncurses-dev

if ((${#missing_pkgs[@]})); then
    uniq_pkgs="$(printf '%s\n' "${missing_pkgs[@]}" | sort -u | tr '\n' ' ')"
    echo "tmux-patched/build.sh: missing build dependencies. Ask the machine's admin to run:" >&2
    echo "    sudo apt install ${uniq_pkgs}" >&2
    echo "(libevent-dev libncurses-dev bison autoconf automake pkg-config are all needed.)" >&2
    exit 2
fi
if [[ "${1:-}" == "--check" ]]; then
    echo "tmux-patched/build.sh: build dependencies present"
    exit 0
fi
[[ -f "$PATCH" ]] || { echo "tmux-patched/build.sh: missing $PATCH" >&2; exit 2; }

work="$(mktemp -d "${TMPDIR:-/tmp}/tmux-3.4-cct1.XXXXXX")"
trap 'rm -rf "$work"' EXIT

tarball="${TMUX_TARBALL:-}"
if [[ -z "$tarball" ]]; then
    tarball="$work/tmux-3.4.tar.gz"
    curl -fsSL --max-time 120 -o "$tarball" "$URL"
fi
got="$(sha256sum < "$tarball" | cut -d' ' -f1)"
if [[ "$got" != "$SHA256" ]]; then
    echo "tmux-patched/build.sh: refusing $tarball: sha256 is $got, not the pinned $SHA256" >&2
    exit 1
fi
tar -xzf "$tarball" -C "$work"
src="$(find "$work" -maxdepth 1 -type d -name 'tmux-*' | head -n 1)"
[[ -n "$src" ]] || { echo "tmux-patched/build.sh: no tmux-* dir in the tarball" >&2; exit 1; }

patch -p1 -d "$src" < "$PATCH"
cd "$src"
[[ -x ./configure ]] || sh autogen.sh
./configure --prefix="$PREFIX"
nice -n 19 make -j"$JOBS"
make install
"$PREFIX/bin/tmux" -V
echo "installed: $PREFIX/bin/tmux  (use: CCT_TMUX_BIN=$PREFIX/bin/tmux)"
