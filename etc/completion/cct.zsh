# cct zsh completion: same behaviour as cct.bash (subcommands, session names: live tmux first,
# then mapped-but-dormant, then agents on OTHER hosts; engines; accounts). When NOTHING starts
# with the word, names with a dash-separated part that starts with it (`cct net<TAB>` ->
# demo-net-dev, my-net-master; not "sonnet").
#
# FAST AND LOCAL: tmux + mapping FILENAMES + one cache file, never ssh (see cct.bash).
# Install: `make install-completion` (copies this to ~/.cct-completion.zsh and, once, adds a
# marked block to ~/.zshrc that sources it), or source it from your .zshrc after compinit.

_cct_subcmds=(account adopt agent-status answer archive ask autorevive backup branch broadcast budget bus compact db digest
  doctor draft engine-args engines errors fleet-report grid handoff heartbeat hosts human-log idle inbox init journal kill log ls mcp
  migrate-cwds migrate-ids model monitor move org outbox paste peek plugin plugins pr project prompts
  push recover refresh-env register relocate rename rename-fleet repoint restart restore role roles rollback rollout run sandbox-model
  selfcheck send send-human set-fleet set-task settings sweep switch tag task teleport top transcripts unarchive uninstall up
  verify wait who widget worktree-clean yolo gate-route)

# _cct_pick WORD NAME...  ->  $reply: prefix matches, else dash-part matches (case-blind)
_cct_pick() {
  local cur=$1; shift
  reply=( ${(M)@:#${cur}*} )
  if (( ${#reply} == 0 )) && [[ -n $cur ]]; then
    local w lc=${(L)cur}
    for w in "$@"; do
      [[ -${(L)w} == *-${lc}* ]] && reply+=( $w )
    done
  fi
}

_cct_names() {
  local map_dir=${CCT_MAP_DIR:-} cct_dir=${CCT_DIR:-} f st
  if [[ -r $HOME/.cct/config ]]; then
    [[ -z $map_dir ]] && map_dir=$(sed -n 's/^CCT_MAP_DIR=//p' $HOME/.cct/config | tail -1 | tr -d '"')
    [[ -z $cct_dir ]] && cct_dir=$(sed -n 's/^CCT_DIR=//p' $HOME/.cct/config | tail -1 | tr -d '"')
  fi
  map_dir=${map_dir:-$HOME/.claude/tmux-sessions}
  cct_dir=${cct_dir:-$HOME/.cct}
  f=$cct_dir/cache/remote-names st=$cct_dir/cache/remote-names.stamp
  if [[ ! -s $f ]]; then
    mkdir -p $cct_dir/cache 2>/dev/null
    command cct ls --names --remote >$f.$$ 2>/dev/null && mv -f $f.$$ $f || rm -f $f.$$
    touch $st 2>/dev/null
  elif [[ ! -e $st || -n $(find $st -mmin +2 2>/dev/null) ]]; then
    mkdir -p $cct_dir/cache 2>/dev/null && touch $st 2>/dev/null
    ( command cct ls --names --remote >$f.$$ 2>/dev/null && mv -f $f.$$ $f || rm -f $f.$$ ) \
      >/dev/null 2>&1 &!
  fi
  {
    tmux list-sessions -F '#S' 2>/dev/null
    command ls $map_dir 2>/dev/null | sed -n 's/\.json$//p'
    [[ -r $f ]] && cat $f
  } | awk '!seen[$0]++'
}

_cct() {
  local cur=$words[CURRENT] prev=$words[CURRENT-1]
  local -a reply names
  case $prev in
    engine-args|send|switch|peek|kill|rename|restart|tag|move|archive|unarchive|draft|paste|model|answer|set-fleet|role|--from)
      names=( ${(f)"$(_cct_names)"} ); _cct_pick $cur $names ;;
    --engine) _cct_pick $cur claude codex opencode agy gemini pi qwen crush goose aider ;;
    -a|--account) _cct_pick $cur a b ;;
    yolo) _cct_pick $cur forever off status ;;
    *)
      if (( CURRENT >= 4 )) && [[ $words[2] == engine-args ]]; then
        _cct_pick $cur --set --clear
      elif (( CURRENT >= 4 )) && [[ $words[2] == switch ]]; then
        _cct_pick $cur a b
      elif (( CURRENT >= 4 )) && [[ $words[2] == peek ]]; then
        _cct_pick $cur --full --code --json
      elif (( CURRENT == 2 )); then
        names=( ${(f)"$(_cct_names)"} ); _cct_pick $cur $_cct_subcmds $names
      fi ;;
  esac
  (( ${#reply} )) && compadd -U -- $reply
}

# compdef exists only after compinit; the installer's block runs this after it.
(( $+functions[compdef] )) && compdef _cct cct
