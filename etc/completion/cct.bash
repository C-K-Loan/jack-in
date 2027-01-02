# cct bash completion. Completes: subcommands, session names (live tmux first, then
# mapped-but-dormant, then agents on OTHER hosts), accounts for switch, engines.
#
# FAST AND LOCAL BY CONSTRUCTION: tmux + mapping FILENAMES + one cache file. No python on the
# tab path, no transcript scans, and never ssh. Other hosts' agent names come from
# <CCT_DIR>/cache/remote-names, written by `cct ls --names --remote` (a read of the local replica
# of the central DB, also ssh-free). A cold cache is filled inline (one local read, ~70 ms);
# when it is older than ~2 minutes it is refreshed IN THE BACKGROUND and the stale copy is used
# for this TAB, so a warm completion never waits.
#
# Install: `make install-completion` (this host + ssh hosts), or copy this file to
#   ~/.local/share/bash-completion/completions/cct
_cct() {
    local cur prev
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    local subcmds="account adopt agent-status answer archive ask autorevive backup branch broadcast budget bus compact db digest doctor draft engine-args engines errors fleet-report gate-route grid handoff heartbeat hosts human-log idle inbox init journal kill log ls mcp migrate-cwds migrate-ids model monitor move org outbox paste peek plugin plugins pr project prompts push recover refresh-env register relocate rename rename-fleet repoint restart restore role roles rollback rollout run sandbox-model selfcheck send send-human set-fleet set-task settings sweep switch tag task teleport top transcripts unarchive uninstall up verify wait who widget worktree-clean yolo"
    # CCT_MAP_DIR / CCT_DIR normally live in ~/.cct/config (not the shell env), so read them from
    # there when unset; hosts differ (host-a: ~/.claude/tmux-sessions, host-b: ~/.cct/sessions).
    local map_dir="${CCT_MAP_DIR:-}" cct_dir="${CCT_DIR:-}"
    if [ -r "$HOME/.cct/config" ]; then
        [ -z "$map_dir" ] && map_dir=$(sed -n 's/^CCT_MAP_DIR=//p' "$HOME/.cct/config" | tail -1 | tr -d '"')
        [ -z "$cct_dir" ] && cct_dir=$(sed -n 's/^CCT_DIR=//p' "$HOME/.cct/config" | tail -1 | tr -d '"')
    fi
    map_dir="${map_dir:-$HOME/.claude/tmux-sessions}"
    cct_dir="${cct_dir:-$HOME/.cct}"

    _cct_remote_names() {
        local f="$cct_dir/cache/remote-names" st="$cct_dir/cache/remote-names.stamp"
        if [ ! -s "$f" ]; then
            # COLD (never written, or an earlier refresh left it empty): ask NOW. It is one
            # local replica read (~70 ms, no ssh), so a first TAB finds other hosts' agents
            # instead of printing nothing until the second one.
            mkdir -p "$cct_dir/cache" 2>/dev/null
            command cct ls --names --remote > "$f.$$" 2>/dev/null \
                && mv -f "$f.$$" "$f" || rm -f "$f.$$"
            touch "$st" 2>/dev/null
        elif [ ! -e "$st" ] || [ -n "$(find "$st" -mmin +2 2>/dev/null)" ]; then
            # WARM but old: serve it now, refresh behind it. The STAMP (not the cache file) is
            # touched first so a burst of TABs starts one refresh, and a failed refresh can
            # never leave an empty file looking fresh.
            mkdir -p "$cct_dir/cache" 2>/dev/null && touch "$st" 2>/dev/null
            ( command cct ls --names --remote > "$f.$$" 2>/dev/null \
                && mv -f "$f.$$" "$f" || rm -f "$f.$$" ) >/dev/null 2>&1 &
            disown 2>/dev/null
        fi
        [ -r "$f" ] && cat "$f"
    }

    _cct_names() {
        # live first (dedup), then dormant mappings, then other hosts' agents
        { tmux list-sessions -F '#S' 2>/dev/null
          command ls "$map_dir" 2>/dev/null | sed -n 's/\.json$//p'
          _cct_remote_names
        } | awk '!seen[$0]++'
    }

    # prefix match first; when NOTHING starts with the word, names with a dash-separated part that
    # starts with it (`cct net<TAB>` -> demo-net-dev, my-net-master; not "sonnet")
    _cct_match() {
        COMPREPLY=( $(compgen -W "$1" -- "$cur") )
        if [ ${#COMPREPLY[@]} -eq 0 ] && [ -n "$cur" ]; then
            local w lc="${cur,,}"
            for w in $1; do
                case "-${w,,}" in *"-$lc"*) COMPREPLY+=( "$w" ) ;; esac
            done
        fi
    }

    case "$prev" in
        engine-args|send|switch|peek|kill|rename|restart|tag|move|archive|unarchive|draft|paste|model|answer|set-fleet|role)
            _cct_match "$(_cct_names)"; return ;;
        --from)
            _cct_match "$(_cct_names)"; return ;;
        --engine)
            COMPREPLY=( $(compgen -W "claude codex opencode agy gemini pi qwen crush goose aider" -- "$cur") ); return ;;
        -a|--account)
            COMPREPLY=( $(compgen -W "a b" -- "$cur") ); return ;;
        yolo)
            COMPREPLY=( $(compgen -W "forever off status" -- "$cur") ); return ;;
    esac
    # engine-args <name> --set <flag> | --clear
    if [ "$COMP_CWORD" -ge 3 ] && [ "${COMP_WORDS[1]}" = "engine-args" ]; then
        COMPREPLY=( $(compgen -W "--set --clear" -- "$cur") ); return
    fi
    # switch <name> <account>
    if [ "$COMP_CWORD" -ge 3 ] && [ "${COMP_WORDS[1]}" = "switch" ]; then
        COMPREPLY=( $(compgen -W "a b" -- "$cur") ); return
    fi
    # peek <name> [lines] [--full|--code] [--json]
    if [ "$COMP_CWORD" -ge 3 ] && [ "${COMP_WORDS[1]}" = "peek" ]; then
        COMPREPLY=( $(compgen -W "--full --code --json" -- "$cur") ); return
    fi
    # first arg: subcommands + all session names (cct <name> spawns/attaches)
    if [ "$COMP_CWORD" -eq 1 ]; then
        _cct_match "$subcmds $(_cct_names)"; return
    fi
}
complete -F _cct cct
