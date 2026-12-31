# Answering stuck agent prompts (`cct prompts`, `cct answer`)

An agent that asks a question (a tool permission, a trust dialog, an AskUserQuestion, a shell
`[y/n]`) sits still until a human answers. `cct prompts` finds those panes; `cct answer` presses
the keys. Slice 1 is the core; the dash card is slice 2.

## `cct prompts [--json] [--local]`

Fleet-wide: this host plus every host in `~/.cct/hosts`, one guarded ssh hop each (a peer without
the `answer-prompts` feature is reported on stderr, never run). One row per waiting agent:
`name host engine kind since age_s tail options multi free_text secret screen_hash`.
Computed on demand from the pane and `/proc`; the shadow state graph does not have to be on.

A host whose ssh link fails (timeout, no route, rc 255) is remembered in `<cct_dir>/prompts-down.json`
and skipped for 300 s (`CCT_PROMPTS_DOWN_S`): stderr says `host X: unreachable (skipped, retry in Ns)`,
the stdout JSON stays the same list. After the window it is tried once; a host that answers, even
with a refusal, is never skipped.

Two layers (cct/prompts.py):

* **Catalog** (`CATALOG`): engine + kind + the phrases that identify a dialog. claude: permission,
  question (AskUserQuestion, single / multi / free text), plan-approval, trust, resume-picker,
  model-picker, update, login, login-code, usage-limit, mcp-approval, bypass-warning. codex:
  exec-approval, patch-approval, trust, hooks, update, login, rate-limit. Any engine: `choice`
  (any `❯ 1.` list nobody catalogued), `yes-no`, `continue`, `secret`.
  claude's newer permission variant (a dangerous removal: the auto-block countdown "will
  automatically block this request in 1:41", the scrolled "↑ N more lines", the "tab to amend"
  footer, options 1. Yes / 2. No) is the same `permission` kind: the countdown row is chrome
  (never part of `question`, never an option) and the hash ignores its ticking digits, so a
  screen read seconds earlier still answers. claude draws its newer dialogs in a box
  ("│ ... │"): rows carrying the bar at BOTH edges are chrome and are stripped before any row
  is read; transcript rows claude boxquotes (bar on the left only) are content and keep it.
  The dash never shows a claude permission without answer buttons: when the option rows cannot
  be read at all, the chat banner falls back to Yes / No / Esc buttons that press Enter,
  Down+Enter and Esc (claude highlights its first option, Yes).
  opencode: the `△ Permission required` modal (`permission`): `question` is the tool title and its
  path/command with the TUI chrome (`┃`, `ctrl+f fullscreen`, `⇆ select`) stripped, and the choices
  row (`Allow once  Allow always  Reject`) is options 1..N. An unknown opencode modal shape still
  gets the clean summary and no options (answer it in the terminal; never raw TUI text).
  opencode's second permission stages are their own forms and ARE answered (human origin only,
  screen-hash guarded): `permission-always` (the `△ Always allow` stage: the pattern list, Confirm /
  Cancel, highlight read off the colour capture; `--pick 1` confirms, `--pick 2` cancels) and
  `permission-reject` (the subagent Reject textarea: `--text <reason>` types it then Enter; an empty
  reject is `--keys Enter`, `--keys Esc` goes back). "Allow always" is a TWO-click flow: `--pick 2`
  on the permission form only reaches the confirm stage, which shows the patterns as a new form
  with a new hash; nothing confirms it automatically.
  opencode also HOLDS (detected, shown, never answered by `cct answer`; picks and text are refused):
  `opencode-form` (the net: an assistant `▣` row on screen and no
  input box, because opencode hides the box while anything waits). Agent sends are held while
  any is open (`engines.form_open`), so a digit or Enter can never answer the human's form.
  `opencode-question` (the `question` tool: single, multi-select, tabs; options carry their digit
  as `key`) is held for agents but a human CAN answer it with `cct answer` (same screen-hash guard):
  `--pick N` presses the row's digit (a single question or a tab saves at once; a multi-select
  toggles each differing box, then Right and Enter), `--text T` presses the custom row's digit,
  types T, Enter (multi: then Right, Enter), `--pick 1` on the Review tab is Enter, and `--keys Esc`
  dismisses. Rows past 9, a tab whose highlight cannot be read, and a question without a custom
  row (for `--text`) are refused with nothing sent.
  `opencode-modal` is a modal overlay (model/agent/variant picker, sessions, command palette,
  help, update, Connect a provider...): a title row with `esc` at its right end, while the input
  box stays drawn behind it, so it is held for sends and `classify` reads `blocked`, never `idle`.
  Hold only: the summary is `opencode: <title> dialog open, answer in the terminal`; `cct answer
  --keys Escape` closes the non-destructive pickers (model, agent, variant, theme, help, alert),
  every other key and every pick/text is refused; Connect a provider is `secret`.
  The bottom-most dialog wins; a dialog above a later prompt row is dismissed history.
* **Generic**: kind `unknown` = no net, no work (two `/proc` reads 0.25 s apart), pane unchanged
  for 20 s (5 s for a secret or yes/no prompt on the last row), and the tail is not the engine's
  ready prompt. A probe that cannot answer never reports. Every `unknown` and `choice` tail is copied to `<cct_dir>/corpus/<engine>/` so it can be
  catalogued (evidence, then code).
* **Private fleets** (`cct org set-private`): the row carries name, host, engine, kind and age only.
  The tail is the privacy stub, there are no options and no hash (so no `cct answer`: attach with
  `cct <name>`), and nothing goes to the corpus.

Kinds `secret` (password, passphrase, sudo, OTP) and `login-code` are SECRET: shown, never typed.

## `cct answer <name|host:name> --hash H (--pick N... | --text T | --keys K,...)`

* `--hash` is the `screen_hash` the human read. If the pane differs now: rc 3, nothing pressed.
  It is checked again immediately before the first key. A permission countdown ticking down
  (claude's auto-block) is not "the pane differs": the hash reads the same the whole time.
* `--pick N`: navigates from the row shown selected (Up/Down), then Enter. Multi-select: the
  `--pick` set is the DESIRED checked set; Space toggles the differences, then Submit/Enter.
* opencode's choices sit in ONE row and Left/Right WRAP round it (measured on 1.19.6): `--pick N`
  reads the highlighted choice off the colour capture (the one on its own SGR background), presses
  Right/Left the short way, then Enter; if the highlight cannot be read nothing is sent (rc 1).
* `--text T`: typed literally (never as keys) on the free-text row ("Type something", "No, and
  tell ...") or at the prompt, then Enter. `secret` prompts: `--text`, `--pick` and any key but
  Enter/Esc are rc 4, "type it in the terminal" (a digit or y/n could type a PIN).
* `--keys`: Enter Esc Up Down Left Right Tab Space y n 1-9 BSpace, at most 20. Nothing else.
* Human only, by the same measured bareness test as `cct model` (rc 2 for an agent; `--from` and
  the environment are labels). A relayed hop must have an sshd ancestor. Two exceptions: the
  dashboard's proof token, and any local agent may answer a throwaway agent of the org
  `cct-bench` (a `bench` sub-fleet with a live TTL record).
* One 0600 audit row per answer in `<cct_dir>/answers.jsonl`: who, device, host, name, kind,
  what was pressed, hash.
