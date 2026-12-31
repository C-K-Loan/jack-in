"""srv.config: the dash's env-derived paths and switches, and the live-state phrase table (dash refactor slice S1).

Moved verbatim out of app.py; app.py re-exports every name. Read once at import: a reload of app drops srv.* first, so the env is re-read.
"""

import glob
import os
import re

HOME = os.path.expanduser("~")


def _profile_get(env, home: str, key: str) -> str:
    """`key` from `env`, else the last `KEY=VALUE` line of the cct profile (`CCT_PROFILE`, else `<home>/.cct/config`): cct's own precedence (env wins)."""
    v = (env.get(key) or "").strip()
    if v:
        return v
    try:
        with open(env.get("CCT_PROFILE") or os.path.join(home, ".cct", "config"), encoding="utf-8") as fh:
            for ln in fh:
                m = re.match(rf"\s*(?:export\s+)?{re.escape(key)}=(.*)$", ln)
                if m:
                    v = m.group(1).strip().strip("\"'")
    except OSError:
        # silence is right: no profile file means the default
        pass
    return v


def resolve_map_dir(env=None, home: str | None = None) -> str:
    """The session-mapping dir, resolved EXACTLY as cct/config.py does: `CCT_MAP_DIR`, else `<CCT_DIR>/sessions`, else `~/.cct/sessions`, each from the environment or the
    cct profile, with `$VAR` and a leading `~` expanded. The dash imports nothing from cct, so this is the one copy on the dash side; `cct doctor` loads it by path to
    check that the two agree."""
    env = os.environ if env is None else env
    home = home or env.get("HOME") or os.path.expanduser("~")
    return _profile_dir(env, home, "CCT_MAP_DIR", os.path.join(_cct_dir(env, home), "sessions"))


def _profile_dir(env, home: str, key: str, default: str) -> str:
    """The directory `key` names (environment, else the profile), with `$VAR` and a leading `~` expanded; unset = `default`."""
    v = _profile_get(env, home, key)
    if not v:
        return default
    v = os.path.expandvars(v)
    return os.path.expanduser(v) if v.startswith("~") else v


def _cct_dir(env, home: str) -> str:
    return _profile_dir(env, home, "CCT_DIR", os.path.join(home, ".cct"))


def resolve_status_dirs(env=None, home: str | None = None) -> list[str]:
    """Where agent status records are read from. `CCT_DASH_STATUS_DIR` set: that one only. Else the directory cct writes to
    (`CCT_STATUS_DIR`, else `<CCT_DIR>/status`, as cct/config.py resolves it), then `~/.claude/agent-status`, where older
    writers still put theirs; the newest record of an agent wins."""
    env = os.environ if env is None else env
    home = home or env.get("HOME") or os.path.expanduser("~")
    if env.get("CCT_DASH_STATUS_DIR"):
        return [env["CCT_DASH_STATUS_DIR"]]
    written = _profile_dir(env, home, "CCT_STATUS_DIR", os.path.join(_cct_dir(env, home), "status"))
    old = os.path.join(home, ".claude", "agent-status")
    return [written] if os.path.realpath(written) == os.path.realpath(old) else [written, old]


MAP_DIR = resolve_map_dir()
# What the dashboard and its messages call the person at the keyboard: CCT_HUMAN_NAME (env, else the profile). Empty = the neutral wording ("needs you" in the page, "the human" in a message to an agent).
HUMAN_NAME = _profile_get(os.environ, HOME, "CCT_HUMAN_NAME").strip()


def human_ref(cap: bool = False) -> str:
    """The human, third person, for a message sent to an agent: the configured name, else "the human" ("The human" at the start of a sentence)."""
    return HUMAN_NAME or ("The human" if cap else "the human")


HOMES = [
    f"{HOME}/.claude",
    *sorted(glob.glob(f"{HOME}/.claude-*")),
]  # every account home (cct TRL); transcript_index realpath-dedupes symlinked trees
PORT = int(os.environ.get("CCT_DASH_PORT", "8765"))
# The REAL dashboard (send queue + voice notes, nudges, fleet-report snapshots) vs a test instance. ONE explicit switch: CCT_DASH_PRODUCTION=1 in the prod unit turns it on, =0 turns it off whatever the port.
# Unset keeps the old rule (port 8765 = the real one) so an existing unit keeps working; a unit on another port (host-b: 8765 is another service) sets it and the per-feature overrides are no longer needed.
PRODUCTION = os.environ["CCT_DASH_PRODUCTION"] == "1" if os.environ.get("CCT_DASH_PRODUCTION") in ("0", "1") else PORT == 8765

# ---------------------------------------------------------------------------
# LIVE STATE PHRASE TABLE: the ONE place to extend. Unknown phrases fall to "unknown".
# Mirrors cct's own markers (engines.py busy_marker / ready_marker / _DIALOG_MARKERS) without importing cct.
# All matching is case-insensitive, PER ROW, walking from the bottom of the pane (so prose about a
# state higher up in the conversation cannot trip it).
#   ready   substrings of the idle/prompt row;  prompt = the input glyph (text after it is the input line)
#   busy    substrings meaning "working";       dialog = blocked on a question
#   footer  rows that are status bars, never input;  queue = dim placeholder text that is not a draft
#   busy_above  codex draws its "Working ... esc to interrupt" row just ABOVE the prompt row: a busy marker
#               within this many non-empty rows above the prompt means working, not input
# ---------------------------------------------------------------------------
PHRASES = {
    "claude": {
        "prompt": "❯",
        "ready": ["❯"],
        "busy": ["esc to interrupt"],
        "busy_above": 0,
        "dialog": ["1. yes", "enter to confirm"],
        "footer": ["⏵⏵", "bypass permissions"],
        "queue": ["press up to edit queued messages"],
    },
    "codex": {
        "prompt": "›",
        "ready": ["›"],
        "busy": ["esc to interrupt"],
        "busy_above": 2,
        "dialog": [
            "press enter to continue",
            "do you trust the contents",
            "hooks need review",
            "update available",
            "trust all and continue",
            "continue without trusting",
            # codex 0.179 captures (test/fixtures/codex_live): the reworded folder-trust choice, the /model picker's footer
            "trust and continue",
            "enter select · esc back",
            "1. yes",
            "enter to confirm",
        ],
        # the plan-mode question's footer ENDS in the busy phrase, and wraps on a narrow pane (cct engines.dialog_footer)
        "dialog_footer": ["enter to submit answer", "enter to submit all"],
        # the two status rows codex paints UNDER the composer ('<model> <effort> . <cwd>', 'for agents . ? for
        # shortcuts'): furniture, never a wrapped draft (cct engines.prompt_footer_below / prompt_footer_rows)
        "footer": ["for shortcuts", "for agents"],
        "footer_rows": 2,  # how many rows that status block takes (cct engines.prompt_footer_rows)
        # the live turn row ('◦ Working (39m 39s • esc to interrupt)'), column 0 only; absent = claude's SPINNER
        "spinner": r"^[•◦] .{0,80}?\([^)]*esc to interrupt\).*",
        # the model-call retry rows (cct engines.retry_row)
        "retry": r"^[•◦⚠■]?\s*(?:reconnecting(?:…|\.\.\.)|stream disconnected\b.*\bretrying)",
        "queue": [],
        # the placeholder the IDLE composer paints (cct engines.input_hint): text that IS this is the
        # engine's own, never a human draft. FULLMATCH, so a draft that begins with it stays a draft.
        "hint": ["ask codex to do anything"],
    },
    "agy": {
        "prompt": "",
        "ready": ["? for shortcuts"],
        "busy": ["esc to cancel", "generating..."],
        "busy_above": 0,
        "dialog": ["enter to confirm", "1. yes", "do you trust the contents of this project?"],
        "footer": [],
        "queue": [],
    },
    # gemini (Gemini CLI 0.70.0, captures in tests/fixtures/gemini-*.txt): the empty composer shows a placeholder; the turn row
    # ' ⠋ ... (esc to cancel, 7s)' sits 3 non-empty rows ABOVE it; the first-run sign-in chooser has no composer at all.
    "gemini": {
        "prompt": "",
        "ready": ["type your message or @path/to/file"],
        "busy": ["esc to cancel"],
        "busy_above": 5,
        "dialog": ["enter to confirm", "1. yes", "(use enter to select)", "allow execution of"],
        "footer": ["workspace (/directory)"],  # the status header under the composer: never a wrapped draft
        "queue": [],
    },
    # pi (pi 1.6.0, captures in tests/fixtures/pi-*.txt): no prompt glyph. The footer's context meter ('0.0%/128k (auto)') is the
    # bottom row idle and busy; a running turn turns the editor's top rule into '── ⠧ Working ───' a few rows above it.
    "pi": {
        "prompt": "",
        "ready": ["%/"],
        "busy": [f"── {frame} " for frame in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"],
        "busy_above": 6,
        "dialog": ["enter to confirm", "1. yes"],
        "footer": [],
        "queue": [],
    },
    # qwen (Qwen Code 0.28.4, captures in tests/fixtures/qwen-*.txt): a Gemini CLI fork. Placeholder composer; the turn row
    # '  ⠏ ... (6s · ↓ 1 tokens · esc to cancel)' sits above the composer's top rule (the 6th non-empty row from the bottom); the
    # two status rows under the composer ('➜ ws · model', 'Auto mode (shift + tab to cycle)') are never a wrapped draft.
    "qwen": {
        "prompt": "",
        "ready": ["type your message or @path/to/file"],
        "busy": ["esc to cancel"],
        "busy_above": 5,
        "dialog": ["enter to confirm", "1. yes", "allow once"],
        "footer": ["(shift + tab to cycle)", "➜ "],
        "queue": [],
    },
    # crush (Crush 0.102.0, captures in tests/fixtures/crush-*.txt): the composer placeholder follows the state ('> Ready?' fresh,
    # '> Ready!' after a turn, '> Prrr...' while busy); the footer under it carries 'esc cancel' only while a turn runs. The sidebar
    # shares rows with the chat column, so only these two markers are used.
    "crush": {
        "prompt": "",
        "ready": ["> ready"],
        "busy": ["esc cancel"],
        "busy_above": 0,
        "dialog": ["enter to confirm", "1. yes"],
        "dialog_any": ["permission required"],  # the modal keeps the busy footer on the bottom row: look at the WHOLE pane first
        "footer": [":::"],  # the two bar rows under the composer: never a wrapped draft
        "queue": [],
    },
    # goose (goose 1.60.2, captures in tests/fixtures/goose-*.txt): the composer is '> Enter to send . Ctrl+J newline' (a placeholder);
    # the spinner row '(Ctrl+C to interrupt)' sits 1 row above the bottom and exists only until the first token. While the reply
    # STREAMS the pane has no marker and no composer: the dashboard cannot tell that from a dialog (no activity clock here), cct can.
    "goose": {
        "prompt": "",
        "ready": ["enter to send"],
        "busy": ["(ctrl+c to interrupt)"],
        "busy_above": 0,
        "dialog": ["enter to confirm", "1. yes", "share anonymous usage data", "would like to call the above tool, do you allow"],
        "footer": [],
        "queue": [],
    },
    # aider (aider 0.86.2, captures in tests/fixtures/aider-*.txt): a line REPL, the idle row is a bare '>' between two rules. 'Waiting for
    # <model>' (a bouncing block) exists only until the first token; the streamed reply has no marker and the echoed '> prompt' row stays
    # above it (the dashboard has no activity clock, so a stream reads as a draft here; cct's own state does not). A (Y)es/(N)o question
    # has no '>' row at all.
    "aider": {
        "prompt": ">",
        "ready": [">"],
        "busy": ["waiting for"],
        "busy_above": 0,
        "dialog": ["enter to confirm", "1. yes", "(y)es/(n)o"],
        "footer": [],
        "queue": [],
    },
    # vibe (Mistral Vibe 3.2.3, test/fixtures/vibe-*.txt): a bare '>' row at column 0 between two rules; the turn row above it carries
    # 'Esc/Ctrl+C to interrupt'; the permission dialog replaces the composer ('Enter select  Esc reject').
    "vibe": {
        "prompt": ">",
        "ready": [">"],
        "busy": ["esc/ctrl+c to interrupt", "running command"],
        "busy_above": 3,
        "dialog": ["enter select  esc reject", "1. allow once"],
        "footer": [],
        "queue": [],
    },
    # opencode 1.19.6: mirrors cct's engines.py "opencode" entry (ready_marker / busy_marker / busy_extra / dialog_marks) and
    # prompts.oc_modal; tests/test_state_parity.py runs every pane fixture through both classifiers, so a drift fails the gate.
    # '• OpenCode' is the VERSION BADGE of the footer (always painted), never a busy marker: the turn row is '⬝⬝■■ esc interrupt'.
    "opencode": {
        "prompt": "",
        # the composer's bottom border is a ready row too: a long working folder wraps the footer over two rows and
        # "ctrl+p commands" is then on neither (a busy row sits BELOW the border, so it is still met first)
        "ready": ["ctrl+p commands", "\u2579\u2580"],
        "busy": ["esc interrupt", "esc again to interrupt"],
        "busy_above": 0,
        "dialog": ["enter to confirm", "1. yes"],
        # the modal/form leaves the footer's ready row on screen (the input box is hidden or stays drawn behind an overlay):
        # look at the WHOLE pane first. Matched on whitespace-collapsed rows, like cct's dialog_marks.
        "dialog_any": [
            "permission required",
            "allow once allow always reject",
            "until opencode is restarted",
            "tell opencode what to do differently",
            "enter submit esc dismiss",
            "enter toggle esc dismiss",
            "enter confirm esc dismiss",
        ],
        "footer": [],
        "queue": [],
        # the empty composer's placeholder (cct engines.input_hint), fullmatch like cct
        "hint": [r'ask anything\u2026\s*".*"'],
        # the composer BOX: bar rows directly above its bottom border, whose LAST row is the mode/model
        # status line; a draft is left-aligned within `pad` columns of the bar (cct engines._composer_rows)
        "box": {"border": "\u2579\u2580", "pad": 6},
        # the turn row, cut at 'interrupt' so the footer chrome to its right stays out of the strip
        "spinner": r"^\s*[⬝■]{4,}\s+.*?esc (?:again to )?interrupt",
        "retry": r"\[retrying (?:in [\dhms ]+ )?attempt #\d+\]",
    },
}
# error phrases (any engine), checked on the last 8 non-empty rows: (label, phrase). KNOWN LIMIT: like cct's own
# classify, prose that quotes one of these phrases inside the last 8 rows reads as an error; the matched row is
# shown in the badge tooltip so a false positive is visible, never silent.
ERRORS = [
    ("needs login", "please run /login"),
    ("needs login", "invalid authentication credentials"),
    ("org disabled", "organization has disabled"),
    ("usage capped", "usage limit reached"),
    ("usage capped", "approaching usage limit"),
    ("rate limited", "rate limited"),
    ("rate limited", "temporarily limiting requests"),
    ("api error", "api error"),
]
