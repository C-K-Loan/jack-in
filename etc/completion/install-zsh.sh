#!/bin/sh
# Run ON the host that uses zsh (stdin: `ssh <host> sh -s < install-zsh.sh`, with cct.zsh already
# copied to ~/.cct-completion.zsh). Idempotent. Adds one marked block to ~/.zshrc that runs
# compinit if needed and sources the file, and removes the old bashcompinit lines (they define
# a bash-style `_cct` that would clash with the native one). A backup is kept once.
# ~/.zshrc is written in place, so a link into a dotfiles repo stays a link and the mode is kept.
set -eu
rc="$HOME/.zshrc"
[ -f "$rc" ] || : >"$rc"
[ -f "$rc.cct-bak" ] || cp "$rc" "$rc.cct-bak"
tmp=$(mktemp "$rc.cct-tmp.XXXXXX")
trap 'rm -f "$tmp"' EXIT
# drop the old bash-script lines and any earlier copy of our block
sed -e '/^source ~\/\.cct-completion\.bash$/d' \
    -e '/^# cct tab completion (bash script via bashcompinit)/d' \
    -e '/^# >>> cct zsh completion >>>$/,/^# <<< cct zsh completion <<<$/d' "$rc" >"$tmp"
cat >>"$tmp" <<'BLOCK'
# >>> cct zsh completion >>>
(( $+functions[compdef] )) || { autoload -Uz compinit && compinit -u; }
[ -r ~/.cct-completion.zsh ] && source ~/.cct-completion.zsh
# <<< cct zsh completion <<<
BLOCK
cat "$tmp" >"$rc" || {
    trap - EXIT
    echo "could not write $rc; the full new content is in $tmp" >&2
    exit 1
}
echo "zsh completion block in $rc"
