# CMP-05: tmux naming facts

- One name everywhere: tmux session name = mapping file name = `tmux_name` in the mapping.
- Once the titler ran, the transcript's custom title is that name too.
- An outside reader scrapes `list-sessions -F` with four tab-separated fields:
  `#{session_name}`, `#{pane_pid}`, `#{pane_current_path}`, `#{session_created}`.
