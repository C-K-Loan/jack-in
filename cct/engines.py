"""Engine drivers — the ONE marker/classifier table.

REVIEW item 4: the three monolith copies merged here; everything classifies
through this module.

Engine command override (CFG-07): CCT_ENGINE_CMD_<NAME> replaces the launch
binary for that engine. The value is shlex-split and exec'd WITHOUT a shell
(arbitrary argv, never a shell string). It is living config — re-read on every
launch (incl. resume), never recorded in the mapping — and a loud notice fires
on each launch. Unset = byte-identical builtin launch.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import codexstart
from .errors import usage
from .version import code_root, entry_argv, is_zipapp

if TYPE_CHECKING:
    from collections.abc import Iterable

    from .config import Config

__all__ = [
    "ENGINES",
    "QUEUE_PLACEHOLDER",
    "VIBE_CHIP_RE",
    "Engine",
    "classify",
    "codex_holds",
    "codex_queued_rows",
    "form_open",
    "get",
    "input_is_empty",
    "input_line_text",
    "input_start_col",
    "nondim_after_prefix",
    "open_modal",
    "paste_marker",
    "tail_kind",
    "vibe_chip_count",
    "vibe_chip_visible",
]


@dataclass(frozen=True)
class Engine:
    """One engine's launch binary, capability flags, and pane markers."""

    name: str
    binary_default: str
    supports_session_id: bool  # F1 uuid-at-spawn possible
    supports_account: bool  # subscription-account switching (config-home based)
    reapable: bool  # idle reaper may kill (lossless resume proven)
    ready_marker: str  # substring: TUI is up, safe to send keys
    busy_marker: str  # substring: currently cooking
    yolo_flags: tuple[str, ...]  # per-spawn skip-permissions flags (SPN-13)
    set_title_line: str  # in-TUI rename template ('' = tmux name is the handle)
    # first-run 'trust this project?' modal (agy): a substring of the dialog. The
    # spawn ready-poll auto-accepts the default button before classifying ready.
    # "" = engine has no trust gate.
    trust_prompt: str = ""
    # SPAWN-TRUST: basename of the config file carrying this engine's per-project trust map,
    # relative to the engine's CONFIG HOME ("" = no pre-trust surface, so cct never writes it and
    # the dialog, if any, is left alone). Declared as a capability rather than keyed on the engine
    # name for the same reason `supports_effort` is: a future engine that grows a trust store is
    # then one line, not a condition somebody forgets to update.
    trust_file: str = ""
    # SPAWN-TRUST (list flavour): basename of a TOML file of two string lists (`trusted`,
    # `untrusted`) that the engine keeps in its own home dir (vibe: `$VIBE_HOME` else `~/.vibe`).
    # Same capability idea as `trust_file`, a different store: see trust.pretrust_list.
    trust_list_file: str = ""
    # #81: the engine shows startup notice/announcement screens in a FRESH config home (the
    # `trust_file` carries their "seen" flags) that park a spawn before the prompt. True = cct
    # pre-seeds those flags (only when absent) when it pre-trusts a cwd. See trust.seed_notices.
    notice_seed: bool = False
    # Reasoning effort is a CAPABILITY, not an engine-name check: --effort REFUSES on an engine
    # with no such concept rather than being silently dropped, and gating on a flag makes a
    # future engine that gains one a one-line change instead of a condition nobody updates.
    supports_effort: bool = False
    # #101 Unit B: the engine takes `--mcp-config <file>` on launch AND resume, so cct can hand a
    # session its own MCP server without writing the engine's config. claude only in this train;
    # codex reads ~/.codex/config.toml, which cct never writes (the snippet is `cct mcp install`).
    supports_mcp_config: bool = False
    # S7: codex takes the server as `--no-daemon -c mcp_servers.cct.*` (mcp.codex_argv).
    supports_mcp_overrides: bool = False
    # ── account driver (ACC generalization, v1.1) ──────────────────────────
    # Engine-generic multi-account. A subscription engine declares its config-home env var, the
    # base dir CFG attr, which subpaths hold resumable session state (symlink-SHARED across
    # accounts), the creds file, and whether the config home must be pre-created (codex: yes).
    config_home_env: str = ""  # "" = key-based (no accounts)
    account_base_attr: str = ""  # cfg attribute for the default home
    shared_subpaths: tuple[str, ...] = ()  # symlink-shared for resume continuity
    creds_file: str = ""  # creds-present detection
    account_mkdir: bool = False  # config home must pre-exist (codex)
    # The engine deletes idle transcripts by itself unless `<config home>/settings.json` says
    # otherwise (claude's `cleanupPeriodDays`, 30 days when unset): cct sets it, see historykeep.
    expires_history: bool = False
    # DLG (dialog-guard): the ready marker IS the input-prompt glyph, so text
    # after it on the same row is USER INPUT (queued/half-typed) — typing there
    # would destroy it. False = the marker is a status/footer hint (codex Tip:,
    # opencode/agy footers) where trailing text means nothing.
    prompt_is_input: bool = False
    # DLG (dialog-guard), the second half of `prompt_is_input`: the MARKS of the status rows the
    # engine paints BELOW its prompt row (codex: `← for agents · ? for shortcuts`). Two readers
    # need them, and both are why this is a frame and not a flag:
    #   * those rows are never in-box continuation content — handed to the continuation reader
    #     they veto EMPTY on every idle pane, which is why an idle codex pane read `input_busy`
    #     and held every send (test/fixtures/codex-busy-misread.txt, IDLE section);
    #   * they tell a COMPOSER from a MENU (`composer_below`): a dialog REPLACES the composer, so
    #     no status row is painted under its options, while a human's numbered draft sits right
    #     above them. Counting numbered rows cannot decide that (a 2-line list looked like a menu).
    prompt_footer_below: tuple[str, ...] = ()
    # How many rows that status block occupies (codex: 2 — the model/effort/cwd row, which carries
    # no fixed wording, and the `← for agents · ? for shortcuts` row). The block CLOSES the
    # composer's read region: whatever sits above it is composer content (a wrapped or numbered
    # draft), and on an idle pane there is nothing above it. 0 = the marks alone bound the region.
    prompt_footer_rows: int = 0
    # The engine's own PLACEHOLDER on an empty input row, as a REGEX the read must match IN FULL:
    # codex paints `Ask Codex to do anything` dim (test/fixtures/codex-hint.ansi), opencode's
    # new-session box paints `Ask anything… "<a rotating sample prompt>"` (so its sample tail is a
    # wildcard while the words are not). Matching in FULL matters: a human who TYPES something
    # starting with the placeholder ("Ask Codex to do anything else please") is composing, and a
    # prefix rule read that line as EMPTY and cleared it.
    input_hint: str = ""
    # PICKER (DLG, S4-r1): the engine's menus are a numbered OPTION LIST whose selected row carries
    # the same glyph as its composer (`1. Review hooks` selected, `2. Trust all and continue` under
    # it, codex-hooks-dialog.txt; trust and update have the same shape). A human's draft is a LONE
    # row even when it starts with a number (`1. fix the flaky test`), so the numbering can never
    # decide it — reading the number as "an option row" made that draft EMPTY and a send cleared
    # it. The consecutive LIST decides; see `_picker`.
    picker_list: bool = False
    # COMPOSER (opencode 1.19.x, captures opencode-idle/busy/cell-idle): the input is a BORDERED
    # multi-row BOX under the chat, not one prompt line. `input_box_border` is the mark that
    # closes it from below (`╹▀▀▀`); `input_box_pad` is how many columns after the left bar a
    # row's content may start and still be DRAFT text. Everything else in the box is engine
    # furniture: the LAST in-box row is the mode/model status line (`┃  Build · <model>`) and a
    # right-aligned badge (`┃        /path/to/project`) may sit above it. Reading those as a
    # draft made every idle cell look like a human was typing in it.
    input_box_border: str = ""
    input_box_pad: int = 0
    # IPC: the engine binds a per-session Unix socket (`<sock dir>/<pid>.sock`) that accepts a
    # stream-json user line, so a send can bypass the pane entirely (cct/ipc.py). A capability
    # flag like the others: `auto` transport only tries the socket on an engine that says so.
    ipc_socket: bool = False
    # CODEX-BUSY: look ABOVE the prompt row for a running-turn row before calling a pane idle.
    # claude does not need it (its status footer carries the busy marker, and the spinner window
    # already resolves the one ambiguous case), but codex paints its turn row ABOVE the prompt and
    # a '└ Tip: ...' row BETWEEN them, so bottom-row precedence alone reaches neither.
    turn_above_prompt: bool = False
    # #40 token auth: the child-env var this engine accepts a long-lived OAuth
    # token in ("" = engine has no token auth; file/keychain creds only).
    token_env: str = ""
    # ── harness adapters (gemini, and the engines that follow it) ─────────────────────────────
    # PIN-ID: the engine takes `--session-id <uuid>` on a FRESH launch, so cct mints and records
    # the conversation id at t0. Deliberately NOT `supports_session_id`: that flag also promises
    # a claude-shaped store (resolve looks the uuid up under the claude projects root, branch
    # forks it with --fork-session), and an engine with its own store would read as #44 rot.
    pin_session_id: bool = False
    # Resume BY ID is `<binary> <resume_flag> <id>`; "" = the engine has its own branch (or no
    # reliable resume) in `resume_argv`. With no id there is nothing precise to resume: None.
    resume_flag: str = ""
    # ARGV TEMPLATES for an engine not named by `--session-id <uuid>` / `<flag> <id>`
    # (goose: a subcommand and `--name`; aider: a history FILE cct names). `{id}` is the id cct
    # minted, `{home}` the engine's $HOME. `pin_args` goes on a fresh launch (needs
    # `pin_session_id`), `resume_args` replaces `resume_flag <id>` on a resume. Both go after
    # `launch_flags` and before the model and yolo flags.
    pin_args: tuple[str, ...] = ()
    resume_args: tuple[str, ...] = ()
    # The model flag, for an engine that spells it differently from the `-m` default.
    model_flag: str = "-m"  # "" = the engine has no model flag: --model is refused
    # RESUME-MODEL: False = the engine REFUSES `--model` on a resumed session, so a resume must
    # replay no model (the recorded one stays recorded; the session's own model wins). vibe
    # 3.2.3 (MEASURED 2026-12-21, host-A incident): `vibe --resume <id> --model <alias>`
    # exits 1 with "Error: --model only applies to a new session" — its --help says the same
    # ("new sessions only") — so every engine=vibe revive died at launch while cct reported it
    # revived. A capability flag, not a name check, so a future engine that grows the same
    # refusal is one line.
    model_on_resume: bool = True
    # Flags EVERY cct launch and resume of this engine gets (gemini: `--skip-trust`, so the
    # per-folder trust modal cannot park a detached spawn; scoped to the process by the engine).
    launch_flags: tuple[str, ...] = ()
    # `NAME=value` env entries every launch gets, as an `env` prefix on the builtin command (an
    # override is the operator's own argv and is left alone). goose: GOOSE_TELEMETRY_OFF=1, or its
    # first-run "share usage data?" chooser parks a detached spawn. `{home}` and `{root}` (the
    # directory cct runs from) are filled in. gemini: GEMINI_CLI_SYSTEM_SETTINGS_PATH points at
    # etc/engines/gemini-settings.json, which turns its self-update off (below).
    launch_env: tuple[str, ...] = ()
    # Where the engine keeps one session's transcript, as a glob relative to $HOME with `{id}`
    # (the full session id) and `{id8}` (its first 8 chars). "" = no store cct can address.
    # The resume PREFLIGHT reads it: an id with no file is not resumable (gemini deletes a
    # session that never got a message, and `--resume <id>` on it exits instead of starting).
    session_glob: str = ""
    # A store that is ONE sqlite file (goose): (glob of the db relative to $HOME, a query with one
    # `?` for the id that returns a row when the session exists). Read-only; replaces the glob.
    session_db: tuple[str, ...] = ()
    # The turn row is ONE OF THE ROWS NEAREST ABOVE the prompt row, at any indent. codex's rule
    # (`turn_above_prompt`) skips indented rows as subordinate, which would skip gemini's turn
    # row (' ⠋ ... (esc to cancel, 7s)', indented, three rows above the composer: measured on
    # 0.70.0). With this set, a busy marker on any row of the spinner window means cooking.
    turn_near_prompt: bool = False
    # SILENT STREAM: while the reply streams the engine paints plain text, with no spinner, no busy
    # marker and no composer row (goose, aider: measured). The pane then reads `blocked` or
    # `input_busy` for the whole stream. True = a pane in one of those states whose output moved
    # in the last STREAM_WINDOW_S seconds is `cooking` (see cct/streaming.py).
    silent_stream: bool = False
    # TOOL-PERMISSION DIALOGS that the generic ladder cannot see (it knows '1. Yes' and 'Enter to
    # confirm'). Lower-case substrings, matched on a row with its whitespace collapsed, so a box
    # border or a padded button row still matches.
    #   dialog_marks   a row ANYWHERE in the classified tail shows a live dialog. It outranks a busy
    #                  footer (crush and opencode keep their busy footer, or an idle-looking
    #                  composer, while the modal is open: measured). Use only text that the
    #                  engine removes once the question is answered.
    #   dialog_bottom  the BOTTOM row is the question (aider's line REPL leaves the answered
    #                  question in the scrollback, `... [Yes]: n`, so only the last row counts).
    dialog_marks: tuple[str, ...] = ()
    #   retry_row      regex for the row the engine paints while it RETRIES a model call
    #                  (reconnect, dropped stream). Names the `retry` tail kind only: it never
    #                  changes `classify`, so it can never block a send.
    retry_row: str = ""
    dialog_bottom: tuple[str, ...] = ()
    #   dialog_footer  the question's key-hint footer, which ENDS in the busy marker. A narrow pane
    #                  wraps it, so the last rows are read as one line; it must end the screen,
    #                  so a transcript quoting it above a composer is prose.
    dialog_footer: tuple[str, ...] = ()
    # The ready marker is the EMPTY-COMPOSER PLACEHOLDER, so a live pane without it is not
    # ready: the first-run sign-in chooser, a tool-approval dialog that replaced the composer
    # (qwen 0.28.4, captured), or a human's half-typed draft. classify's last resort for "no
    # prompt row" is `idle`, which is right for claude (the glyph scrolled off a tall dialog-free
    # tail) and wrong here, where the composer is always in the tail when it exists. With this
    # set the verdict is `blocked`: nothing is typed and nothing is cleared.
    ready_is_placeholder: bool = False
    # A regex a prompt row must MATCH AT COLUMN 0 (case-insensitive), for an engine whose ready
    # marker is a bare glyph that ordinary output also contains ("->" in code, "a > b" in prose):
    # the substring rule read a streaming reply as an idle prompt. "" = the plain `ready_marker`
    # substring rule (every other engine).
    prompt_row: str = ""

    def account_base(self, cfg: Config) -> str:
        """The default account's config home (from the driver's CFG attr), or '' if key-based."""
        return getattr(cfg, self.account_base_attr) if self.account_base_attr else ""

    def account_dir(self, cfg: Config, x: str) -> str:
        """The config home for a non-default account `x`: <base>-<x>."""
        return self.account_base(cfg) + "-" + x

    def override(self, cfg: Config) -> str | None:
        """The CFG-07 override string for this engine, or None (living config)."""
        ov = cfg.env.get("CCT_ENGINE_CMD_" + self.name.upper()) or None
        if ov is None and self.name == "dummy":
            return _shipped_dummy(cfg.cct_dir)
        return ov

    def built_in_fake(self, cfg: Config) -> bool:
        """True for the single file's own fake engine, which must not write outside cct's state."""
        return self.name == "dummy" and not cfg.env.get("CCT_ENGINE_CMD_DUMMY") and is_zipapp()

    def command(self, cfg: Config) -> list[str]:
        """Launch command argv: the shlex-split CFG-07 override (no shell) or the builtin."""
        ov = self.override(cfg)
        if ov:
            return shlex.split(ov)
        if not self.launch_env:
            return [self.binary_default]
        env = [e.format(home=cfg.home, root=code_root()) for e in self.launch_env]
        return ["env", *env, self.binary_default]

    def binary(self, cfg: Config) -> str:
        """The launch binary (first argv token) for this engine."""
        ov = self.override(cfg)
        return shlex.split(ov)[0] if ov else self.binary_default

    def launch_argv(
        self,
        cfg: Config,
        model: str = "",
        session_id: str = "",
        yolo: bool = False,
        effort: str = "",
        mcp_config: str = "",
    ) -> list[str]:
        """Full fresh-launch argv for this engine and spawn options."""
        argv = [*self.command(cfg), *self._flags(cfg)]
        self._require_effort_support(effort)
        self._require_mcp_support(mcp_config)
        self._require_model_support(model)
        argv += self._pin_argv(cfg, session_id)
        if model:
            if self.name == "agy":
                argv += ["--model", model]  # agy takes --model (like claude)
            else:
                argv += [self.model_flag, model] if self.name != "claude" else ["--model", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        if yolo:
            argv += list(self.yolo_flags)
        argv += self._mcp_argv(cfg, mcp_config)
        return argv

    def _mcp_argv(self, cfg: Config, mcp_config: str) -> list[str]:
        """The args that give a launch or resume cct's tools; none without `mcp_config`."""
        if not mcp_config:
            return []
        if self.supports_mcp_overrides:
            from . import mcp as mcp_mod  # lazy: mcp imports lifecycle, which imports this

            return mcp_mod.codex_argv(cfg)
        return ["--mcp-config", mcp_config]

    def _flags(self, cfg: Config) -> list[str]:
        """`launch_flags`, with `{root}` (the directory cct runs from) filled in."""
        flags = list(self.launch_flags)
        if is_zipapp() and any("{root}" in f for f in flags):
            from . import roles  # lazy: only the single file asks

            here = roles.shipped_dir(cfg)  # the role docs, written out of the archive
            flags = [f.replace("{root}/etc/roles", here) for f in flags]
            if any("{root}" in f for f in flags):
                return []  # the other files under `etc/` are not in the single-file build
        return [f.replace("{root}", code_root()) for f in flags]

    def _pin_argv(self, cfg: Config, session_id: str) -> list[str]:
        """The args that name the session on a fresh launch: its template, else `--session-id`."""
        if not session_id:
            return []
        if self.pin_args:
            return self._fill(self.pin_args, cfg, session_id)
        return (
            ["--session-id", session_id] if self.supports_session_id or self.pin_session_id else []
        )

    @staticmethod
    def _fill(template: tuple[str, ...], cfg: Config, session_id: str) -> list[str]:
        """An argv template with `{id}` and `{home}` filled in."""
        return [a.format(id=session_id, home=cfg.home) for a in template]

    def _require_model_support(self, model: str) -> None:
        """REFUSE --model on an engine with no model flag (crush picks it in its own config)."""
        if model and not self.model_flag:
            raise usage(
                f"cct: --model is not supported by the {self.name} engine (it has no model flag; "
                f"set the model in its own config)"
            )

    def _require_mcp_support(self, mcp_config: str) -> None:
        """REFUSE --mcp on an engine that has no `--mcp-config`, never drop it (SND-24 rule)."""
        if mcp_config and not (self.supports_mcp_config or self.supports_mcp_overrides):
            raise usage(
                f"cct: --mcp is for the claude and codex engines only ({self.name} takes no "
                f"such flag) — register the server by hand: `cct mcp install`"
            )

    def _require_effort_support(self, effort: str) -> None:
        """REFUSE an --effort this engine cannot honour, rather than dropping it silently.

        A flag accepted for a verb must reach its body or be refused -- the SND-24 rule -- and a
        reasoning-effort request that vanishes is worse than most silent drops, because the
        operator believes they changed how the model thinks and nothing says otherwise.
        """
        if effort and not self.supports_effort:
            raise usage(
                f"cct: --effort is not supported by the {self.name} engine (no reasoning-effort "
                f"concept); drop the flag, or spawn with --engine codex"
            )

    def resume_argv(
        self,
        cfg: Config,
        model: str = "",
        session_id: str = "",
        yolo: bool = False,
        effort: str = "",
        mcp_config: str = "",
    ) -> list[str] | None:
        """Resume argv, or None when no reliable resume exists.

        By id for an engine that declares a `resume_flag`, else its own branch in
        `_resume_builtin`.
        """
        if self.resume_flag or self.resume_args:
            self._require_effort_support(effort)
            self._require_mcp_support(mcp_config)
            return self._resume_by_id(cfg, model, session_id, yolo)
        return self._resume_builtin(cfg, model, session_id, yolo, effort, mcp_config)

    def _resume_builtin(
        self,
        cfg: Config,
        model: str = "",
        session_id: str = "",
        yolo: bool = False,
        effort: str = "",
        mcp_config: str = "",
    ) -> list[str] | None:
        """Resume argv as a list, or None when no reliable resume exists.

        None => caller falls back to fresh same-cwd (resume_status=fresh-fallback, RSM-15).
        """
        # CHECKED ABOVE EVERY BRANCH, not inside the codex one: put it in the branch that USES
        # effort and the engines that cannot honour it never reach the refusal, which is the
        # silent drop this unit exists to prevent. The test caught exactly that -- claude's
        # resume returned normally with an effort it cannot apply.
        self._require_effort_support(effort)
        self._require_mcp_support(mcp_config)
        if self.name in ("claude", "dummy"):
            if not session_id:
                return None
            argv = [*self.command(cfg), "--resume", session_id]
            if model:
                argv += ["--model", model]
            if yolo:
                argv += list(self.yolo_flags)
            if mcp_config:
                argv += ["--mcp-config", mcp_config]
            return argv
        if self.name == "codex":
            # MODEL AND EFFORT ARE REPLAYED HERE, and before the subcommand on purpose: this
            # path previously dropped `model` outright, so a resumed codex session silently
            # reverted to the configured default. codex-cli 0.163.0 takes both as GLOBALS, and a
            # global before the subcommand is semantically applied (measured via `doctor`), so
            # they go between the binary and `resume` rather than after it.
            argv = list(self.command(cfg))
            if model:
                argv += ["-m", model]
            if effort:
                argv += ["-c", f"model_reasoning_effort={effort}"]
            argv += list(self.yolo_flags if yolo else ())
            argv += self._mcp_argv(cfg, mcp_config)
            # a resume whose recorded cwd differs from the launch cwd (every moved agent) stops
            # at "1 continue / use session directory / always use ...": nobody answers in a
            # detached pane. cct launches in the cwd it MEANS: "current" (tui.resume_cwd).
            argv += ["-c", "tui.resume_cwd=current"] * bool(session_id)
            # --last = globally-newest codex session (no per-session id): two LIVE
            # codex sessions can cross on resume. agy --continue shares this (below).
            return argv + (["resume", session_id] if session_id else ["resume", "--last"])
        if self.name == "agy":
            # v1 resume: --continue = most-recent conversation (codex `resume
            # --last` parity). supports_session_id=False so no id is captured, and
            # --continue is GLOBALLY newest -> two LIVE agy sessions can cross on
            # resume (documented v1 limitation, same as codex --last). HARDEN-LATER
            # (B): bare-idle + lazy cwd-matched UUID capture (newest
            # ~/.gemini/antigravity-cli/conversations/<UUID>.db by mtime where
            # workspace_uris==cwd) -> `agy --conversation UUID` for precise resume.
            argv = list(self.command(cfg))
            if model:
                argv += ["--model", model]
            if yolo:
                argv += list(self.yolo_flags)
            return [*argv, "--continue"]
        return self._opencode_resume(cfg, model, session_id) if self.name == "opencode" else None

    def _opencode_resume(self, cfg: Config, model: str, session_id: str) -> list[str] | None:
        """`opencode --session <ses_id> [-m model]`, None without a usable id (a fresh start).

        BY ID, never `--continue` (the newest session of the store: two agents in one cell would
        cross). cct reads the `ses_...` id from opencode's own store (opencodeid) and records it in
        the mapping; an id it could not read is RSM-15's fresh fallback.
        """
        from . import opencodeid

        if not opencodeid.valid(session_id):
            return None
        return [
            *self.command(cfg),
            "--session",
            session_id,
            *([self.model_flag, model] * bool(model)),
        ]

    def _resume_by_id(
        self, cfg: Config, model: str, session_id: str, yolo: bool
    ) -> list[str] | None:
        """`<binary> <resume_flag> <id>` for an engine that declares one, None when it cannot.

        Resume BY ID or not at all: these engines' "latest" is the newest session of the
        project, which two agents in one cwd would cross on (the codex --last class). And only
        when the engine's own store still holds the session: see `session_glob`.
        """
        if not session_id or not self.session_file(cfg, session_id):
            return None
        ids = (
            self._fill(self.resume_args, cfg, session_id)
            if self.resume_args
            else [self.resume_flag, session_id]
        )
        argv = [*self.command(cfg), *self._flags(cfg), *ids]
        if model and self.model_on_resume:  # RESUME-MODEL: a refusal (--model) is worse than a drop
            argv += [self.model_flag, model]
        return argv + list(self.yolo_flags if yolo else ())

    def session_file(self, cfg: Config, session_id: str) -> str:
        """The transcript file of `session_id` in this engine's own store, '' when there is none.

        The newest match wins: an id is unique, but `{id8}` is a prefix and two sessions can
        share it, so a prefix glob is confirmed by the id on the file's first row.
        """
        if self.session_db:
            return self._db_session(cfg, session_id)
        if not self.session_glob or not session_id:
            return ""
        import glob

        pat = os.path.join(
            cfg.home, self.session_glob.format(id=glob.escape(session_id), id8=session_id[:8])
        )
        hits = sorted(glob.glob(pat), key=_mtime, reverse=True)
        if "{id}" in self.session_glob:
            return hits[0] if hits else ""
        return next((path for path in hits if session_id in _first_row(path)), "")

    def _db_session(self, cfg: Config, session_id: str) -> str:
        """The sqlite file of this engine's store when it holds `session_id`, else ''."""
        import glob

        pattern, query = self.session_db[0], self.session_db[1]
        if not session_id:
            return ""
        return next(
            (
                path
                for path in sorted(glob.glob(os.path.join(cfg.home, pattern)))
                if _db_has(path, query, session_id)
            ),
            "",
        )

    # REVIVE-WAIT: further substrings that also mean BUSY. Checked per ROW, exactly like
    # busy_marker, so prose ABOUT the state cannot trip them from elsewhere in the pane.
    busy_extra: tuple[str, ...] = ()


def _mtime(path: str) -> float:
    """File mtime; 0 when it vanished between glob and stat (gemini deletes empty sessions)."""
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _db_has(path: str, query: str, session_id: str) -> bool:
    """True when `query` (one `?` for the id) returns a row; False when the file is unreadable."""
    import sqlite3

    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            return db.execute(query, (session_id,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _first_row(path: str) -> str:
    """The first row of a session file, '' when it cannot be read (a match that is not a file)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.readline()
    except OSError:
        return ""


def _opencode_default() -> str:
    oc = os.path.expanduser("~/.opencode/bin/opencode")
    return oc if os.path.exists(oc) else "opencode"


ENGINES = {
    "claude": Engine(
        name="claude",
        binary_default="claude",
        supports_session_id=True,
        supports_account=True,
        supports_mcp_config=True,
        reapable=True,
        ready_marker="❯",  # noqa: RUF001 load-bearing: claude's actual prompt glyph
        busy_marker="esc to interrupt",
        # REVIVE-WAIT: an auto-compaction is a BUSY state that does not always paint the
        # interrupt hint, and measured on 2.1.258 a pane reading "Compacting conversation"
        # with a prompt row below it classified IDLE. Since titler-guard, classify()=="idle"
        # is the SINGLE gate on every injection this fleet makes, so a compacting pane that
        # reads idle pierces the allowlist: keystrokes go in and the engine swallows them.
        busy_extra=("compacting conversation",),
        yolo_flags=("--dangerously-skip-permissions",),
        set_title_line="/rename {name}",
        config_home_env="CLAUDE_CONFIG_DIR",
        account_base_attr="claude_dir",
        # SPAWN-TRUST: `<config home>/.claude.json`, where config home is CLAUDE_CONFIG_DIR when
        # an account sets it and $HOME otherwise. NOT `claude_dir`: measured 2026-10-24, the live
        # default-account file is $HOME/.claude.json (226 KB, rewritten while sessions run) while
        # <claude_dir>/.claude.json was FOUR DAYS stale -- a decoy that would have been written
        # happily while the dialog went on parking spawns.
        trust_file=".claude.json",
        notice_seed=True,
        shared_subpaths=("projects",),
        creds_file=".credentials.json",
        account_mkdir=False,  # claude tolerates a missing config dir
        expires_history=True,
        prompt_is_input=True,  # DLG: the prompt glyph heads the real input row
        token_env="CLAUDE_CODE_OAUTH_TOKEN",  # noqa: S106 env-var NAME, not a secret
        ipc_socket=True,  # cross-session socket, claude >= 2.1.224 (measured live on 2.1.317)
    ),
    "opencode": Engine(
        name="opencode",
        binary_default=_opencode_default(),
        supports_session_id=False,
        supports_account=False,
        reapable=False,
        # CELL-SEND (2026-12-16, P1): the old busy marker "• OpenCode" is the VERSION BADGE the
        # session footer always paints ("/srv/.../project  29.3K  ctrl+p commands  • OpenCode
        # 1.19.6", measured on a sandbox cell), so every idle session pane read `cooking` and
        # `cct send` waited out its 120 s settle window ("target stalled ... NOT delivered", twice).
        # The turn signal is the `⬝⬝■■ esc interrupt` row, on or just above the prompt row. The
        # ready marker is the half of the footer a SINGLE-agent cell keeps: "tab agents" is only
        # painted when there is more than one agent to tab between.
        ready_marker="ctrl+p commands",
        busy_marker="esc interrupt",
        # the SAME row after the first Esc of an interrupt ("⬝⬝⬝⬝■■■■  esc again to interrupt", live
        # capture dash/tests/fixtures/opencode-busy-esc-armed.txt): the turn still runs for the ~5 s
        # the second Esc is armed, and `esc interrupt` is not a substring of it.
        busy_extra=("esc again to interrupt",),
        turn_near_prompt=True,
        yolo_flags=(),
        set_title_line="",
        # opencode HIDES its input box while a permission or question is up (1.19.6, `visible =
        # permissions()==0 && questions()==0`; test/fixtures/opencode-approval.txt carries no
        # `╹▀` box, no agent row, no `tab agents` footer). The ladder still read such a pane
        # `idle`, so the marks name every inline form: the permission choices, the "Always
        # allow" and subagent "Reject" second stages, and the question tool's footer.
        dialog_marks=(
            "allow once allow always reject",
            "until opencode is restarted",
            "tell opencode what to do differently",
            "enter submit esc dismiss",
            "enter toggle esc dismiss",
            "enter confirm esc dismiss",
        ),
        # key-based (OpenRouter fleet keys) — NOT an account engine
        # DLG (draft guard, S4): the composer is the `┃` box above the footer, so text in it is
        # a HUMAN DRAFT. `prompt_row` names a box row (the bar) because the ready marker is the
        # far-away footer row, and the box capabilities below keep the status line and the
        # right-aligned badges out of the draft read.
        prompt_is_input=True,
        prompt_row=r"^[ \t]*\u2503",
        input_box_border="\u2579\u2580",  # ╹▀ the box's bottom border
        input_box_pad=6,  # a draft starts right after the bar; badges are pushed far right
        # the new-session box paints a sample prompt after `Ask anything…` (REAL capture
        # dash/tests/fixtures/opencode-home.txt); the tail rotates per screen, the prefix does not
        input_hint=r'ask anything\u2026\s*".*"',
        retry_row=r"\[retrying (?:in [\dhms ]+ )?attempt #\d+\]",
    ),
    "codex": Engine(
        name="codex",
        binary_default="codex",
        supports_session_id=False,
        supports_account=True,
        # codex-cli 0.163.0: `-c model_reasoning_effort=<v>` is a GLOBAL flag. Measured that a
        # global placed BEFORE the subcommand is semantically applied, not merely parsed --
        # `codex -m gpt-5 doctor` reports gpt-5 against a gpt-6-astra baseline -- and that an
        # unknown global in the same position is REJECTED (rc 2), so the acceptance is earned.
        supports_effort=True,
        supports_mcp_overrides=True,
        reapable=False,
        # CODEX-BUSY (measured on host-b2, codex-cli 0.162.1, 15 of 16 busy workers read 'idle'):
        # 'Tip:' was wrong in BOTH directions. Busy panes paint '└ Tip: ...' DIRECTLY BELOW
        # '◦ Working (39m 39s • esc to interrupt)', so the bottom-up scan hit the tip row and
        # returned idle without ever seeing the turn; and IDLE panes carry no Tip row at all, so
        # the marker was not even a reliable readiness signal. The prompt row is present in BOTH
        # states, which is what a ready marker should be, and `turn_above_prompt` supplies the
        # discriminator. Captures: test/fixtures/codex-busy-misread.txt.
        ready_marker="› ",  # noqa: RUF001 load-bearing: codex's actual prompt glyph
        busy_marker="esc to interrupt",
        turn_above_prompt=True,
        # column 0 only, like every codex turn-state row: an indented quote is prose
        retry_row=r"^[•◦⚠■]?\s*(?:reconnecting(?:…|\.\.\.)|stream disconnected\b.*\bretrying)",
        yolo_flags=("--dangerously-bypass-approvals-and-sandbox",),
        set_title_line="",
        config_home_env="CODEX_HOME",
        account_base_attr="codex_dir",
        shared_subpaths=("sessions",),  # flat-by-date; NO cwd-encode (recon)
        # startup dialogs replace the composer (fixtures codex-hooks-dialog, codex-update-dialog):
        # without a mark the choice row passed for a prompt and `cct ls`, the reaper and peek read
        # them `idle`. The title rows scroll out of the 6-row tail the monitor classifies, so the
        # choice rows are named too.
        dialog_marks=(
            "hooks need review",
            "update available",
            "press enter to continue",
            "trust all and continue",
            "continue without trusting",
        ),
        # the plan-mode question (request_user_input) ends in `... | esc to interrupt`, the busy
        # marker: an agent waiting on a human read `cooking`. `all` is the last of several.
        # With its notes field open the footer is one row without the busy marker: dialog_bottom.
        dialog_footer=("enter to submit answer", "enter to submit all"),
        dialog_bottom=("enter to submit answer", "enter to submit all"),
        creds_file="auth.json",
        account_mkdir=True,  # codex REQUIRES CODEX_HOME to pre-exist
        # DLG (draft guard, S4): the prompt row IS the composer, so a human's half-typed line is
        # text after the glyph and typing there would C-u it away. Three captures shape the read:
        #   * `prompt_row` accepts a NUMBERED row: a human drafting a list types `1. fix the
        #     parser` after the glyph, and refusing it read the composer as "no input line" -> idle
        #     -> a send
        #     cleared the draft (r1 finding 1). What is refused instead is a picker, by SHAPE
        #     (`picker_list`): the dialogs paint a consecutive numbered LIST of choices.
        #   * `input_hint` is the DIM placeholder the idle composer paints
        #     (codex-idle-prompt-row.ansi): the whole line being it is EMPTY, not a draft.
        #   * `prompt_footer_below`: the model/effort/cwd row and `← for agents · ? for
        #     shortcuts` sit UNDER the prompt. They are never in-box continuation content, and
        #     their presence is what says COMPOSER rather than MENU (`composer_below`).
        prompt_is_input=True,
        prompt_row=r"^[ \t]*\u203a(?:\s|$)",
        input_hint="ask codex to do anything",
        picker_list=True,
        prompt_footer_below=("? for shortcuts", "\u2190 for agents"),
        prompt_footer_rows=2,
    ),
    "agy": Engine(
        name="agy",
        binary_default="agy",  # Google Antigravity CLI (~/.local/bin/agy, on PATH)
        supports_session_id=False,  # no --session-id-at-spawn; capture-after (codex-rollout)
        supports_account=False,  # v1 single Google account; FLT-12 = future multi-account
        reapable=False,  # new engine, resume unproven; conservative (like codex/opencode)
        ready_marker="? for shortcuts",  # idle TUI footer (architect authed-TUI obs)
        busy_marker="esc to cancel",  # generating footer (obs; inline spinner is 'Generating...')
        yolo_flags=("--dangerously-skip-permissions",),
        set_title_line="",  # no observed in-TUI rename cmd; tmux name is the handle
        trust_prompt="Do you trust the contents of this project?",  # first-run modal
        # single-account v1: no config_home_env / account_dir (key-account fields stay empty)
    ),
    "gemini": Engine(
        name="gemini",
        binary_default="gemini",  # Google Gemini CLI (npm @google/gemini-cli)
        supports_session_id=False,  # its store is not claude-shaped: see pin_session_id
        pin_session_id=True,  # `--session-id <uuid>` on a fresh launch (0.70.0 --help)
        resume_flag="--resume",  # `gemini --resume <uuid>`, project(cwd)-scoped
        supports_account=False,  # v1: one Google login or GEMINI_API_KEY; no config-home switch
        reapable=False,  # new engine, lossless resume unproven: conservative like codex/agy
        # MEASURED on 0.70.0 against a loopback model (captures in test/fixtures/gemini-*.txt).
        # The input row shows this placeholder only while the composer is drawn AND empty, so
        # its absence is itself a state: see `ready_is_placeholder`.
        ready_marker="Type your message or @path/to/file",
        ready_is_placeholder=True,
        busy_marker="esc to cancel",  # ' ⠋ <phrase> (esc to cancel, 7s)', ABOVE the input row
        turn_near_prompt=True,
        yolo_flags=("--approval-mode", "yolo"),
        launch_flags=("--skip-trust",),
        # NO SELF-UPDATE. gemini 0.70.0 tries `npm install -g @google/gemini-cli` at launch
        # ("Automatic update failed") and an npm -g run can rewrite the shared global prefix. The
        # system-settings file outranks the user's own settings, so this holds whatever is in
        # ~/.gemini/settings.json; it does not edit that file. The same file turns off
        # `general.sessionRetention`, which deletes chats older than 30 days by default.
        launch_env=("GEMINI_CLI_SYSTEM_SETTINGS_PATH={root}/etc/engines/gemini-settings.json",),
        set_title_line="",  # no in-TUI rename; tmux name is the handle
        # '? Shell <cmd>' box, 'Allow execution of [Shell]?', '1. Allow once / 2. Allow for this
        # session / 3. No, suggest changes (esc)': the generic '1. yes' misses it (measured 0.70.0,
        # test/fixtures/gemini-approval.txt). The question is gone once answered.
        dialog_marks=("allow execution of",),
        session_glob=".gemini/tmp/*/chats/session-*-{id8}.jsonl",
    ),
    "pi": Engine(
        name="pi",
        binary_default="pi",  # pi coding agent (npm @earendil-works/pi-coding-agent)
        supports_session_id=False,  # its store is not claude-shaped: see pin_session_id
        pin_session_id=True,  # `--session-id <id>`: opens that session of the cwd, or creates it
        resume_flag="--session",  # `pi --session <id>` (not `--resume`, which is a picker)
        model_flag="--model",
        supports_account=False,  # provider keys in ~/.pi/agent/auth.json; no config-home switch
        reapable=False,  # new engine, lossless resume unproven
        # MEASURED on 1.6.0 against a loopback model (test/fixtures/pi-*.txt). pi has no prompt
        # glyph: the editor is two bare rules, and the one row that is always the bottom row,
        # idle and busy, is the footer with the context meter ('0.0%/128k (auto)').
        ready_marker="%/",
        # While a turn runs the editor's top rule carries a spinner and a label:
        # '── ⠧ Working ───'. Keyed on the RULE-PLUS-FRAME shape, not on the label, so a turn
        # labelled otherwise is still a turn; the ten frames are pi-tui's DEFAULT_FRAMES.
        busy_marker="── ⠋ ",
        busy_extra=tuple(f"── {frame} " for frame in "⠙⠹⠸⠼⠴⠦⠧⠇⠏"),
        turn_near_prompt=True,  # the turn row is above the footer, never below it
        yolo_flags=(),  # pi has no approval mode at all: tools run without asking
        set_title_line="",  # tmux name is the handle
        session_glob=".pi/agent/sessions/*/*_{id}.jsonl",
    ),
    "qwen": Engine(
        name="qwen",
        binary_default="qwen",  # Qwen Code (npm @qwen-code/qwen-code), a Gemini CLI fork
        supports_session_id=False,  # its store is not claude-shaped: see pin_session_id
        pin_session_id=True,  # `--session-id <id>` is in `qwen --help`
        resume_flag="--resume",  # `qwen --resume <id>`
        supports_account=False,  # credentials are qwen's own (OAuth or an OpenAI-style key)
        reapable=False,  # new engine, lossless resume unproven
        # MEASURED on 0.28.4 against a loopback model (test/fixtures/qwen-*.txt). The empty
        # composer shows a placeholder, so the marker is only a hint that a composer is drawn.
        ready_marker="Type your message or @path/to/file",
        ready_is_placeholder=True,
        # '  ⠏ <phrase> (6s · ↓ 1 tokens · esc to cancel)', the 6th non-blank row from the
        # bottom: the very edge of the tail cct classifies.
        busy_marker="esc to cancel",
        turn_near_prompt=True,
        yolo_flags=("--approval-mode", "yolo"),
        # NO SELF-UPDATE (same reason and mechanism as gemini): its system settings file wins over
        # the user's, and `general.enableAutoUpdate` is false in the shipped one.
        launch_env=("QWEN_CODE_SYSTEM_SETTINGS_PATH={root}/etc/engines/qwen-settings.json",),
        set_title_line="",  # tmux name is the handle
        session_glob=".qwen/projects/*/chats/{id}.jsonl",
    ),
    "goose": Engine(
        name="goose",
        binary_default="goose",  # Block's goose (Rust binary from the GitHub release)
        supports_session_id=False,  # its store is one sqlite db, not claude-shaped
        # Goose's own ids are dates ('20261208_1') and cannot be set, but a session NAME can:
        # `session --name <uuid>` pins it and `session --resume --name <uuid>` returns to it, and
        # the name is a column of the sessions table, which is the resume preflight.
        pin_session_id=True,
        pin_args=("session", "--name", "{id}"),
        resume_args=("session", "--resume", "--name", "{id}"),
        session_db=(
            ".local/share/goose/sessions/sessions.db",
            "select 1 from sessions where name = ?",
        ),
        launch_env=("GOOSE_TELEMETRY_OFF=1",),  # skips the first-run usage-data chooser
        model_flag="--model",  # needs a provider too: goose takes that from its own config
        supports_account=False,  # provider keys are goose's own
        reapable=False,  # new engine, lossless resume unproven
        # MEASURED on 1.60.2 against a loopback model (test/fixtures/goose-*.txt). The empty
        # composer is '> Enter to send . Ctrl+J newline' (a placeholder); the spinner row with
        # '(Ctrl+C to interrupt)' exists only until the first token, then the reply streams as
        # plain text: that phase is `silent_stream`.
        ready_marker="Enter to send",
        ready_is_placeholder=True,
        busy_marker="(ctrl+c to interrupt)",
        silent_stream=True,
        # 'GOOSE_MODE=approve': '◆  Goose would like to call the above tool, do you allow?' with
        # Allow / Always Allow / Deny / Cancel. The ◆ is the OPEN question; answered it becomes ◇
        # (measured, test/fixtures/goose-approval*.txt).
        dialog_marks=("◆ goose would like to call the above tool",),
        yolo_flags=(),  # goose's mode is GOOSE_MODE / its config; there is no flag
        set_title_line="",  # tmux name is the handle
    ),
    "aider": Engine(
        name="aider",
        binary_default="aider",  # aider-chat (PyPI), a line-based REPL, not a full-screen TUI
        supports_session_id=False,  # no ids at all: cct names the conversation's HISTORY FILE
        # `--chat-history-file <path>` is created at launch and `--restore-chat-history` reads it
        # back ("Restored previous conversation history."), so a file named by the id cct mints is
        # a pinned, resumable session; the file is also the resume preflight (`session_glob`).
        pin_session_id=True,
        pin_args=(
            "--chat-history-file",
            "{home}/.cct/aider/{id}.md",
            "--input-history-file",
            "{home}/.cct/aider/{id}.input",
        ),
        resume_args=(
            "--chat-history-file",
            "{home}/.cct/aider/{id}.md",
            "--input-history-file",
            "{home}/.cct/aider/{id}.input",
            "--restore-chat-history",
        ),
        session_glob=".cct/aider/{id}.md",
        # First-run prompts that park a detached spawn ('Add .aider* to .gitignore?', 'Open
        # documentation url?') and background noise, all switched off by flag (measured on 0.86.2).
        launch_flags=(
            "--no-check-update",
            "--no-analytics",
            "--no-show-release-notes",
            "--no-gitignore",
            "--no-show-model-warnings",
        ),
        model_flag="--model",
        supports_account=False,  # provider keys are aider's own
        reapable=False,  # new engine, lossless resume unproven
        # MEASURED on 0.86.2 against a loopback model (test/fixtures/aider-*.txt). Idle is a bare
        # `>` row between two rules, so the marker IS the prompt glyph. 'Waiting for <model>' (a
        # bouncing block) exists only until the first token, then the reply streams as plain
        # text: that phase is `silent_stream`.
        ready_marker=">",
        # "> ", "diff> ", "ask> ", "architect> ", "multi> ": col 0, a short lowercase mode word
        prompt_row=r"(?:[a-z]{1,12})?>(?=\s|$)",
        prompt_is_input=True,
        # A (Y)es/(N)o question (first-run prompts; add file, run command, apply edit) has no `>`
        # row, and classify's last resort for that is `idle`: cct would type a message INTO the
        # question. Placeholder semantics make it `blocked` (measured: ai-dialog capture).
        ready_is_placeholder=True,
        busy_marker="waiting for",
        silent_stream=True,
        # '(Y)es/(N)o' questions (add file, run shell command, apply edit): the question is the
        # BOTTOM row while it waits; answered, it stays in the scrollback as '... [Yes]: n'.
        dialog_bottom=("(y)es/(n)o",),
        yolo_flags=("--yes-always",),
        set_title_line="",  # tmux name is the handle
    ),
    "crush": Engine(
        name="crush",
        binary_default="crush",  # Charm's Crush (Go binary from the GitHub release)
        supports_session_id=False,  # its store is a per-project sqlite db, not claude-shaped
        # NO pin_session_id and NO resume_flag: crush mints its own uuid (no flag sets it), and
        # `--continue` is newest-of-project, the codex --last class. So a revive starts fresh
        # (the opencode precedent) until cct can read the id from `<cwd>/.crush/crush.db`.
        supports_account=False,  # keys live in crush's own config
        reapable=False,  # no lossless resume
        model_flag="",  # no model flag: the model is chosen in crush.json
        # MEASURED on 0.102.0 against a loopback model (test/fixtures/crush-*.txt). The composer
        # placeholder follows the state: '> Ready?' fresh, '> Ready!' after a turn, '> Prrr...'
        # while busy. Only the footer carries a stable busy word ('esc cancel').
        ready_marker="> Ready",
        ready_is_placeholder=True,
        busy_marker="esc cancel",
        # The permission modal ('Permission Required', 'Allow  Allow for Session  Deny', '←/→ choose
        # • enter confirm • esc exit') keeps the busy footer ('esc cancel') on the bottom row, so
        # the ladder read it `cooking` (measured on 0.102.0). In a WIDE pane (~120+ cols) the
        # sidebar fills the last 6 rows and the modal is out of the tail: only a narrow pane shows
        # it to cct (test/fixtures/crush-approval.txt is 80 cols; the dash scans the whole pane).
        dialog_marks=("choose • enter confirm",),
        yolo_flags=("-y",),
        set_title_line="",  # tmux name is the handle
    ),
    "vibe": Engine(
        name="vibe",
        binary_default="vibe",  # Mistral Vibe (PyPI `mistral-vibe`), the Mistral Pro plan's agent
        supports_session_id=False,  # its store is `unified/<id>/`, not claude-shaped
        # PIN-ID: `--session-id <uuid>` names the store dir (measured on 3.2.3: the dir under
        # `~/.vibe/logs/session/unified/` IS the pinned uuid) and `--resume <id>` reopens it. A
        # second process on the same session is refused, so a revive needs the first one dead.
        pin_session_id=True,
        resume_flag="--resume",
        session_glob=".vibe/logs/session/unified/{id}/meta.json",
        supports_account=False,  # the key (MISTRAL_API_KEY or ~/.vibe/.env) is vibe's own
        reapable=False,  # a lossless resume is not proven across a reap
        # `--model <ALIAS>`: an alias of vibe's config or model catalog (builtin mistral-large-4-0).
        model_flag="--model",
        # RESUME-MODEL: `--model` is "new sessions only" in vibe's own CLI — on a resume it
        # exits 1 ("Error: --model only applies to a new session", MEASURED 3.2.3) and the
        # pane dies, so a resume replays no model.
        model_on_resume=False,
        # MEASURED on 3.2.3 against a loopback model (test/fixtures/vibe-*.txt). Idle is a bare `>`
        # row between two rules, like aider's, so the same column-0 rule applies (a sign-in
        # chooser draws a `>` selector far from column 0). The turn row `Generating… (3s
        # Esc/Ctrl+C to interrupt)` sits above the prompt and carries the busy words; while a tool
        # runs it reads `Running command… (0s)` with no such words, hence busy_extra.
        ready_marker=">",
        prompt_row=r"(?:[a-z]{1,12})?>(?=\s|$)",
        prompt_is_input=True,
        busy_marker="esc/ctrl+c to interrupt",
        busy_extra=("running command…",),
        turn_near_prompt=True,
        # No `>` row means the first-run sign-in chooser or a permission dialog: blocked, not idle.
        ready_is_placeholder=True,
        # The tool-permission dialog replaces the composer: `1. Allow once ... 4. Deny`, footer
        # `↑↓/jk navigate  Enter select  Esc reject` (removed once answered).
        dialog_marks=("enter select esc reject", "enter select esc cancel"),
        # Update checks and self-update would park or rewrite a detached spawn (the gemini case).
        launch_env=("VIBE_ENABLE_AUTO_UPDATE=false", "VIBE_ENABLE_UPDATE_CHECKS=false"),
        # The spawn prompt says "Read these first: <root>/etc/roles/<role>.md", a file outside the
        # agent's workdir, and vibe parks on a permission dialog for it (measured live: three
        # asks in the first turn). `--add-dir` makes the role folder part of the workspace.
        launch_flags=("--add-dir", "{root}/etc/roles"),
        # First start in a folder holding AGENTS.md / .vibe/ parks on "Trust this folder?"
        # (measured 3.2.3, test/fixtures/vibe-trust.txt): the spawn's own cwd is pre-trusted.
        trust_list_file="trusted_folders.toml",
        yolo_flags=("--auto-approve",),
        set_title_line="",  # tmux name is the handle
    ),
}
# The dummy engine IS claude-shaped (same markers, same flags) but is only
# reachable via the binary override env or the script shipped in a checkout (a demo, no API key).
ENGINES["dummy"] = Engine(
    name="dummy",
    # SPAWN-TRUST: the dummy already mirrors claude's ACCOUNT DRIVER exactly (CLAUDE_CONFIG_DIR,
    # claude_dir, .credentials.json, the same prompt glyph), so it mirrors the trust surface too.
    # Without this the pre-trust hook would be unreachable in the only tier that can prove it is
    # WIRED rather than merely correct -- the gap unit G's SEN-11 existed to close. The sandbox
    # sets CLAUDE_CONFIG_DIR, so it writes under the state dir and never near a real config.
    trust_file=".claude.json",
    binary_default="",
    supports_session_id=True,
    supports_account=True,
    supports_mcp_config=True,  # claude-shaped: the --mcp paths are provable in the sandbox
    reapable=True,
    ready_marker="❯",  # noqa: RUF001 load-bearing: claude's actual prompt glyph
    busy_marker="esc to interrupt",
    yolo_flags=("--dangerously-skip-permissions",),
    set_title_line="/rename {name}",
    config_home_env="CLAUDE_CONFIG_DIR",
    account_base_attr="claude_dir",
    shared_subpaths=("projects",),
    creds_file=".credentials.json",
    expires_history=True,  # claude-shaped: the settings.json write is provable
    prompt_is_input=True,  # claude-shaped (DLG paths testable)
    token_env="CLAUDE_CODE_OAUTH_TOKEN",  # noqa: S106 claude-shaped: #40 paths testable
    ipc_socket=True,  # claude-shaped: the dummy binds a socket when CCT_IPC_SOCK_DIR is set
)


def _shipped_dummy(cct_dir: str) -> str | None:
    """The dummy engine this code ships, or None.

    The no-API-key demo path: `cct demo --engine dummy` works with no env var. A checkout has
    the script `test/dummy-engine/dummy-engine`; the single-file build runs its own
    `cct/fakeengine.py`, keeping its transcripts under `cct_dir`. A checkout without the script
    still refuses (see `get`).
    """
    if is_zipapp():
        from .fakeengine import VERB  # lazy: it imports transcripts, which imports this module
        from .transcripts import fake_home

        return shlex.join([*entry_argv(), VERB, "--home", fake_home(cct_dir)])
    path = os.path.join(code_root(), "test", "dummy-engine", "dummy-engine")
    return shlex.quote(path) if os.path.isfile(path) else None


def get(cfg: Config, name: str | None) -> Engine:
    """Look up an engine by name (default claude); refuse unknown or unconfigured dummy."""
    eng = ENGINES.get(name or "claude")
    if eng is None:
        raise usage(f"cct: unknown engine '{name}' (valid: {', '.join(sorted(ENGINES))})")
    if eng.name == "dummy" and not eng.binary(cfg):
        raise usage(
            "cct: engine 'dummy' needs CCT_ENGINE_CMD_DUMMY=<path> "
            "(no shipped test/dummy-engine/dummy-engine found)"
        )
    return eng


# DLG: the dialog/blocked marker ladder. Checked SPATIALLY (bottom-up row scan,
# newest row wins): a dialog occupies the bottom of the pane while it is up and
# is GONE once dismissed, so a dialog marker above the last prompt/busy row is
# history, not state. ⚠ Never add bare 'esc to cancel' here: it is agy's BUSY
# marker (the generating footer) and dialogs are matched before the busy check
# — it would misclassify a generating agy as blocked ('enter to confirm' is the
# dialog-footer marker instead).
#
# THE LADDER IS EXACTLY TWO ENTRIES. 'do you want' and 'allow this' were removed
# 2026-08-27, and the reason is EVIDENCE, not construction: no dialog shape
# WITHOUT a lower ladder entry exists in this repo or in the fleet. Every form we
# have carries '1. yes' or 'enter to confirm' on or below the selection row, so
# those two caught it and the removed pair matched nothing — dropping either
# survived the entire suite. They were NOT unreachable by construction: the scan
# below would reach a marker on the bottom row perfectly well. So if such a form
# turns up, the hole is real, and this deletion is what opened it — which is why
# DIALOG-CORPUS closes the question rather than deferring it. A new entry is
# earned by a CAPTURED pane fixture the current ladder demonstrably misses —
# evidence, then code.
_DIALOG_MARKERS = ("1. yes", "enter to confirm")
_BOX = " \t│┃|"
_SELECTORS = ("\u276f", "\u203a", ">", "\u25b8", "\u25b6")
# A SELECTED option other than the first (the cursor was moved off "1. Yes"): the marker table
# cannot see it, the selector glyph on a yes/no option row can.
_SELECTED_LATER = re.compile(r"^[ \t│┃|]*[\u276f\u203a>\u25b8\u25b6]\s*[2-9]\.\s*(yes|no)\b")


def dialog_row(ln: str) -> str:
    """The marker this (lower-cased) row shows AS A LIVE DIALOG, else ''.

    A marker is a bare substring, and a busy pane quotes things (a reply listing "1. Yes", docs
    saying "press Enter to confirm"): matching the substring anywhere read a cooking agent as
    blocked and bounced a widget send with rc 2 (2026-11-30 05:51). So the row must have the SHAPE
    of a dialog row: a SELECTED option (selector glyph, then the numbered Yes) or the dialog
    footer, which begins the row. Quoted prose has neither.
    """
    for mk in _DIALOG_MARKERS:
        i = ln.find(mk)
        if i < 0:
            continue
        lead = ln[:i].strip(_BOX)
        if (mk == "enter to confirm" and not lead) or (
            mk != "enter to confirm" and lead in _SELECTORS
        ):
            return mk
    m = _SELECTED_LATER.match(ln)
    return m.group(0).strip(_BOX + "".join(_SELECTORS)) if m else ""


_NUMBERED_ROW = re.compile(r"^[\u276f\u203a>\u25b8\u25b6]?\s*\d+\.\s")
_SELECTOR_ROW = re.compile(r"^[\u276f\u203a>\u25b8\u25b6]\s*\S")


def dialog_title(tail: str) -> str:
    """The question a dialog on screen asks, '' if none can be read.

    The nearest row ending in '?' above the first option row: the first NUMBERED row, else the
    first selected row (a dialog with unnumbered options, and a draft in the box above a prompt, are
    why numbered wins). "Do you want to use this API key?", "Do you want to proceed?". It is the
    readable reason for rc 2 / the dash blocked state, so a new prompt (account change, Remote
    Control opt-in, a tool approval) is named without cct knowing its exact wording.
    """
    rows = [ln.strip().strip(_BOX) for ln in tail.splitlines() if ln.strip()]
    first = next((i for i, r in enumerate(rows) if _NUMBERED_ROW.match(r)), -1)
    if first < 0:
        first = next((i for i, r in enumerate(rows) if _SELECTOR_ROW.match(r)), -1)
    for r in reversed(rows[: max(first, 0)]):
        if r.endswith("?"):
            return r[:100]
    return ""


DIALOG_FOOTER_ROWS = 4  # a wrapped question footer at 45 columns takes 3 (captured)


def _engine_dialog(eng: Engine, low: str) -> bool:
    """True when the (lower-cased) tail shows one of this engine's own permission dialogs."""
    if not (eng.dialog_marks or eng.dialog_bottom or eng.dialog_footer):
        return False
    if eng.name == "opencode":
        from . import prompts

        # a modal overlay has no fixed wording: its title row ends in `esc` (the box stays drawn)
        if prompts.oc_modal([row for row in low.splitlines() if row.strip()]) is not None:
            return True
    rows = [" ".join(row.split()) for row in low.splitlines() if row.strip()]
    if any(m in row for row in rows for m in eng.dialog_marks):
        return True
    foot = " ".join(rows[-DIALOG_FOOTER_ROWS:])
    if foot.endswith(eng.busy_marker.lower()) and any(m in foot for m in eng.dialog_footer):
        return True
    return bool(rows) and any(m in rows[-1] for m in eng.dialog_bottom)


_LOGIN_MARKERS = ("please run /login", "invalid authentication credentials")
_CAP_MARKERS = ("usage limit reached", "approaching usage limit")
# A bare "api error" used to count: a 500 or a timeout in the 6-line tail then blocked every send
# (rc 2) and drew nudges at an idle prompt, waiting for a message the engine had told the human to
# resend. Only the capacity/limit kinds (overloaded, 429, 529) are a rate state; the rest is idle.
_RATE_MARKERS = (
    "temporarily limiting requests",
    "rate limited",
    "api error: overloaded",
    "api error: 429",
    "api error: 529",
)
# `API Error: Connection lost mid-response ... Resend your message` is the NETWORK dropping, not a
# rate limit, and the pane is idle and waiting for exactly the message a "blocked" verdict would
# refuse (qa-tetris-m37b, 2026-12-07). A bare "api error" next to one of these is deliverable.
_TRANSPORT_MARKERS = (
    "connection lost",
    "connection error",
    "unable to connect",
    "econnreset",
    "etimedout",
    "socket hang up",
    "fetch failed",
    "network error",
)


def _rate_marker(low: str) -> str:
    """The rate-limit marker in lowercased pane text; "" for none (or only a lost link)."""
    for m in _RATE_MARKERS:
        if m in low and not (
            m.startswith("api error") and any(t in low for t in _TRANSPORT_MARKERS)
        ):
            return m
    return ""


# claude's reply bullet, tool result and turn summary: rows it only prints with no dialog open
_OUTPUT_ROW = re.compile(r"^(?:●|\s*⎿|✻ .* for \d)")


def open_modal(engine_name: str, pane: str) -> bool:
    """A dialog marker on the CURRENT screen, not superseded by an empty input prompt.

    #146: a stuck draft can sit below a question overlay, so last-row precedence alone
    misses it. An empty prompt below the dialog is evidence it was dismissed; a draft
    below it is the wedge signature. Callers must pass a capture WITHOUT scrollback.
    The markers remain the classifier's one table, not a second list of UI phrases.
    No prompt below the marker means the dialog is still visible, not that a draft exists:
    stale inbound can also be stranded behind an unanswered question or resume picker.
    """
    rows = pane.splitlines()
    for i in range(len(rows) - 1, -1, -1):
        if _OUTPUT_ROW.match(rows[i]):
            return False  # printed below it: a human's "1. yes" echo, not an overlay (sweep B9)
        if dialog_row(rows[i].lower()):
            below = "\n".join(rows[i + 1 :])
            # None means no subsequent input prompt (e.g. a dialog footer is last).
            return input_line_text(engine_name, below) != ""
    return False


# The dim placeholder claude paints on the input line while messages are queued
# mid-turn. It looks like input-line text but is NOT a human draft — senders
# give it its own conservative handling (C-u must never gamble with a queue).
QUEUE_PLACEHOLDER = "press up to edit queued messages"

# VIBE (P1 2026-12-21): vibe COLLAPSES a long paste into a bare "[Pasted N characters]"
# marker (measured: a 1279-char cct paste read back as "[Pasted 1279 characters]"). Unlike
# claude's "[Pasted text #N +M lines]" chip its count is EXACT, so N naming the character (or
# UTF-8 byte) count of a text cct itself typed is PROOF the marker is cct's own paste, not a
# human draft. Shared by every chip reader (messaging, ptyhost, drafts, inbox) so the shape
# lives in exactly one place. Whitespace-optional: the box readers hand in squashed text,
# where every space is gone.
VIBE_CHIP_RE = re.compile(r"\[\s*pasted\s*(\d+)\s*characters?\s*\]", re.IGNORECASE)


def vibe_chip_count(text: str | None) -> int | None:
    """The exact character count of a BARE vibe "[Pasted N characters]" marker, or None.

    Full-line only: a marker with words around it is a human draft that quotes or surrounds a
    chip, and clearing the line would destroy their words with it.
    """
    m = VIBE_CHIP_RE.fullmatch((text or "").strip())
    return int(m.group(1)) if m else None


# opencode 1.19.6 collapses a paste of 3+ lines (or over 150 characters) into "[Pasted ~N lines]",
# N = newlines of the trimmed paste + 1. Measured with a 41-line `cct send`.
_OPENCODE_CHIP_RE = re.compile(r"\[\s*pasted\s*~\s*(\d+)\s*lines?\s*\]", re.IGNORECASE)


def opencode_chip_names(box: str | None, text: str) -> bool:
    """Is `box` a BARE opencode paste marker whose line count is that of `text`?"""
    m = _OPENCODE_CHIP_RE.fullmatch((box or "").strip())
    return m is not None and int(m.group(1)) == text.strip().count("\n") + 1


_CLAUDE_CHIP_RE = re.compile(r"\[pasted text #\d+(?: \+\d+ lines?)?\]", re.IGNORECASE)


def paste_marker(text: str | None) -> str:
    """The first collapsed-paste marker (claude's or vibe's) in an input line, '' without one.

    ONLY the marker: a human may have typed around it, and this goes into another agent's stderr.
    """
    m = _CLAUDE_CHIP_RE.search(text or "") or VIBE_CHIP_RE.search(text or "")
    return m.group(0) if m else ""


def vibe_chip_visible(text: str | None) -> bool:
    """Does this rendered text carry a vibe collapsed-paste marker (anywhere in it)?"""
    return bool(VIBE_CHIP_RE.search(text or ""))


_BOX_CHARS = re.compile(r"[│┃╭╮╰╯┌┐└┘├┤─]")
# COMPOSER: opencode's input box is framed by a left bar on every one of its rows, the mark that
# says "this row belongs to the composer" rather than to the chat scrolling above it.
_BOX_BAR = "\u2503"

# claude's live status row, keyed on the PERMISSION-MODE GLYPH rather than on
# one variant's words. PROVENANCE: test/fixtures/footers/claude-status-footers-*
# — every distinct shape on the live fleet, 63 panes swept read-only 2026-08-03.
# ALL of them carry '⏵⏵'; one of them ('⏵⏵ auto mode on …') does NOT say
# "bypass permissions", which is what this used to key on at five call sites.
# Nothing breaks TODAY only because claude draws a border between the input box
# and the footer, and the border stops the row walks first — a masked
# dependency, not a safe one. The legacy words stay in the OR as a fallback for
# a pane whose glyph did not render (older terminal, stripped capture).
# SHAPED (sweep B5): the glyph on a row that is no prompt row (vim mode puts "-- INSERT --" before
# it) or, unrendered, a row that STARTS with the mode's words. The words anywhere in a row also
# named a draft ("restart it with bypass permissions") and the plan approval's selected
# "1. Yes, and bypass permissions", and both were skipped as furniture.
_FOOTER_ROW = re.compile(
    "^(?![\\s│┃|]*[\u276f\u203a])(?:.*⏵⏵|[\\s│┃|]*bypass permissions on\\b)", re.IGNORECASE
)


def _is_status_footer(row: str) -> bool:
    """Is this claude's status footer (never input, never a dialog, never a draft)?

    Its ONLY state signal is the busy marker ('… · esc to interrupt · …'); every
    other thing on it is decoration. See classify() for why blanket-skipping it
    would be wrong.
    """
    return bool(_FOOTER_ROW.match(row))


def _box_strip(s: str) -> str:
    """Collapse a pane row to its content: box-drawing chars out, whitespace squashed."""
    return re.sub(r"\s+", " ", _BOX_CHARS.sub(" ", s)).strip()


# IDLE-BG: an ACTIVE spinner row, which claude paints while a turn runs and REPLACES with a
# "<Verb> for Ns · done <time>" summary when the turn ends. POSITION is the load-bearing half of
# this rule, not the row's shape, because every shape-only anchor I tried failed on real rows in one
# direction or the other, measured across 27 live fleet panes (22 distinct ellipsis rows, IBG-06):
#   * "one word then the ellipsis" MISSES "· Compacting conversation… (1m 8s · ↓ 2.9k tokens)",
#     live on a review clone, and would have typed into a pane mid-compaction.
#   * "a digit right after the parenthesis" MISSES "· Canoodling… (running UserPromptSubmit hook ·
#     1s)", live on acme-co-manager: a turn whose first phase is a hook.
#   * requiring the elapsed time at all MISSES the timer-less frame "✻ Perambulating…".
#   * dropping the time requirement without a position bound FIRES on scrollback: one reviewer's
#     pane held the finished tool row 'echo "### no… (6m 7s · 6 lines)', and claude ends
#     width-truncated rows with an ellipsis too ("$S/panes |…", and a half-typed input line
#     ending the same way). A false busy makes the pane undeliverable: this unit's own defect.
# So the shape stays LOOSE and the SEARCH is bounded: the spinner is the newest row, so it is looked
# for only just above the input box. Measured distance from the prompt row to the spinner row was
# EXACTLY 3 on all six real busy panes observed (three developer panes, a reviewer,
# acme-co-manager, a mid-compaction pane and a hook-phase turn); the window is
# double that for layout drift. Inside it the loose shape has ZERO false positives on every pane and
# every saved fixture available — the one row it matches anywhere is the genuine spinner in
# claude-working.txt. This is MON-02's bottom-row precedence applied to the one signal that is
# positional. It is also why the completed-turn summary needs only the " done " exclusion below:
# on an idle pane, the row at that distance IS that summary.
# claude's reply bullet and tool-result glyph start OUTPUT, never the spinner: "● Waiting for the
# gate run…" read an idle agent with a background shell as cooking until its next turn (sweep B6).
_SPINNER_ROW = re.compile(r"^\s*[^\w\s❯●⎿]\s*\w[\w' -]*…")  # noqa: RUF001 the prompt glyph, excluded on purpose
_SPINNER_WINDOW = 6
# rows from the bottom: codex's status row, or opencode's composer box plus turn row
RETRY_WINDOW = 10


def _turn_window(rows: list[str], prompt_at: int) -> list[str]:
    """The rows above the prompt that can still carry a RUNNING-TURN marker.

    CODEX-QUEUED. codex paints a pending-submission block BETWEEN the turn row and the
    prompt: a "Messages to be submitted after next tool call" header plus one
    "\u21b3 [from <agent>] ..." row per queued message, each wrapping over several more.
    A fleet with chatty peers makes that block taller than any fixed window, so the
    6 rows above the prompt were all queued text and the turn row was never consulted.
    Measured on the host-b2 fleet (22 live codex panes, 2026-10-12): 4 queued messages put
    the turn row 16 non-blank rows above the prompt, and that session read `idle` while
    it was compacting context.

    The budget is therefore spent on NON-INDENTED rows only. codex renders every
    turn-state row at column 0 ("\u25e6 Working (...)", "\u2022 Compacting context (...)") and
    indents everything subordinate to it -- wrapped message text, the "\u2514 Tip:" row --
    so skipping indented rows walks past a block of any height while keeping the window
    BOUNDED, which is what stops a transcript that merely quotes the marker from
    outranking a ready prompt. Verified across 31 captures (22 live panes + 9 snapshots):
    of 37 "esc to interrupt" rows, NONE is indented; 22 of 22 live verdicts correct, up
    from 21, with exactly one changed.

    THE BUDGET'S VALUE IS NOT PINNED BY ANY CAPTURE, and saying so is the point. Every
    busy capture resolves at DEPTH 1 -- the first non-indented row above the block is the
    submit header, which already carries the busy marker -- so an arm narrowing 6 to 1
    would SURVIVE. The margin exists for GRACEFUL DEGRADATION, not for today's corpus:
    matching the marker rather than the header's wording means that if codex ever drops
    the marker from that header, the walk continues and reaches the "Working (...)" row
    above it instead of silently reading idle. The only capture that would discriminate
    is one codex does not currently produce.

    NOT a cooking signal on its own, deliberately: a queued "[from ...]" row is NOT
    proof of a running turn. All 3 idle panes in that same capture carry a delivered
    "\u203a  [from <agent>]" row with no turn row anywhere, so treating any queued block as
    busy would have turned 3 of 22 panes falsely busy to fix 1 -- and a false `cooking`
    is the more expensive error, because `send` waits out its timeout against a pane
    that was ready the whole time.
    """
    out: list[str] = []
    for row in reversed(rows[:prompt_at]):
        if not row.strip():
            # A BLANK ROW CANNOT CARRY A MARKER, so spending budget on one can only ever lose
            # the turn row. `classify` already filters blanks out of `rows`, so this is
            # unreachable from the one live caller -- which is exactly why it is here: a bound
            # that is correct only because of what its single caller happens to do is correct
            # by coincidence, and `"".isspace()` is False, so the indent test below does NOT
            # cover this case. Reviewer's catch (c2905bf review); see test_cqd_04.
            continue
        if row[:1].isspace():
            continue  # subordinate to a turn row, never one itself
        out.append(row)
        if len(out) == _SPINNER_WINDOW:
            break
    return out


# A BACKGROUND TASK THE FOOTER ITSELF NAMES is what makes the busy marker ignorable. claude lists
# running background shells in the footer ("· 1 shell ·", "· 5 shells ·"); when the marker is there
# and no such count is, the only interruptible thing is THE TURN, so the pane is cooking and the
# spinner never has to be found. Measured over every busy-footer capture taken on this fleet: of the
# six with NO shell count, four carried a spinner and two were `waiting for api response` — not one
# was genuinely idle. Without this, a pane with no background shells that is merely STREAMING TEXT
# (no spinner row at all) reads deliverable, which prod got right by treating the footer as
# decisive; that would be a regression shipped inside the fix for the opposite bug.
# The agent count in the footer is NOT a second background task to allow for: my own pane showed
# "· 7 shells · esc to interrupt · ← 7 agents" while running SEVEN background shells and ZERO
# background agents, so that number counts available agent TYPES. Panes differ only in whether they
# print "← 7 agents" or "← for agents", which tracks configuration, not work in flight.
_FOOTER_SHELLS = re.compile(r"\b\d+\s+shells?\b")


def _is_active_spinner(row: str) -> bool:
    """True for a row that is claude's live spinner, False for its completed-turn summary."""
    return bool(_SPINNER_ROW.match(row)) and " done " not in row


def classify(  # noqa: C901, PLR0911, PLR0912 flat marker ladder; a lookup table would obscure the ordered precedence
    engine_name: str | None,
    tail_text: str | None,
    *,
    skip_errors: bool = False,
    input_empty: bool | None = None,
) -> str:
    """Classify a pane tail into a lifecycle state.

    Returns one of: needs_login|cooking|usage_capped|rate_limited|blocked|
    input_busy|idle|idle_bg|booting. Single source of marker truth (F2 class). Busy/
    ready/dialog use BOTTOM-ROW precedence (MON-02): the newest row wins.

    DLG (dialog-guard, allowlist rule 2026-07-28): 'idle' is PROOF OF
    READINESS — the prompt row must be PROMPT-GLYPH-AND-EMPTY, including any
    in-box continuation rows below it (a wrapped draft). A prompt row carrying
    text (queued messages / a half-typed line) is 'input_busy': typing there
    would destroy user input. Dialogs are matched SPATIALLY (bottom-scoped, see
    _DIALOG_MARKERS): at the bottom of the tail = blocked; above the last
    prompt row = dismissed history.

    ERROR states (needs_login/usage_capped/rate_limited) are position-
    INDEPENDENT here — after an error the engine returns to the prompt, so a
    fresh error also sits above a prompt row and spatial scoping would feed a
    dead agent. They are TIME-gated instead (transcripts.time_gate_error):
    callers with a mapping route through that gate; skip_errors=True is the
    gate's re-entry to read the underlying state of a replayed pane.

    The '⏵⏵ bypass permissions' status footer is claude's live status row. It carries the busy
    marker '… · esc to interrupt · …' while cooking AND in some states that are NOT a running
    turn, of which a live background task is one — NOT, as this docstring claimed until
    2026-10-05, 'while any BACKGROUND task is alive'. That stronger reading is refuted by both
    REAL captures in test/fixtures (a shell count present, no marker) and by 54 more live
    captures; the sufficient condition is unmeasured and only the consequence is. That is why the
    marker is deferred rather than decisive: taking it at face value classified an idle agent with
    a gate watcher as 'cooking' indefinitely. A ready prompt row with an EMPTY
    input line above a busy footer is 'idle_bg' — idle, with background work running, and
    DELIVERABLE. The footer still never counts as input or dialog.

    'idle_bg' is a distinct state rather than plain 'idle' on purpose. The reaper gate is
    `state == "idle"` (monitor.py), so a separate name keeps a session with live background work
    UNREAPABLE by construction instead of by a new guard someone could forget — only the callers
    that should treat it as ready (send) opt in explicitly.
    """
    low = (tail_text or "").lower()
    if not low.strip():
        return "booting"
    if not skip_errors:
        if any(m in low for m in _LOGIN_MARKERS):
            return "needs_login"
        # cap / rate markers are position-independent, so a COOKING pane that merely quotes one
        # (a reply about rate limits, a log line) read as blocked. A capped or rate-limited
        # engine is not mid-turn: while the ladder itself says cooking, the marker is quoted text.
        capped = any(m in low for m in _CAP_MARKERS)
        rated = bool(_rate_marker(low))
        if (capped or rated) and classify(
            engine_name, tail_text, skip_errors=True, input_empty=input_empty
        ) != "cooking":
            return "usage_capped" if capped else "rate_limited"
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    if _engine_dialog(eng, low):
        return "blocked"
    if eng.name == "codex" and codexstart.model_error(tail_text or ""):
        return "blocked"  # nothing typed can succeed until the model changes
    busy = eng.busy_marker.lower()
    # PER ROW, never pane-wide: a transcript quoting "compacting conversation", or this
    # source open in an editor, must not make a live session read busy. Same discipline the
    # dialog ladder learned the hard way (AR2).
    busy_marks = (busy, *(m.lower() for m in eng.busy_extra))
    rows = [row for row in low.splitlines() if row.strip()]
    footer_busy = False
    for i in range(len(rows) - 1, -1, -1):
        ln = rows[i]
        if _is_status_footer(ln):
            # IDLE-BG: the footer's busy marker is DEFERRED, not decisive. Claude paints
            # '… · esc to interrupt · …' in states that are not a running turn, and a live
            # background task is one of them — NOT, as this comment used to claim, "whenever a
            # background task is alive": both real captures in test/fixtures carry a shell count
            # with no marker, and 54 live captures agree (cct-rev-lastact). The sufficient
            # condition is unmeasured; only the consequence is. A session idle at an empty prompt
            # with a gate watcher
            # running read 'cooking' forever, and `send` waited out its hard timeout against a
            # pane that was ready the whole time. Measured: 64 of 70 sends to one such agent
            # since the last reboot came back unconfirmed (91%).
            #
            # It cannot be blanket-skipped either: a cooking claude whose SPINNER row carries no
            # marker leaves the footer as the only busy signal (live layout 2026-07), and losing
            # that is the double-type hazard. So the footer is remembered and the rows above
            # decide — a ready prompt with an empty input line outranks it, nothing else does.
            if any(m in ln for m in busy_marks):
                if not _FOOTER_SHELLS.search(ln):
                    return "cooking"
                footer_busy = True
            continue
        if dialog_row(ln):
            return "blocked"
        if any(m in ln for m in busy_marks):
            return "cooking"
        if _prompt_end(eng, ln, lower=True) >= 0:
            if _picker(rows, i, eng):
                return "blocked"  # a numbered MENU: not the composer, nothing to type into
            # A COOKING pane looks identical here: claude keeps the input box drawn and EMPTY
            # while a turn runs (test_dlg_09's PANE_LIVE_COOKING), so "empty prompt + busy footer"
            # alone cannot tell cooking from idle-with-background-work. The spinner row above is
            # what separates them, and it is consulted ONLY in this ambiguous case so the common
            # paths keep their bottom-row precedence.
            window = rows[max(0, i - _SPINNER_WINDOW) : i]
            if footer_busy and any(_is_active_spinner(r) for r in window):
                return "cooking"
            # TURN ROW NEAR THE PROMPT (gemini): the same question as the codex block below, for
            # an engine whose turn row may be indented, which that walk would skip. `window` is
            # the rows nearest the prompt, bounded like the spinner search and for the same
            # reason: a marker quoted far up the transcript must not outrank a prompt.
            if eng.turn_near_prompt and any(m in r for r in window for m in busy_marks):
                return "cooking"
            # CODEX-BUSY: for an engine whose turn row sits ABOVE the prompt, the same window is
            # the discriminator — with no status footer there is nothing else to defer to. Gated
            # on the engine so claude's ladder stays byte-identical: its footer IS the signal, and
            # making this unconditional would let a stale row six lines up outrank a ready prompt.
            if eng.turn_above_prompt and any(
                m in r for r in _turn_window(rows, i) for m in busy_marks
            ):
                return "cooking"
            idle_state = "idle_bg" if footer_busy else "idle"
            if not eng.prompt_is_input:
                return idle_state
            # #15: when the caller could read the CURSOR, it decides — painted
            # text with the cursor still at the input start is the engine's own
            # hint, not typed input (dim/bright cannot tell them apart, and the
            # hints are per-session so no literal list can). Without cursor data
            # we fall back to the text reading, which errs toward input_busy.
            if input_empty is not None:
                return idle_state if input_empty else "input_busy"
            if eng.input_box_border:  # COMPOSER: the box's draft rows decide, not the status line
                return "input_busy" if _box_text(rows, eng) else idle_state
            if _not_hint(eng, _box_strip(ln[_prompt_end(eng, ln, lower=True) :])):
                return "input_busy"
            if _continuation_rows(rows, i, eng):  # in-box continuation rows (wrapped draft)
                return "input_busy"
            return idle_state
    # No prompt row at all. A busy footer is then the only signal there is, and it means what it
    # always meant: the engine is working with nothing ready below it.
    if footer_busy:
        return "cooking"
    if eng.ready_is_placeholder:
        return "blocked"
    return "idle"


_READY_STATES = ("idle", "idle_bg", "input_busy")


def _spinner_above(rows: list[str], at: int) -> bool:
    """Is claude's live spinner the newest thing printed above the input box at row `at`?

    The task list and tips under a spinner are indented, so the walk skips them, however many there
    are (sweep B6: two task rows pushed the spinner out of every fixed window). The first row of
    output ends it: a spinner is only ever painted below that.
    """
    for row in reversed(rows[:at]):
        if row[:1].isspace() or _RULE_ROW.match(row) or _CLAUDE_INPUT.match(row):
            continue  # subordinate rows, the box's own rule, a queued message
        return _is_active_spinner(row.lower())
    return False


def on_screen(
    engine_name: str | None, pane_text: str | None, state: str, input_empty: bool | None = None
) -> str:
    """`state`, read off the last six rows, corrected by what only the WHOLE screen shows.

    THE step every reader takes after `classify` (sweep B2): six rows do not reach the cursor row of
    a claude question, so 12 of 25 dialog captures read `idle` and rename, the titler and compact
    typed into them. A verdict that says "ready" or "a draft" is therefore checked for an open form,
    a prompt row above the tail (a tall draft), and a spinner above its own task list.
    """
    if state not in _READY_STATES:
        return state
    if form_open(engine_name, pane_text):
        return "blocked"
    rows = [row for row in (pane_text or "").splitlines() if row.strip()]
    at = live_composer(engine_name, rows)
    if at is None:
        return state
    if at < len(rows) - 6:
        state = classify(
            engine_name, "\n".join(rows[at:]), skip_errors=True, input_empty=input_empty
        )
    return "cooking" if state == "idle_bg" and _spinner_above(rows, at) else state


def matched_marker(tail_text: str | None, state: str) -> str:
    """The pane text that made `classify` say `state`, '' when there is none to name.

    For the refusal message: a wrong block can then be read off the log instead of guessed.
    """
    low = (tail_text or "").lower()
    marks = {
        "needs_login": _LOGIN_MARKERS,
        "usage_capped": _CAP_MARKERS,
    }.get(state)
    if state == "rate_limited":
        return _rate_marker(low)
    if marks:
        return next((m for m in marks if m in low), "")
    if state == "blocked":
        return next((mk for r in reversed(low.splitlines()) if (mk := dialog_row(r))), "")
    return ""


def _retrying(eng: Engine, low: str) -> bool:
    """True when the bottom of the (lower-cased) tail shows this engine's model-call retry row."""
    if not eng.retry_row:
        return False
    rows = [row for row in low.splitlines() if row.strip()][-RETRY_WINDOW:]
    return any(re.search(eng.retry_row, row, re.IGNORECASE) for row in rows)


def tail_kind(engine_name: str | None, tail_text: str | None) -> str:  # noqa: PLR0911 flat ladder
    """What the pane TAIL says, and nothing about busy/idle (#77, the state graph's `tail` probe).

    One of ``none | prompt | dialog | login | cap | rate | compacting | retry``. Built from the SAME
    marker tables `classify` uses (no second list of UI phrases), but it never reads the busy
    glyph: whether a turn is running is the kernel probes' call, this only names what the last
    rows show. Dialog and compaction are per-row and bottom-scoped like `classify`; login / cap /
    rate are position-independent (time-gating them is the caller's job, as in `classify`).
    """
    low = (tail_text or "").lower()
    if not low.strip():
        return "none"
    for kind, marks in (("login", _LOGIN_MARKERS), ("cap", _CAP_MARKERS), ("rate", ())):
        hit = _rate_marker(low) if kind == "rate" else any(m in low for m in marks)
        if hit and (
            kind == "login" or classify(engine_name, tail_text, skip_errors=True) != "cooking"
        ):
            return kind
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    # a retry row left in scrollback after the turn ended is history, so it counts only mid-turn
    if _retrying(eng, low) and classify(engine_name, tail_text, skip_errors=True) == "cooking":
        return "retry"
    extra = tuple(m.lower() for m in eng.busy_extra)
    rows = [row for row in low.splitlines() if row.strip()]
    for i in range(len(rows) - 1, -1, -1):
        ln = rows[i]
        if _is_status_footer(ln):
            continue
        if dialog_row(ln):
            return "dialog"
        if any(m in ln for m in extra):
            return "compacting"
        if _prompt_end(eng, ln, lower=True) >= 0:
            return "prompt"
    return "none"


def _prompt_end(eng: Engine, row: str, *, lower: bool = False) -> int:
    """The column just after the prompt marker on `row`, -1 when `row` is not a prompt row.

    ONE predicate for every reader (classify, the cursor path, the input text readers). `lower`:
    the row was lower-cased, so compare against the lower-cased marker.
    """
    if eng.prompt_row:
        m = re.match(eng.prompt_row, row, re.IGNORECASE)
        return m.end() if m else -1
    marker = eng.ready_marker.lower() if lower else eng.ready_marker
    i = row.find(marker)
    return -1 if i < 0 else i + len(marker)


def _not_hint(eng: Engine, text: str) -> str:
    """`text` as input CONTENT: '' when it is the engine's own placeholder, unchanged otherwise.

    The placeholder is the engine's, not the human's: codex paints `Ask Codex to do anything` dim
    on an empty composer and opencode's new-session box paints `Ask anything… "<sample>"`.
    Every reader that has only TEXT (no escapes to read the dim, no cursor to anchor) must call
    this, or it calls every idle pane of those engines `input_busy` (DLG, S4). The match is in
    FULL (`fullmatch`): a human typing a sentence that BEGINS with the placeholder is composing,
    and a prefix rule called their line EMPTY and cleared it (r1 nit 3).
    """
    return "" if eng.input_hint and re.fullmatch(eng.input_hint, text, re.IGNORECASE) else text


def _composer_rows(rows: list[str], eng: Engine) -> list[str] | None:
    """The DRAFT rows of a boxed composer (opencode), None when no input box is on screen.

    COMPOSER (see the cap comments on `input_box_border`/`input_box_pad`): the box is the run of
    `┃` rows directly above its `╹▀` bottom border. What is NOT a draft, and must never be read
    as one: the LAST in-box row (the mode/model status line, `┃  Build · <model>`) and any row
    whose content starts far from the bar (a right-aligned `┃   /path/to/project` badge). What
    IS: left-aligned text on the rows above, which is exactly where the editor paints it.
    """
    border = next((i for i in range(len(rows) - 1, -1, -1) if eng.input_box_border in rows[i]), -1)
    if not eng.input_box_border or border < 0:
        return None  # no box: a permission/question replaces it, or this is not a session screen
    box: list[str] = []
    for row in reversed(rows[:border]):
        if _BOX_BAR not in row:
            break  # a row without the left bar (the chat, a footer) ends the composer
        box.append(row)
    box.reverse()
    out: list[str] = []
    for row in box[:-1]:  # the last in-box row is the status line, never a draft
        text = row.split(_BOX_BAR, 1)[1]
        if text.strip() and len(text) - len(text.lstrip()) <= eng.input_box_pad:
            out.append(_box_strip(text))
    return out


# A numbered OPTION row: what a menu prints under its title, selected (`1. Yes` after the engine's
# glyph) or not (`  2. No`). Same shape aider and claude use, so it is matched on the number and the
# separator, and the glyphs are optional.
_OPTION_ROW = re.compile(r"^[\s\u203a\u276f>|\u2503]*(\d+)[.)]\s")


def composer_below(engine_name: str | None, rows: list[str], i: int) -> bool:
    """Is the engine's COMPOSER status footer painted below row `i`?

    THE FRAME TEST (DLG, S4-r2). A dialog OWNS the screen: the engine replaces its composer, so no
    composer status row is painted under the menu's options (codex-trust/hooks/update-dialog end on
    their `Press enter to ...` hint and nothing else). A composer paints them under whatever the
    human typed. That is what separates a PICKER from a numbered DRAFT — a human's multi-line list
    (`1. foo` / `2. bar`) has the same numbers as a 2-option menu, and counting them read the draft
    as a menu: protection OFF and `cct answer` would have typed `1`/`2` into their line.

    False for an engine that declares no footer marks (`prompt_footer_below`), so every other
    engine keeps its own rules byte-identical.
    """
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    if not eng.prompt_footer_below:
        return False
    return any(m in r.lower() for r in rows[i + 1 :] for m in eng.prompt_footer_below)


_RULE_ROW = re.compile("^─{8}")  # column 0: claude indents what it prints, so only its own chrome
_CLAUDE_INPUT = re.compile("^\u276f(?:\\s|$)")
_CODEX_INPUT = re.compile("^\u203a(?:\\s|$)")
# codex's model row, `<model> <effort> · <cwd>[ · <title>]`: no dialog's key hint names a path
_CODEX_STATUS = re.compile("^\\s+\\S.* \u00b7 [~/]")
# a row that can only be a dialog's (or a secret prompt's), never what sits under a composer
_NOT_BELOW_COMPOSER = re.compile(
    "^[\\s│]*(?:\u276f|\\d+[.)]\\s)|[:>?]\\s*$|esc to cancel|press (?:enter|any key)"
    "|to navigate|enter to (?:select|continue|confirm)",
    re.IGNORECASE,
)
# a dialog's key-hint row, whole or wrapped, closing what else looks like the input box's draft
_HINT_ROW = re.compile(r"[\s│]*(?:↑|enter to |esc to |press ↑|type to )", re.IGNORECASE)


# the same for codex's own hints: approval, pickers, trust, question notes
_CODEX_HINT_ROW = re.compile(
    r"\s*(?:press enter |enter (?:select|continue) |tab (?:to|or) )", re.IGNORECASE
)


def live_composer(engine_name: str | None, rows: list[str]) -> int | None:
    """Index of the prompt row when the engine's own INPUT BOX is the bottom of the screen.

    THE one answer to "is a dialog up, or is that text history (or a draft)?": a dialog replaces the
    composer, so while the composer is drawn at the bottom no form is open, whatever the words above
    it or inside it say (sweep 2026-12-24, B1/B3/B4). Judged by the FRAME, never by the draft's
    text: claude draws a rule, the prompt row, indented continuation rows, a rule, then status rows;
    codex draws the prompt row over its marked status rows, or (0.179) between two rules over them.
    None = not proven, which is not "a form is open": callers then fall back to their own, holding,
    rules.
    """
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    at = [i for i, r in enumerate(rows) if r.strip()]
    rules = [k for k, i in enumerate(at) if _RULE_ROW.match(rows[i])]
    box, below = [], []
    if len(rules) >= 2:
        box = [rows[i] for i in at[rules[-2] + 1 : rules[-1]]]
        below = [rows[i] for i in at[rules[-1] + 1 :]]
    # the frame itself: the prompt row first, indented rows after it, no key hint closing them
    ruled = (
        bool(box)
        and not any(r[:1].strip() for r in box[1:])
        and not any(_HINT_ROW.match(r) for r in box[1:][-2:])
    )
    if eng.prompt_footer_below:
        # ruled: the status block and nothing else under it. A typed draft drops the marked row,
        # so the model row is the proof and a second row has to carry a mark.
        if (
            ruled
            and _CODEX_INPUT.match(box[0])
            and not any(_CODEX_HINT_ROW.match(r) for r in box[1:][-2:])
            and 0 < len(below) <= eng.prompt_footer_rows
            and _CODEX_STATUS.match(below[0])
            and all(any(m in r.lower() for m in eng.prompt_footer_below) for r in below[1:])
        ):
            return at[rules[-2] + 1]
        if not any(m in rows[i].lower() for i in at[-2:] for m in eng.prompt_footer_below):
            return None
        top = next((i for i in reversed(at) if not rows[i][:1].isspace()), -1)
        return top if top >= 0 and _CODEX_INPUT.match(rows[top]) else None
    if eng.ready_marker != _CURSOR:
        return None
    if (
        not ruled
        or not _CLAUDE_INPUT.match(box[0])
        or any(_NOT_BELOW_COMPOSER.search(r) for r in below)
    ):
        return None
    return at[rules[-2] + 1]


def ready_row(engine_name: str | None, row: str) -> bool:
    """Is `row` the input row of an engine whose dialogs REPLACE it (gemini, qwen, aider, vibe...)?

    For these a drawn input row below some text proves no dialog is up there. claude, codex and
    opencode are judged by their frame instead (`live_composer`, `prompts.opencode_detect`).
    """
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    return eng.ready_is_placeholder and _prompt_end(eng, row) >= 0


def _picker(rows: list[str], i: int, eng: Engine) -> bool:
    """Is rows[i] one option of a numbered MENU rather than the engine's composer row?

    PICKER (DLG, S4-r1/r2). The number cannot decide it: codex's dialogs paint their choices as a
    numbered LIST whose selected row carries the composer's own glyph (`1. Review hooks` selected
    over `  2. Trust all and continue`), and a human drafting a list types exactly the same rows —
    one, or SEVERAL (`1. foo` / `2. bar`). Neither the number nor the count can decide it; the
    FRAME can (`composer_below`): a menu replaces the composer, so the composer's status footer is
    absent under it, while a draft sits right above that footer.

    Two cheap nets stay in front of the frame, both about transcription rather than menus: the run
    must be CONSECUTIVELY numbered (a reply quoting `2.` above the composer is not a menu), and it
    must be 2+ rows (a lone numbered row is the likeliest single-line draft).
    """
    if not eng.picker_list:
        return False
    if not _OPTION_ROW.match(rows[i]):
        return False
    lo = hi = i
    while lo > 0 and _OPTION_ROW.match(rows[lo - 1]):
        lo -= 1
    while hi + 1 < len(rows) and _OPTION_ROW.match(rows[hi + 1]):
        hi += 1
    nums = [int(m[1]) for m in (_OPTION_ROW.match(r) for r in rows[lo : hi + 1]) if m]
    if len(nums) < 2 or nums != list(range(nums[0], nums[0] + len(nums))):
        return False  # a lone row, or a quoted non-consecutive list: a draft
    return not composer_below(eng.name, rows, hi)


def _box_text(rows: list[str], eng: Engine) -> str | None:
    """The DRAFT TEXT in a boxed composer: '' empty, None when no box is on screen."""
    box = _composer_rows(rows, eng)
    return None if box is None else _not_hint(eng, _box_strip(" ".join(box)))


def input_start_col(engine_name: str | None, row: str) -> int | None:
    """The column where typed input begins on a prompt row, or None.

    DERIVED from the row, never hardcoded: the prompt prefix differs per engine
    (claude's glyph, codex's `Tip:`, agy's footer), so a fixed column would be
    right for exactly one engine and silently wrong for the rest.
    """
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    if not eng.prompt_is_input:
        return None
    end = _prompt_end(eng, row)
    if end < 0:
        return None
    return end + 1  # + the single space the TUI paints


_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")


def nondim_after_prefix(engine_name: str | None, row_esc: str) -> str | None:
    """Visible NON-DIM text after the prompt prefix on an escape-coded row.

    #15 c2, the second signal. claude paints its own suggestions DIM (SGR 2)
    and a human's typed text bright — measured on the architect's captures:
    fixture #3's suggestion is wrapped in ESC[2m, fixture #4's typed
    'asdasdas' carries no dim wrapper at all. So non-dim content after the
    prefix is POSITIVE evidence of a draft, which catches the case the cursor
    alone cannot: text typed while the cursor sits back at the input start.

    Returns None when the row cannot be read (no escapes captured, or no
    prompt prefix on it) so callers stay conservative.
    """
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    if not eng.prompt_is_input or not row_esc:
        return None
    out, dim, i = [], False, 0
    while i < len(row_esc):
        m = _SGR_RE.match(row_esc, i)
        if m:
            for part in (m.group(1) or "0").split(";"):
                if part == "2":
                    dim = True
                elif part in ("", "0", "22"):
                    dim = False
            i = m.end()
            continue
        out.append("" if dim else row_esc[i])
        i += 1
    visible = "".join(out)
    end = _prompt_end(eng, visible)
    if end < 0:
        return None  # the marker itself was dim, or this is not the prompt row
    return _box_strip(visible[end:])


def input_cursor_back(
    engine_name: str | None,
    pane_text: str | None,
    cursor: tuple[int, int] | None,
    text: str,
) -> int:
    """How many characters sit to the RIGHT of the cursor in a one-row draft, else 0.

    Used to put an arrow-edited draft's cursor back after a stash/restore. 0 whenever it cannot be
    proven (no cursor, cursor off the prompt row, a multi-row or non-ASCII draft whose columns do
    not equal its characters): the cursor then ends where retyping leaves it, as before.
    """
    if cursor is None or not text or not text.isascii():
        return 0
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    rows = (pane_text or "").splitlines()
    for i in range(len(rows) - 1, -1, -1):
        if _is_status_footer(rows[i]):
            continue
        start = input_start_col(engine_name, rows[i])
        if start is None or _picker(rows, i, eng):
            continue
        if cursor[1] != i or _box_strip(" ".join(_continuation_rows(rows, i, eng))):
            return 0
        back = start + len(text) - cursor[0]
        return back if 0 < back <= len(text) else 0
    return 0


def input_is_empty(  # noqa: PLR0911 one verdict per read: box, cursor row, dim, text, undecidable
    engine_name: str | None,
    pane_text: str | None,
    cursor: tuple[int, int] | None,
    pane_esc: str | None = None,
) -> bool | None:
    """Is the input line EMPTY? True/False, or None when it cannot be decided.

    #15, THE runtime discriminator. Measured on real claude: typed input renders
    BRIGHT with the cursor AFTER it (cursor_x = start + len(text)), while the
    engine's own contextual hint renders DIM with the cursor still at the input
    start — and a field sweep found 18 of 55 live panes painting such a hint,
    every one with the cursor at the start. Dimness cannot decide it (a real
    draft measured dim too, on the same escape code), and the hints are
    generated per session, so no literal list can enumerate them. The CURSOR
    can, structurally and without a fixture to maintain.

    None = undecidable (no cursor data, or no prompt row to anchor it) and the
    caller must fall back to refusing, never to guessing.
    """
    if cursor is None or form_open(engine_name, pane_text):
        return None  # no cursor data, or a form is open: there is no input line to call empty
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    rows = (pane_text or "").splitlines()
    if eng.input_box_border:
        # COMPOSER: a boxed input has no single prompt row to anchor a cursor on, so its own rows
        # decide — content in the box is a draft, a box holding only its status line, its badges
        # and the engine's placeholder is empty, and NO box is undecidable (the caller refuses).
        text = _box_text(rows, eng)
        return None if text is None else not text
    start = None
    for i in range(len(rows) - 1, -1, -1):
        if _is_status_footer(rows[i]) or _picker(rows, i, eng):
            continue  # the status footer and a menu's option rows are not the input row
        col = input_start_col(engine_name, rows[i])
        if col is not None:
            start, row_idx = col, i
            break
    if start is None:
        return None
    if cursor[1] != row_idx:
        return None  # the cursor is not on the prompt row: nothing to conclude
    at_start = cursor[0] <= start
    # DRAFT-MERGE: content on an in-box CONTINUATION row is composer content that the prompt
    # row cannot show, so it VETOES empty — a draft parked below the prefix with the cursor
    # back at the input start is exactly what returned a false True and defeated R1 and R2
    # together. ORDER IS LOAD-BEARING: this is read only AFTER the cursor has been anchored on
    # the prompt row. Checking it earlier decides "draft present" on panes where we cannot
    # establish that the prompt row is a live input box at all, and rows below it are then
    # ordinary terminal output rather than composer content — measured: it turned the dummy
    # engine's UNDECIDABLE into a verdict and made `draft --recover` act on it (DRF-06).
    below = bool(_box_strip(" ".join(_continuation_rows(rows, row_idx, eng))))
    # DOUBLY REDUNDANT (architect correction #2): the cursor alone misses text
    # typed while the cursor sits back at the input start, so NON-DIM content is
    # an independent positive draft signal. Either signal can veto EMPTY; only
    # both agreeing (cursor at start AND nothing non-dim painted) means empty.
    rows_esc = (pane_esc or "").splitlines()
    nondim = (
        nondim_after_prefix(engine_name, rows_esc[row_idx]) if row_idx < len(rows_esc) else None
    )
    if nondim is not None:
        # three signals now: nothing below, cursor home, nothing non-dim painted
        return not below and at_start and not nondim
    if not at_start or below:
        return False  # cursor or continuation content ALONE proves a draft
    # Cursor is at the start but the dim signal is UNREADABLE (no escape
    # capture, or a row we cannot parse). With nothing painted the cursor is
    # enough; with text on the line we must NOT fall back to "cursor at home
    # means empty" — that is exactly the home-cursor draft correction #2 exists
    # to catch, and calling it empty would C-u away a human's line. Undecidable,
    # so the caller refuses.
    end = _prompt_end(eng, rows[row_idx])
    return True if not _not_hint(eng, _box_strip(rows[row_idx][end:])) else None


def _continuation_rows(rows: list[str], i: int, eng: Engine) -> list[str]:
    """The in-box CONTINUATION rows below prompt row ``i`` — ONE definition, every reader.

    DRAFT-MERGE (2026-10-30): this used to be inline in ``input_line_text`` only, so the
    TEXT reader counted continuation rows as composer content while ``input_is_empty``
    judged the prompt row ALONE. A composer whose content sat on a continuation row (an
    attachment chip, a multi-line draft) was therefore visible to one and invisible to the
    other: the sensor returned True, ``_draft_present`` cleared, and a peer's send pasted
    into the human's parked draft. Measured in production as target_state=idle on the merging
    send. Whatever the region is, both readers must take it from here.

    A blank row is invisible to the reader, not a boundary; a status footer or a row that is
    pure box-drawing ENDS the box. An engine that declares composer status rows BELOW the prompt
    (`prompt_footer_below`, codex's `← for agents · ? for shortcuts`) has that STATUS BLOCK
    between its composer and the bottom of the pane: the block itself is furniture (counting it
    made every idle pane read `input_busy`), and everything above it is the human's — a wrapped
    or a numbered multi-line draft.
    """
    out = []
    for below in rows[i + 1 :]:
        if not below.strip():
            continue
        if _is_status_footer(below) or not _box_strip(below):
            break
        out.append(below)
    return _above_status_block(out, eng)


def _above_status_block(rows: list[str], eng: Engine) -> list[str]:
    """``rows`` without the engine's composer STATUS BLOCK at its tail, if it declares one.

    COMPOSER: the block is the row carrying a `prompt_footer_below` mark plus the
    `prompt_footer_rows - 1` rows above it (the model/effort/cwd row has no fixed wording). With no
    marked row on screen the block is taken to be the last `prompt_footer_rows`, which is the
    conservative side: it can only ever DROP rows from the read, never invent content.
    """
    if not eng.prompt_footer_below:
        return rows
    cut = 0
    for k in range(len(rows) - 1, -1, -1):
        if any(m in rows[k].lower() for m in eng.prompt_footer_below):
            cut = max(0, k - (eng.prompt_footer_rows - 1))
            break
    else:
        cut = max(0, len(rows) - eng.prompt_footer_rows)
    return rows[:cut]


_CODEX_QUEUED_ROW = re.compile(r"^\s+\u21b3\s+(\S.*)$")  # "  ↳ [from x] text" in the pending block


def codex_queued_rows(pane_text: str | None) -> list[str]:
    """The first row of every message in codex's pending-submission block, whitespace-squashed.

    While codex is mid-turn it paints "Messages to be submitted after next tool call" and one
    indented "\u21b3 [from <agent>] ..." row per queued message (captures:
    test/fixtures/codex-busy-misread.txt). That block is what PROVES codex accepted a line
    typed into a busy pane: codex writes no queue record anywhere else a reader could poll.
    A CONSUMED message renders "\u203a [from ...]" at column 0 and is deliberately NOT read here
    (it sits in history on an idle pane too, so it proves nothing about OUR line).
    """
    rows = []
    for line in (pane_text or "").splitlines():
        m = _CODEX_QUEUED_ROW.match(line)
        if m:
            rows.append(" ".join(m.group(1).split()).rstrip("\u2026").rstrip())
    return rows


def codex_holds(pane_text: str | None, payload: str, before: tuple[str, ...] = ()) -> bool:
    """Say whether codex's pending block holds OUR payload.

    A hit is a queued row that is a prefix of the squashed payload (the row is the payload's
    first wrapped chunk). 12+ characters, or the whole payload, keeps a stray short row from
    matching. `before` = the rows already pending when we started typing: an older message that
    shares our first pane-width of text (a resend) must not vouch for a line never typed, so
    only MORE matching rows than `before` held counts as ours.
    """
    flat = " ".join(payload.split())

    def matches(rows: Iterable[str]) -> int:
        return sum(1 for r in rows if r and flat.startswith(r) and (len(r) >= 12 or r == flat))

    return matches(codex_queued_rows(pane_text)) > matches(before)


# A dialog / menu (AskUserQuestion, pickers, permission lists) is never a draft. Its footer
# ("↑/↓ to navigate · Enter to select · Esc to cancel") and numbered "<cursor> 1." options sit right
# below a prompt-glyph row, so the input reader took them for what the human had typed (cct-master:
# 67 bytes of menu footer stashed as a "draft" held every inbound send for 10 h).
# ANYWHERE in the row, on purpose: a narrow pane wraps or cuts the footer, and for a menu without
# numbers it is the only sign (#1503 review). A quote of it is told apart by `live_composer`.
_DIALOG_FOOTER = re.compile(
    r"(?:↑/↓|↑↓) to navigate|↑↓/jk navigate|enter to (?:select|continue|confirm)\b.*esc to cancel",
    re.IGNORECASE,
)
_CURSOR = "\u276f"  # the option cursor of claude's menus
_DIALOG_OPTION = re.compile(r"^\W*\d+\.\s")
# AskUserQuestion's text-entry state (the free "Other" row is focused and being typed in) paints NO
# cursor glyph and a footer that is not the navigate one, so neither net above sees it and the pane
# read as an idle prompt: an inbound send was typed into the row and Enter submitted it as the
# answer (P0, 2026-12-15). What stays constant: the numbered rows, claude's fixed "Chat about this"
# row, and an "Esc to cancel" footer.
_FORM_ROW = re.compile(r"^\W*\d+\.\s+(?:chat about this|type something|submit\s*$)", re.IGNORECASE)
_READY_PROMPT = re.compile(r"^[\s│┃|]*\u276f(?:\s*[│┃|]?\s*$|\s+(?!\d+\.)\S)")
_CANCEL_FOOTER = re.compile(r"\besc(?:ape)? to cancel\b", re.IGNORECASE)


def _dialog_chrome(rows: list[str], engine_name: str | None = None) -> bool:
    """Does the pane tail show a dialog footer, or numbered options with a cursor on one?

    Never while the engine's own input box is the bottom of the screen (`live_composer`): a list the
    human sent, or a menu footer a reply quotes, is history above it (sweep B3).
    """
    if live_composer(engine_name, rows) is not None:
        return False
    tail = rows[-20:]
    if any(_DIALOG_FOOTER.search(r) for r in tail):
        return True
    options = [r for r in tail if _DIALOG_OPTION.match(_box_strip(r).lstrip(_CURSOR + " "))]
    if len(options) >= 2 and any(_box_strip(r).startswith(_CURSOR) for r in options):
        return True
    # no cursor glyph (a focused free-text row): the fixed rows or the cancel footer still show it
    # -- unless the engine's own input row sits BELOW them, which means the form was answered
    if len(options) < 2:
        return False
    last = max(i for i, r in enumerate(tail) if r in options)
    if any(_READY_PROMPT.match(r) for r in tail[last + 1 :]):
        return False
    # "esc to cancel" is the BUSY row of gemini, qwen and agy, so it proves no form there (sweep B7:
    # a turn with a numbered list on screen held every send). Their dialogs have their own marks.
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    cancels = not _CANCEL_FOOTER.search(eng.busy_marker)
    return any(
        _FORM_ROW.match(_box_strip(r).lstrip(_CURSOR + " "))
        or (cancels and _CANCEL_FOOTER.search(r))
        for r in tail
    )


def form_open(engine_name: str | None, pane_text: str | None) -> str:
    """The kind of the input FORM / dialog open on this pane ('' when none): a question is open.

    A form is not a draft AND not an input box: nothing may be typed into it. Uses the shared
    detector (`prompts.detect`, the catalog) plus the dialog chrome as a second net; where the
    two disagree the answer is "open", because an unsure caller must hold, never type.
    """
    from . import prompts

    det = prompts.detect(engine_name or "claude", pane_text or "")
    if det is not None:
        return det.form or det.kind
    rows = [row for row in (pane_text or "").splitlines() if row.strip()]
    return "dialog" if _dialog_chrome(rows, engine_name) else ""


def input_line_text(engine_name: str | None, pane_text: str | None) -> str | None:
    """Visible input-line content (DLG/HTY), or None when none is readable.

    The text after the prompt glyph on the newest prompt row plus any in-box
    continuation rows below it, box chars stripped and whitespace collapsed.
    None = no visible prompt row to read (engine busy/booting, or the engine's
    ready marker is a status hint, not an input row) — callers must distinguish
    'empty input line' ('') from 'cannot see one' (None).
    """
    eng = ENGINES.get(engine_name or "") or ENGINES["claude"]
    if not eng.prompt_is_input:
        return None
    rows = [row for row in (pane_text or "").splitlines() if row.strip()]
    if _dialog_chrome(rows, engine_name):
        return None  # a menu is on screen: there is no input line to read
    if eng.input_box_border:  # COMPOSER: the box's own rows are the draft region
        return _box_text(rows, eng)
    for i in range(len(rows) - 1, -1, -1):
        ln = rows[i]
        if _is_status_footer(ln):
            continue
        if _prompt_end(eng, ln) >= 0 and not _picker(rows, i, eng):
            parts = [ln[_prompt_end(eng, ln) :], *_continuation_rows(rows, i, eng)]
            return _not_hint(eng, _box_strip(" ".join(parts)))
    return None
