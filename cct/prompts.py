"""Prompt detection for stuck agent panes: the catalog + the generic net (`cct prompts`).

An agent that asks a question (a tool permission, a trust dialog, a shell ``[y/n]``) sits still
until somebody answers it. This module finds those panes and reads WHAT they ask, so a human can
answer from the dash instead of ssh-ing in. It only ever LOOKS: `detect` is pure (screen text in,
description out), and the one place that presses keys is `cct answer` (cct/answer.py).

Two layers, never mixed up:

* KNOWN dialogs, `CATALOG`: each entry names the engine, a kind id, and the phrases that identify
  it. The newest (bottom-most) matching row wins, and a dialog above a later prompt row is
  dismissed history, never reported. The same phrases the classifier's ladder uses are NOT
  duplicated here for blocking; this table is the richer catalog that says which dialog it is and
  how to read its options.
* GENERIC: no catalogued shape, but nothing is running (no network, no work), the pane has been
  quiet for `GENERIC_QUIET_S`, and the tail is not the engine's ready prompt. Kind "unknown". It
  never fires on a ready prompt (with or without a draft), compaction, a running tool (work or
  net proven), or a booting pane (no text), and it never GUESSES: a probe that could not answer
  (None) means no report. Every unknown tail is copied to the corpus so it can be catalogued.

Two kinds are SECRET (password, passphrase, sudo, OTP, the OAuth login code): they are reported so
the human knows, but `cct answer` refuses text for them. Secrets never travel through a web UI.
"""

# ruff: noqa: RUF001, RUF003  (the engines' own selection glyphs are the data here)
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from . import engines

__all__ = [
    "CATALOG",
    "FORMS",
    "SUBMIT",
    "Detected",
    "detect",
    "free_row",
    "maybe_unknown",
    "model_switch_target",
    "opencode_detect",
    "screen_hash",
    "screen_rows",
    "tail_rows",
    "vibe_detect",
]

TAIL_ROWS = 30  # screen rows shown to the human (last N non-blank rows)
COMPOSER_ROWS = 200  # rows searched for the input box: a tall draft starts far above the tail
OPTION_GAP = 2  # description/separator rows tolerated between two option rows
OPTION_NEAR = 12  # an option block must lie within this many rows of the dialog's question row
GENERIC_QUIET_S = 20.0  # the pane unchanged this long, with nothing running, is waiting on input
BOTTOM_QUIET_S = 5.0  # a secret / yes-no prompt row on the last line: shorter, it is unambiguous
READY_WINDOW = 6  # the engine's ready prompt counts as "at the bottom" within this many rows

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x1b[=>]")
_UNBOX = re.compile(r"^\s*│ ?|\s*│\s*$")
_BOXED_ROW = re.compile(r"^\s*│.*│\s*$")  # a boxed dialog row: the border sits at BOTH edges
_INLINE_OPTS = re.compile(r"^(?P<a>\s*\d{1,2}[.)]\s+\S.*?)\s{2,}(?P<b>\d{1,2}[.)]\s+\S.*)$")
_NUM = re.compile(r"^\s*(?P<cur>[❯›>])?\s*(?P<n>\d{1,2})[.)]\s+(?P<rest>\S.*?)\s*$")
_BOXED = re.compile(r"^\s*(?P<cur>[❯›>])?\s*(?P<box>\[[ xX✔✓]\]|[☐☑☒])\s+(?P<rest>\S.*?)\s*$")
_BOX_IN_LABEL = re.compile(r"^(?P<box>\[[ xX✔✓]\]|[☐☑☒])\s*(?P<rest>.*)$")
_CHECKED = set("xX✔✓☑☒")
# an option row ("1. Yes", "[ ] Auth") is not a prompt row; a line that merely starts with a digit
# or a bracket is: cct types "[from <sender>] ...", a paste shows "[Pasted text #1 ...]" (sweep B1)
_PROMPT_ROW = re.compile(r"^\s*[❯›](?:\s*$|\s+(?!\d{1,2}[.)]|\[[ xX✔✓]\]|[☐☑☒])\S)")
_YES_NO = re.compile(
    r"(\[y/n\]|\(y/n\)|\[yes/no\]|\(yes/no\)|\[y/n/[a-z?]+\]|\(y/n/[a-z?]+\))\s*[?:]?\s*$",
    re.IGNORECASE,
)
_SECRET = re.compile(
    r"(password|passphrase|passcode|verification code|one-time|otp|\[sudo\]|\bpin\b|"
    r"token|secret)[^\n]{0,60}[:?>]\s*$",
    re.IGNORECASE,
)
_FREE_TEXT_LABEL = re.compile(
    r"^(type something|other\b|tell (claude|codex)|no, and tell|no, tell|chat about)", re.IGNORECASE
)
SUBMIT = re.compile(r"^submit\b", re.IGNORECASE)
_SUBMIT_ROW = re.compile(
    r"^\s*(?P<cur>[❯›>])?\s*Submit(?: answers)?\s*$"
)  # multi-select's last row


@dataclass(frozen=True)
class Entry:
    """One catalogued dialog: who shows it, what it is called, how to recognise it."""

    engine: str | None  # None: any engine
    kind: str
    needles: tuple[str, ...]  # lowercase; the bottom-most row holding any of them is the anchor
    need_options: bool = False  # only a dialog when a numbered/boxed option list is on screen
    list_below: bool = False  # the options are plain list rows: a `❯ title` row is NOT a prompt
    secret: bool = False  # never answered with text
    digit_keys: bool = False  # each option's own digit key answers it (vibe), no arrow navigation
    fallback: bool = False  # only when no other entry matches (its footer sits LOWER than the rest)


# Ordered; on a tie in position the earlier entry wins. A fixture per entry in test/test_prm.py.
# claude (verified shapes: trust; the rest follow claude's documented dialog wording).
CATALOG: tuple[Entry, ...] = (
    Entry(
        "claude",
        "login-code",
        ("paste code here", "enter the code", "authorization code"),
        secret=True,
    ),
    Entry(
        None,
        "login",
        ("select login method", "sign in with chatgpt", "provide your own api key"),
        need_options=True,
    ),
    # vibe's first-start dialog (measured on 3.2.3): "Trust this folder?" over the cwd, then ONE row
    # "1. Trust folder    2. Don't trust". Before the generic entry so the vibe shape wins the tie.
    Entry("vibe", "trust", ("trust this folder?",), need_options=True, digit_keys=True),
    Entry(
        None,
        "trust",
        ("trust this folder", "do you trust the contents", "is this a project you created"),
    ),
    Entry("claude", "bypass-warning", ("bypass permissions mode",), need_options=True),
    Entry(
        "claude",
        "plan-approval",
        ("would you like to proceed", "ready to code", "here is claude's plan"),
    ),
    Entry(
        "claude",
        "mcp-approval",
        ("new mcp server", "use this and all future mcp servers", "mcp servers found in"),
    ),
    Entry(
        "claude",
        "usage-limit",
        ("stop and wait for limit to reset", "upgrade your plan", "you've hit your limit"),
        need_options=True,
    ),
    Entry(
        "claude",
        "model-picker",
        ("select model", "switch between claude models"),
        need_options=True,
    ),
    Entry(
        "claude",
        "resume-picker",
        ("resume session", "select a conversation to resume", "resume a conversation"),
        list_below=True,
    ),
    Entry(
        "claude",
        "question",
        ("enter to select", "↑/↓ to navigate", "space to select", "chat about this"),
        need_options=True,
    ),
    Entry("claude", "permission", ("do you want to ", "allow claude to", "do you want me to")),
    # vibe's ask_user_question form (measured on 3.2.3): numbered options, the last one "Type your
    # answer...", footer "Esc cancel" (its permission dialog says "Esc reject": see vibe_detect)
    Entry("vibe", "question", ("enter select  esc cancel",), need_options=True),
    # the first words only: a narrow pane wraps the question, and Enter on it runs the command
    Entry("codex", "exec-approval", ("would you like to run the", "allow command?")),
    Entry(
        "codex",
        "patch-approval",
        ("would you like to make the", "allow these changes"),
    ),
    Entry("codex", "hooks", ("hooks need review",)),
    Entry(
        "codex", "rate-limit", ("approaching rate limits", "rate limit reached"), need_options=True
    ),
    Entry(None, "update", ("update available", "new version available"), need_options=True),
    Entry(
        None, "continue", ("press enter to continue", "press any key to continue"), fallback=True
    ),
)


@dataclass
class Detected:
    """What a pane is asking: the prompt's identity, its readable options, and its screen hash."""

    kind: str
    tail: str
    options: list[dict[str, Any]] = field(default_factory=list)
    multi: bool = False
    free_text: bool = False
    secret: bool = False
    screen_hash: str = ""
    form: str = ""  # the FORM catalog name (FORMS), "" for a non-dialog kind (yes-no, unknown...)
    question: str = ""  # the question text above the options (no chrome, no tab row)
    tabs: list[str] = field(default_factory=list)  # a multi-tab form's tab titles, Submit last
    tab: str | None = None  # the tab on show (reverse video); None on a plain capture
    keys: str = ""  # how to answer, in words: what `cct answer` presses
    callback: str = ""  # vibe: the journal's id of this open approval ("" = read off the screen)
    axis: str = ""  # "h": the choices sit in ONE row, Left/Right (wrapping) move between them

    def as_dict(self) -> dict[str, Any]:
        """The JSON shape `cct prompts --json` rows carry (host/name/engine/since added later)."""
        extra = {"callback": self.callback} if self.callback else {}
        return {
            **extra,
            "kind": self.kind,
            "tail": self.tail,
            "options": self.options,
            "multi": self.multi,
            "free_text": self.free_text,
            "secret": self.secret,
            "screen_hash": self.screen_hash,
            "form": self.form,
            "question": self.question,
            "tabs": self.tabs,
            "tab": self.tab,
            "keys": self.keys,
        }


_OC_HEAD = "permission required"
_OC_TAIL = re.compile(r"\s{2,}(?:ctrl\+|⇆|enter\b|esc\b).*$", re.IGNORECASE)
_OC_GAP = re.compile(r"\s{3,}")
_OC_SGR = re.compile(r"\x1b\[([0-9;]*)m|([^\x1b]+)")
OC_SUMMARY_MAX = 400


def _oc_strip(row: str) -> str:
    """One opencode row without its left bar (┃) and padding."""
    return _OC_TAIL.sub("", row.strip().lstrip("┃").strip())


def _oc_choices(rows: list[str], head: int) -> tuple[int, list[str]] | None:
    """(row, labels) of the choices row below the header.

    The row of 3+-space separated labels (`_oc_strip` already cut the footer chrome).
    """
    for i in range(len(rows) - 1, head, -1):
        labels = [t for t in _OC_GAP.split(_oc_strip(rows[i])) if t]  # the footer is already cut
        if len(labels) >= 2 and labels[0].lower().startswith("allow"):
            return i, labels
    return None


def _sgr_bg(params: str, bg: str | None) -> str | None:
    """The background colour in force after one SGR sequence (None = the default)."""
    codes = params.split(";") if params else ["0"]
    i = 0
    while i < len(codes):
        c = codes[i]
        ext = 2 if codes[i + 1 : i + 2] == ["5"] else 4  # 38/48;5;N or 38/48;2;R;G;B
        if c in ("0", "49", ""):
            bg = None
        elif c == "48":
            bg = ";".join(codes[i : i + ext + 1])
            i += ext
        elif c == "38":
            i += ext
        elif c.isdigit() and (40 <= int(c) <= 47 or 100 <= int(c) <= 107):
            bg = c
        i += 1
    return bg


def _oc_selected(esc: str | None, labels: list[str]) -> int | None:
    """Index of the highlighted choice, read off the SGR background: the odd one out.

    The selected label is painted on its own background colour, the others share the row's. With
    two labels (Confirm/Cancel) "odd" is measured against the row's base background, the one of its
    longest unlabelled stretch. None when the capture carries no colour or no single label stands
    out (never guessed).
    """
    for line in (esc or "").splitlines():
        if not all(lb in line for lb in labels):
            continue
        bg: str | None = None
        seen: dict[str, str | None] = {}
        fill: dict[str | None, int] = {}
        for m in _OC_SGR.finditer(line):
            if m[1] is not None:
                bg = _sgr_bg(m[1], bg)
            else:
                seen.update({lb: bg for lb in labels if lb in m[2]})
                if not any(lb in m[2] for lb in labels):
                    fill[bg] = fill.get(bg, 0) + len(m[2])
        vals = [seen.get(lb) for lb in labels]
        if len(labels) == 2 and fill:
            base = max(fill, key=lambda k: fill[k])
            off = [i for i, v in enumerate(vals) if v != base]
            if len(off) == 1:
                return off[0]
            continue
        odd = [i for i, v in enumerate(vals) if vals.count(v) == 1]
        if len(odd) == 1 and len(labels) >= 3:
            return odd[0]
    return None


def _oc_permission(rows: list[str], esc: str | None) -> Detected | None:
    """An opencode permission modal ("△ Permission required" + `Allow once  Allow always  Reject`).

    The summary is the tool title and its path/command with the TUI chrome stripped; the choices
    are options 1..N in screen order, `axis` "h" (Left/Right wrap round them, measured on 1.19.6).
    A dialog whose choices row is not the known shape still gets the clean summary and no
    options: the human answers it in the terminal, never from raw TUI text.
    """
    head = next((i for i in range(len(rows) - 1, -1, -1) if _OC_HEAD in rows[i].lower()), None)
    if head is None:
        return None
    body = [_oc_strip(r) for r in rows[head + 1 :]]
    got = _oc_choices(rows, head)
    summary = [b for b in (body[: got[0] - head - 1] if got else body) if b]
    if summary and summary[0].startswith("#"):
        summary[0] = summary[0].lstrip("# ").strip() + ":"
    question = "\n".join(summary)[:OC_SUMMARY_MAX]
    opts: list[dict[str, Any]] = []
    sel = None
    if got:
        sel = _oc_selected(esc, got[1])
        opts = [{"n": n, "label": lb, "selected": n - 1 == sel} for n, lb in enumerate(got[1], 1)]
    tail = [*summary, "  ".join(got[1])] if got else summary
    return Detected(
        kind="permission",
        tail="\n".join(tail),
        options=opts,
        screen_hash=screen_hash(rows),
        form="permission" if opts else "",
        question=question,
        keys=OC_KEYS if opts else "",
        axis="h" if opts else "",
    )


_OC_FOOT = re.compile(
    r"^(?:⇆ tab\s+)?(?:↑↓ select\s+)?enter (?:submit|toggle|confirm)\s+esc dismiss$", re.IGNORECASE
)
_OC_OPT = re.compile(r"^(\d+)\.\s+(?:(\[[✓ ]\])\s+)?(.*?)(?:\s+✓)?$")
_OC_FREE = "type your own answer"
_OC_BOX = ("╹▀", "ctrl+p commands", "tab agents")
OC_HELD_KINDS = frozenset({"opencode-form", "opencode-modal"})
OC_MULTI_KEYS = "press each wanted box's digit, then Right and Enter (--pick N [N...])"
OC_TAB_KEYS = "press the digit for the tab on show (--pick N): it moves to the next tab"
OC_REVIEW_KEYS = "Enter submits every answer (--pick 1)"
OC_REJECT_KEYS = "type the reason (--text), Enter sends the reject; Escape goes back"
OC_HOLD_KEYS = "answer it in the terminal (cct answer refuses picks and text here)"


def _oc_block(rows: list[str], head: int) -> tuple[int, list[str]]:
    """(index of the Confirm/Cancel row, the body rows between the header and it)."""
    body: list[str] = []
    for i in range(head + 1, len(rows)):
        row = _oc_strip(rows[i])
        if row.lower().startswith("confirm") and len(_OC_GAP.split(row)) >= 2:
            return i, body
        body.append(row)
    return len(rows), body


def _oc_form(rows: list[str], kind: str, form: str, question: str, **kw: Any) -> Detected:
    question = question[:OC_SUMMARY_MAX]
    labels = "  ".join(o["label"] for o in kw.get("options", []))
    kw.setdefault("keys", OC_HOLD_KEYS)
    return Detected(
        kind=kind,
        tail="\n".join(t for t in (question, labels) if t),
        screen_hash=screen_hash(rows),
        form=form,
        question=question,
        **kw,
    )


def _oc_always(rows: list[str], esc: str | None = None) -> Detected | None:
    """Stage 2 of "Allow always": `△ Always allow` + Confirm/Cancel (Confirm is pre-selected)."""
    head = next(
        (i for i in range(len(rows) - 1, -1, -1) if _oc_strip(rows[i]).lower() == "△ always allow"),
        None,
    )
    if head is None:
        return None
    end, body = _oc_block(rows, head)
    labels = [t for t in _OC_GAP.split(_oc_strip(rows[end])) if t] if end < len(rows) else []
    sel = _oc_selected(esc, labels) if len(labels) == 2 else None
    opts = [{"n": n, "label": lb, "selected": n - 1 == sel} for n, lb in enumerate(labels, 1)]
    text = "\n".join(b for b in body if b)
    form = "permission" if opts else ""
    return _oc_form(
        rows,
        "permission-always",
        form,
        f"Always allow:\n{text}",
        options=opts,
        axis="h" if opts else "",
        keys=OC_KEYS if opts else OC_HOLD_KEYS,
    )


def _oc_reject(rows: list[str]) -> Detected | None:
    """Stage 2 of a subagent "Reject": a textarea, `Tell OpenCode what to do differently`."""
    if not any(_oc_strip(r).lower() == "△ reject permission" for r in rows):
        return None
    return _oc_form(
        rows,
        "permission-reject",
        "free-text",
        "Reject permission: tell opencode what to do differently (optional)",
        free_text=True,
        keys=OC_REJECT_KEYS,
    )


def _oc_tabs(row: str) -> list[str]:
    """Tab titles of a multi-question dialog (`Colour   Size   Confirm`), else []."""
    tabs = [t for t in _OC_GAP.split(row) if t]
    return tabs if len(tabs) >= 2 and tabs[-1].lower() == "confirm" else []


def _oc_question(rows: list[str], esc: str | None = None) -> Detected | None:
    """The `question` tool: accent-bar block closed by its `enter ...  esc dismiss` footer.

    The options carry their digit as `key` (opencode's `N` picks AND submits a single question;
    `cct answer` presses it). Tabs come from the tab row, `checked` from `[✓]`, the tab on show
    from the colour capture (None when it carries none: a tab pick is then refused).
    """
    foot = next(
        (i for i in range(len(rows) - 1, -1, -1) if _OC_FOOT.match(_oc_strip_bar(rows[i]))), None
    )
    if foot is None:
        return None
    block: list[str] = []
    for r in reversed(rows[:foot]):
        if not r.strip().startswith("┃"):
            break
        block.append(_oc_strip_bar(r))
    block = [b for b in reversed(block) if b]
    tabs = _oc_tabs(block[0]) if block else []
    if tabs:
        block = block[1:]
    opts: list[dict[str, Any]] = []
    asked: list[str] = []
    for b in block:
        m = _OC_OPT.match(b)
        if m:
            opt: dict[str, Any] = {"n": int(m[1]), "label": m[3], "selected": False, "key": m[1]}
            if m[2]:
                opt["checked"] = m[2] == "[✓]"
            if m[3].lower() == _OC_FREE:
                opt["free"] = True
            opts.append(opt)
        elif not opts:
            asked.append(b)
    multi = any("checked" in o for o in opts)
    form = "multi-tab" if tabs else "multi-select" if multi else "single-select"
    question = " ".join(asked).replace(" (select all that apply)", "")
    sel = _oc_selected(esc, tabs) if tabs else None
    keys = (
        (OC_TAB_KEYS if opts else OC_REVIEW_KEYS)
        if tabs
        else OC_MULTI_KEYS
        if multi
        else DIGIT_KEYS
        if opts
        else OC_HOLD_KEYS
    )
    d = _oc_form(
        rows, "opencode-question", form, question, options=opts, multi=multi, tabs=tabs, keys=keys
    )
    d.tab = tabs[sel] if sel is not None else None
    return d


def _oc_strip_bar(row: str) -> str:
    return row.strip().lstrip("┃").strip()


def _oc_nobox(rows: list[str]) -> Detected | None:
    """The structural net: a session screen with no input box means something is waiting.

    opencode hides the input box while a permission or question is up (1.19.6,
    `visible = permissions()==0 && questions()==0`), so this holds a dialog whose wording cct
    does not know. A session screen shows an assistant `▣` row; the box shows `╹▀`, the footer
    `ctrl+p commands` or `tab agents`; a running turn shows `esc interrupt`.
    """
    if not any("▣" in r for r in rows):
        return None
    low = " ".join(rows[-12:]).lower()
    if any(m in low for m in (*_OC_BOX, "esc interrupt")):
        return None
    return _oc_form(
        rows,
        "opencode-form",
        "",
        "opencode is waiting on something cct cannot read; answer in the terminal",
    )


_OC_MODAL = re.compile(r"^(?P<title>\S.{0,58}?)\s{3,}esc$", re.IGNORECASE)
OC_ESC_KEYS = "press Escape to close it (--keys Escape); nothing else is sent here"
# Titles of the modals a stray Escape cannot hurt (picker, theme, help, alert). Everything else
# (session list: ctrl+d deletes; Connect-a-provider: a secret; update/confirm) is hold-only.
_OC_ESC_OK = ("select model", "select agent", "select variant", "theme", "help", "alert")
_OC_SECRET = ("connect", "select auth method", "api key")


def oc_modal(rows: list[str]) -> Detected | None:
    """An opencode modal overlay (`ui/dialog.tsx`): a bold title row with `esc` at its right end.

    Held, never answered: the input box stays drawn BEHIND the overlay, so only this title row
    tells it from an idle pane, and a typed digit, letter or Enter would act inside it. Only the
    non-destructive pickers offer Escape; a provider dialog is a secret (no key but Esc).
    """
    for row in rows:
        m = _OC_MODAL.match(row.strip())
        if m is None:
            continue
        title = m["title"].strip()
        low = title.lower()
        secret = low.startswith(_OC_SECRET)
        text = (
            "opencode: needs a provider key (answer in the terminal)"
            if secret
            else f"opencode: {title} dialog open, answer in the terminal"
        )
        det = _oc_form(rows, "opencode-modal", "", text, secret=secret)
        if not secret and low.startswith(_OC_ESC_OK):
            det.keys = OC_ESC_KEYS
        return det
    return None


def opencode_detect(rows: list[str], esc: str | None = None) -> Detected | None:
    """What an opencode screen waits on: the permission modal, its two second stages, a question.

    Last layer: the no-input-box net (`_oc_nobox`). Every kind here is HELD for agent sends
    (`engines.form_open`); only the question is answerable (`cct answer`), the rest refuse.
    """
    modal = oc_modal(rows)
    if modal is not None:  # the box is drawn behind an overlay, so look before the box check
        return modal
    if any("╹▀" in r for r in rows[-12:]):  # the input box is back: a form above it was answered
        return _oc_permission(rows, esc)
    return (
        _oc_always(rows, esc)
        or _oc_reject(rows)
        or _oc_permission(rows, esc)
        or _oc_question(rows, esc)
        or _oc_nobox(rows)
    )


def vibe_detect(app: dict[str, Any], pane: str) -> Detected:
    """A vibe permission dialog read from its JOURNAL record, not guessed off the pane.

    Options are digit shortcuts (measured: `1` approves once, `4` denies; 2 and 3 follow the
    journal's choice order and were not pressed live). Esc is `cancel_turn`, never offered here.
    """
    rows = tail_rows(pane)
    opts = [
        {"n": i, "label": c, "selected": False, "key": str(i)}
        for i, c in enumerate(app["choices"][:4], 1)
    ]
    return Detected(
        kind="permission",
        tail="\n".join(rows),
        options=opts,
        screen_hash=screen_hash(screen_rows("vibe", pane)),  # the rows `cct answer` re-hashes
        form="permission",
        question=f"{app['tool']}: {app['command']}"[:200],
        keys="press the option's digit (--pick N); the journal confirms the close",
        callback=app["id"],
    )


def _split_inline(row: str) -> list[str]:
    """A row of side-by-side options ("1. Trust folder    2. Don't trust"), one row per option."""
    m = _INLINE_OPTS.match(row)
    return [m["a"], *_split_inline(m["b"])] if m else [row]


def tail_rows(pane: str, n: int = TAIL_ROWS) -> list[str]:
    """The last `n` non-blank rows of a capture, ANSI stripped, trailing spaces dropped."""
    rows = [_ANSI.sub("", ln).rstrip() for ln in (pane or "").splitlines()]
    return [ln for ln in rows if ln.strip()][-n:]


# braille cells: opencode's subagent row spins while its permission waits
_SPINNER = re.compile("[\u2800-\u28ff]")
# claude's unattended-session countdown ("⚠ Claude Code will automatically block this request
# in 1:41") ticks one digit a second: the dialog is the same screen the whole time
_COUNTDOWN = re.compile(r"(automatically block this request in )\d+:\d{2}")


def screen_hash(rows: list[str]) -> str:
    """A 16-hex identity of the shown tail: `cct answer` refuses when the screen moved on.

    A spinner frame is not "the screen moved": every braille cell reads the same, or an open
    subagent permission (its `⠸ General Task` row keeps turning) could never be answered. A
    permission countdown ticking down is not either, or such a dialog could never be answered
    from a screen read even a second earlier.
    """
    text = _SPINNER.sub("\u283f", "\n".join(rows))
    text = _COUNTDOWN.sub(r"\1nn:nn", text)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _option_row(row: str) -> dict[str, Any] | None:
    """One screen row read as an option ({n, label, selected[, checked]}), or None."""
    sub = _SUBMIT_ROW.match(row)
    if sub:  # the bare Submit row of a multi-select: reachable by Down, no number, no box
        return {"n": 0, "label": "Submit", "selected": bool(sub["cur"]), "submit": True}
    m = _NUM.match(row)
    if m:
        n, label, cur, box = int(m["n"]), m["rest"], bool(m["cur"]), ""
        bm = _BOX_IN_LABEL.match(label)
        if bm:
            box, label = bm["box"], bm["rest"] or label
    else:
        bx = _BOXED.match(row)
        if not bx:
            return None
        n, label, cur, box = 0, bx["rest"], bool(bx["cur"]), bx["box"]
    opt: dict[str, Any] = {"n": n, "label": label, "selected": cur}
    if box:
        opt["checked"] = any(c in _CHECKED for c in box)
    return opt


def _options(rows: list[str]) -> list[tuple[int, dict[str, Any]]]:
    """The bottom-most block of option rows as (row index, option); numbered or checkbox rows.

    Description rows and a separator may sit between two options (claude prints them), so up to
    `OPTION_GAP` non-option rows are bridged; more ends the block, and so does numbering that
    does not count down by one (a plan's own "1. edit a.py" steps above the real list).
    Unnumbered checkbox rows are numbered in screen order.
    """
    found: list[tuple[int, dict[str, Any]]] = []
    gap = 0
    for i in range(len(rows) - 1, -1, -1):
        opt = _option_row(rows[i])
        if opt is None:
            gap += 1
            if found and gap > OPTION_GAP:
                break
            continue
        last = found[-1][1]["n"] if found else 0
        if opt["n"] and last and opt["n"] != last - 1:
            break
        found.append((i, opt))
        gap = 0
    found.reverse()
    if any(opt["n"] for _, opt in found):  # a header chip like "☐ Library" is not an option
        found = [(i, opt) for i, opt in found if opt["n"] or opt.get("submit")]
    for k, (_, opt) in enumerate(found, 1):
        opt["n"] = opt["n"] or k
    return found


def free_row(options: list[dict[str, Any]]) -> int | None:
    """Index of the option row that takes typed text (Type something, No and tell...), or None."""
    return next((i for i, o in enumerate(options) if _FREE_TEXT_LABEL.match(o["label"])), None)


def _dismissed(engine: str, rows: list[str], anchor: int) -> bool:
    """A prompt row (the engine's own input line) BELOW the dialog's anchor: it was answered."""
    return any(_PROMPT_ROW.match(r) or engines.ready_row(engine, r) for r in rows[anchor + 1 :])


_LIST_ROW = re.compile(r"^[\s│]*❯\s+\S")  # the selected row of a list, numbered or not
_LIST_HINT = re.compile(
    r"\b(?:to navigate|to select|to search|to resume|to cancel)\b", re.IGNORECASE
)


def _unframed_composer(rows: list[str]) -> bool:
    """Do these claude rows hold an UNFRAMED input box: its mode footer, or a bare prompt row?

    The framed box never gets here: `detect` asks `engines.live_composer` first.
    """
    return any("⏵⏵" in r or r.strip() == "❯" for r in rows)


def _open_list(rows: list[str], needles: tuple[str, ...]) -> bool:
    """Is claude's resume picker open on these rows, rather than named in a reply?

    Its selected row looks like a prompt row, so `_dismissed` cannot judge it. The picker has its
    title at the start of a row, a selected list row under it and a key-hint footer. A reply saying
    "resume session" above a list has claude's composer below it instead (P0 2026-12-23: every send
    to such an agent bounced as "a dialog is up"). With neither footer nor composer it stays open:
    an unsure reader holds, it never types. Any row may be the title: a listed conversation can be
    called "resume session" too.
    """
    for i, row in enumerate(rows):
        below = rows[i + 1 :]
        if (
            row.strip(" \t│").lower().startswith(needles)
            and any(_LIST_ROW.match(r) for r in below)
            and (any(_LIST_HINT.search(r) for r in below[-2:]) or not _unframed_composer(below))
        ):
            return True
    return False


def _anchors(engine: str, rows: list[str]) -> list[tuple[int, Entry]]:
    """Every catalog entry on screen as (row, entry), LOWEST row first, catalog order on a tie.

    A "press enter to continue" footer never outranks its own dialog: fallback entries sort last.
    """
    found: list[tuple[bool, int, int, Entry]] = []
    for k, ent in enumerate(CATALOG):
        if ent.engine not in (None, engine):
            continue
        for i in range(len(rows) - 1, -1, -1):
            if any(nd in rows[i].lower() for nd in ent.needles):
                found.append((ent.fallback, -i, k, ent))
                break
    found.sort(key=lambda t: t[:3])
    return [(-neg, ent) for _, neg, _, ent in found]


# The FORM catalog: every input form an agent can put on screen, by the name a human UI shows.
# `kind` (CATALOG) says WHICH dialog; `form` says what SHAPE of answer it takes.
FORMS: dict[str, str] = {
    "single-select": "Up/Down to the option, Enter (--pick N)",
    "multi-select": "Space on each wanted box, then the Submit row, Enter (--pick N [N...])",
    "multi-tab": "one pick per tab (Enter selects and moves on), then Enter on the Submit tab",
    "free-text": "Down to the free row, type the text, Enter (--text)",
    "permission": "Up/Down to the answer (Yes / No / don't-ask), Enter (--pick N)",
    "plan-approval": "Up/Down to the choice, Enter (--pick N)",
    "model-picker": "Up/Down to the model, Enter (--pick N)",
    "resume-picker": "Up/Down to the session, Enter (--pick N)",
    "trust": "Up/Down to Yes / No, Enter (--pick N)",
    "usage-limit": "Up/Down to the choice, Enter (--pick N)",
    "rate-limit": "Up/Down to the choice, Enter (--pick N)",
}
OC_KEYS = "Left/Right (wraps) to the choice, Enter (--pick N)"
DIGIT_KEYS = "press the option's digit (--pick N): the choice is saved at once"
_TAB_CHROME = re.compile(r"[←→☐☑☒✔✓]")
_TAB_SPLIT = re.compile(r"\s{2,}")
_RULE = re.compile(r"^[\s─━—-]{8,}$")
_REVERSE = re.compile(r"\x1b\[(?:[0-9;]*;)?7(?:;[0-9;]*)?m([^\x1b]+)")


def _tab_row(rows: list[str], first: int) -> tuple[int, list[str]] | None:
    """The tab strip of a multi-tab form: a row above the first option ending in `Submit`."""
    for i in range(first - 1, max(first - 12, -1), -1):
        parts = [_TAB_CHROME.sub("", p).strip() for p in _TAB_SPLIT.split(rows[i].strip())]
        parts = [p for p in parts if p]
        if len(parts) >= 2 and SUBMIT.match(parts[-1]) and not _option_row(rows[i]):
            return i, parts
    return None


def _same_option(row: str, opt: dict[str, Any]) -> bool:
    got = _option_row(row)
    return got is not None and got["label"] == opt["label"]


_COUNTDOWN_ROW = re.compile(
    r"claude code will automatically block this request in \d+:\d{2}", re.IGNORECASE
)


def _question(rows: list[str], first: int, floor: int) -> str:
    """The text between the tab strip / the top rule and the first option row.

    Claude's auto-block countdown ("⚠ ... will automatically block this request in 1:41")
    is chrome that ticks, not the question: it never lands in the text a human reads (the
    dash reads the countdown off the tail, and the hash ignores its digits).
    """
    out: list[str] = []
    for i in range(first - 1, floor, -1):
        if _RULE.match(rows[i]):
            break
        if _COUNTDOWN_ROW.search(rows[i]):
            continue
        out.append(rows[i].strip().lstrip("│").strip())
    return " ".join(r for r in reversed(out) if r)


def _active_tab(pane: str, tabs: list[str]) -> str | None:
    """The tab drawn in reverse video (an ANSI capture); None when the capture is plain text."""
    for m in _REVERSE.finditer(pane or ""):
        label = _TAB_CHROME.sub("", m[1]).strip()
        if label in tabs:
            return label
    return None


def _form_of(kind: str, opts: list[dict[str, Any]], multi: bool, free: bool, tabbed: bool) -> str:
    if kind != "question":
        return kind if kind in FORMS else ""
    if tabbed:
        return "multi-tab"
    if multi:
        return "multi-select"
    if free and len(opts) <= 1:
        return "free-text"
    return "single-select"


def _build(
    kind: str,
    rows: list[str],
    opts: list[dict[str, Any]],
    pane: str = "",
    digits: bool = False,
    **kw: Any,
) -> Detected:
    free_at = free_row(opts)
    if free_at is not None:
        opts[free_at]["free"] = True  # the row that takes typed text: a UI shows a text box for it
    free = kw.pop("free_text", False) or free_at is not None
    multi = any("checked" in o for o in opts)
    tabs: list[str] = []
    question = ""
    if opts and not kw.get("secret", False):
        first = next((i for i, r in enumerate(rows) if _same_option(r, opts[0])), 0)
        strip = _tab_row(rows, first) if kind == "question" else None
        tabs = strip[1] if strip else []
        floor = strip[0] if strip else -1
        if kind in (
            "exec-approval",
            "patch-approval",
        ):  # codex draws no rule above its dialog: start at its own question, not in the chat above
            floor = (
                next(
                    (i for i in range(first - 1, -1, -1) if "would you like to" in rows[i].lower()),
                    0,
                )
                - 1
            )
        question = _question(rows, first, floor)
    form = _form_of(kind, opts, multi, free and not kw.get("secret", False), bool(tabs))
    return Detected(
        kind=kind,
        tail="\n".join(rows),
        options=opts,
        multi=multi,
        free_text=free and not kw.get("secret", False),
        screen_hash=screen_hash(rows),
        form=form,
        question=question,
        tabs=tabs,
        tab=_active_tab(pane, tabs) if tabs else None,
        keys=DIGIT_KEYS if digits else FORMS.get(form, ""),
        **kw,
    )


MODEL_SWITCH_TITLE = "Switch model?"  # claude asks when the conversation is cached for its model
_SWITCH_YES = re.compile(r"Yes, switch to (?P<label>\S.*)")


def model_switch_target(pane: str) -> str | None:
    """The model claude's open "Switch model?" dialog would switch to, None when it is not open.

    Only the dialog as claude DRAWS it: the title alone on its row, right under it the two options
    ("Yes, switch to X" selected, then a "No"), and no composer or prompt row below, because the
    dialog replaces the composer. The same words read, edited or talked about by an agent have the
    composer under them. A caller presses keys on this answer, so any doubt is None.
    """
    rows = screen_rows("claude", pane)
    opts = _options(rows)
    if [o["n"] for _, o in opts] != [1, 2] or not opts[0][1]["selected"]:
        return None
    first, last = opts[0][0], opts[-1][0]
    yes = _SWITCH_YES.fullmatch(opts[0][1]["label"])
    above = [r.strip() for r in rows[max(0, first - OPTION_NEAR) : first]]
    if yes is None or not opts[1][1]["label"].startswith("No"):
        return None
    if MODEL_SWITCH_TITLE not in above or len(rows) - 1 - last > OPTION_GAP:
        return None
    below = rows[last + 1 :]  # the framed box (engines) or an unframed one: a dialog replaces both
    if engines.live_composer("claude", below) is not None or _unframed_composer(below):
        return None
    if _dismissed("claude", rows, last):
        return None
    return yes["label"]


def _boxed(engine: str, pane: str) -> bool:
    """Is the engine's input box the bottom of the screen, however tall the draft in it?"""
    return engines.live_composer(engine, tail_rows(pane, COMPOSER_ROWS)) is not None


def _ready_at_bottom(engine: str, pane: str, rows: list[str]) -> bool:
    """The engine's own ready/compacting tail: a prompt is NOT being asked there.

    A draft of six or more rows pushes the prompt row out of the window, so the box is asked first:
    such a pane was listed as an unknown prompt and `cct answer --text` typed into the draft (B8).
    """
    if _boxed(engine, pane):
        return True
    window = rows[-READY_WINDOW:]
    # a bare prompt row is the engine's input line even when its glyph carries no trailing space
    return any(_PROMPT_ROW.match(r) for r in window) or engines.tail_kind(
        engine, "\n".join(window)
    ) in ("prompt", "compacting", "retry", "login", "cap", "rate")


def maybe_unknown(engine: str, pane: str) -> bool:
    """Cheap pre-check for the generic layer: some text, and not the engine's own ready tail.

    Lets a sweep skip the /proc probes for every pane that is plainly idle at its prompt.
    """
    rows = tail_rows(pane)
    return bool(rows) and not _ready_at_bottom(engine, pane, rows)


def _unwrap_options(rows: list[str]) -> list[str]:
    """A codex option whose label wrapped, back on one row (the rest hangs under its first letter).

    codex breaks at a space, or after the `/` or `-` of a long command: no space goes back there.
    """
    out: list[str] = []
    col = 0  # where the current option's label starts; 0 = not inside an option
    for row in rows:
        text = row.strip()
        if col and text and len(row) - len(row.lstrip()) >= col and not _NUM.match(row):
            head = out[-1].rstrip()
            glued = head[-1] in "/-" and not head[-2].isspace()
            out[-1] = head + ("" if glued else " ") + text
            continue
        m = _NUM.match(row)
        col = m.start("rest") if m else 0
        out.append(row)
    return out


def screen_rows(engine: str, pane: str) -> list[str]:
    """The rows a screen is READ as (and HASHED as): the tail rows, a boxed dialog unboxed.

    claude draws its newer dialogs (the 2.1 countdown permission variant) in a box whose rows
    carry the border at BOTH edges ("│ 1. Yes   │"): that is chrome, not content — with the
    border left on, no option row ever matched, so the dialog read as a permission with no
    options. Transcript rows claude boxquotes carry the bar on the LEFT only and are content:
    they stay as they are. vibe boxes its whole dialog, so for vibe every bar is chrome. Both
    the reading side (`cct prompts`, `detect`) and the pressing side (`cct answer`) take the
    hash over THESE rows, so a screen hashes the same on both.
    """
    rows = tail_rows(pane)
    if engine == "claude":
        rows = [_UNBOX.sub("", r) if _BOXED_ROW.match(r) else r for r in rows]
    if engine == "codex":
        rows = _unwrap_options(rows)
    if engine == "vibe":  # its dialogs are drawn in a box: "│   1. Red - ...   │"
        rows = [_UNBOX.sub("", r) for r in rows]
        rows = [part for r in rows for part in _split_inline(r)]
    return rows


def _dialog_parts(
    engine: str, pane: str, rows: list[str]
) -> tuple[list[tuple[int, dict[str, Any]]], list[tuple[int, Entry]]]:
    """(option rows, catalog anchors); both empty while the input box is the bottom of the screen.

    A dialog replaces the input box, so what is above a drawn one is history and what is in it is a
    draft: neither may offer an option or name a form (sweep B1/B3/B4).
    """
    if _boxed(engine, pane):
        return [], []
    return _options(rows), _anchors(engine, rows)


def detect(  # noqa: PLR0911 one return per layer, flat on purpose
    engine: str,
    pane: str,
    *,
    quiet: float | None = None,
    idle: bool | None = None,
    esc: str | None = None,
) -> Detected | None:
    """What the pane is asking, or None when it is not waiting on a human.

    `quiet`: seconds since the pane last changed (None = unknown). `idle`: True only when the
    probes PROVED nothing runs under the pane (no network, no work); None/False never fires the
    generic layer. The catalog layer needs neither: a dialog on screen is a dialog.
    """
    rows = screen_rows(engine, pane)
    if not rows:
        return None
    if engine == "opencode":
        oc = opencode_detect(rows, esc)
        if oc is not None:
            return oc
    last = rows[-1]
    if quiet is not None and quiet >= BOTTOM_QUIET_S and not _ready_at_bottom(engine, pane, rows):
        if _SECRET.search(last):
            return _build("secret", rows, [], secret=True)
        if _YES_NO.search(last):
            return _build("yes-no", rows, [], free_text=True)
    opts, found = _dialog_parts(engine, pane, rows)
    for i, ent in found:
        near = [(j, o) for j, o in opts if abs(j - i) <= OPTION_NEAR]
        up = _open_list(rows, ent.needles) if ent.list_below else not _dismissed(engine, rows, i)
        if up and (near or not ent.need_options):
            chosen = [o for _, o in near]
            for o in chosen if ent.digit_keys else []:
                o["key"] = str(o["n"])
            return _build(ent.kind, rows, chosen, pane, secret=ent.secret, digits=ent.digit_keys)
    if (
        opts
        and any(o["selected"] for _, o in opts)
        and not _dismissed(engine, rows, opts[0][0] - 1)
        # a numbered list under the engine's OWN composer footer is what a human is typing, not a
        # menu: the menu replaces the composer, so its footer is absent under the options (S4-r2)
        and not engines.composer_below(engine, rows, opts[-1][0])
    ):
        # the generic numbered list: any "❯ 1." screen is a choice nobody catalogued yet. The COUNT
        # is deliberately not part of this rule: a one-option screen was a choice before S4 and
        # still is (claude/aider keep their behaviour); the composer FRAME is what tells the two
        # apart, and it is False for every engine that declares no composer footer.
        return _build("choice", rows, [o for _, o in opts], pane)
    if (
        idle is True
        and quiet is not None
        and quiet >= GENERIC_QUIET_S
        and maybe_unknown(engine, pane)
    ):
        return _build("unknown", rows, [], free_text=True)
    return None
