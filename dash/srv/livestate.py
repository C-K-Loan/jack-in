"""srv.livestate: pure pane classification (pane text + transcript facts -> state), dash refactor slice S1.

No tmux, no files, no clock: moved verbatim out of app.py, which re-exports every name.
"""

import re

from srv.config import ERRORS, PHRASES

WORK_RECENT_S = 20  # a footer busy marker with no spinner row counts as working only if the transcript was written this recently
SPINNER = re.compile(
    r"^\s*[✻✶✳✢✽*·]\s+[A-Za-z][^()]*…\s*\("
)  # claude spinner row: "* Unraveling… (1m 47s · ↓ 4.3k tokens)"
_BG_HINT = re.compile(
    r"(?<![←\d])\b(\d+) (shells?|monitors?|tasks?|background agents?)\b|(\d+) shells? still running"
)
_BOX = re.compile(r"[│┃╭╮╰╯┌┐└┘├┤─]")
_SGR = re.compile(r"\x1b\[([0-9;]*)m")
_ANSI_ANY = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# ---------------------------------------------------------------------------
# LIVE STATE: pure functions (pane text + transcript facts -> state). No tmux, no files, no clock.
# ---------------------------------------------------------------------------
def _box_strip(x):
    return re.sub(r"\s+", " ", _BOX.sub(" ", x)).strip()


def _rows(text):
    return [r for r in (text or "").splitlines() if r.strip()]


def spinner_text(row, ph):
    """The engine's live turn row, collapsed for the live strip; None for any other row."""
    pat = ph.get("spinner")
    m = re.match(pat, row) if pat else SPINNER.match(row)
    return _box_strip(m.group(0) if pat else row) if m else None


def content_rows(text, ph):
    """_rows without a boxed composer (opencode): its bar rows and bottom border are input chrome, not output.
    Cut before blank rows are dropped, so a chat block above (also barred) stays apart from the box."""
    lines = (text or "").splitlines()
    box = ph.get("box")
    border = next((i for i in range(len(lines) - 1, -1, -1) if box and box["border"] in lines[i]), -1)
    if border >= 0:
        top = border
        while top > 0 and _BOX_BAR in lines[top - 1]:
            top -= 1
        lines = lines[:top] + lines[border + 1 :]
    return _rows("\n".join(lines))


_BOX_BAR = "\u2503"  # the opencode composer box's left bar


def _not_hint(ph, text):
    """'' when `text` is the engine's own placeholder, unchanged otherwise (cct engines._not_hint).

    The placeholder is the ENGINE's, not the human's: codex paints `Ask Codex to do anything` on an
    empty composer, opencode's new-session box paints `Ask anything... "<sample>"`. Every reader that
    has only TEXT, no escapes and no cursor, must call this or it calls every idle pane of those
    engines `input-busy`. The match is in FULL (`fullmatch`), like cct: a human whose sentence BEGINS
    with the placeholder is COMPOSING, and a prefix rule would call their line empty and let a send
    clear it.
    """
    if text and any(re.fullmatch(h, text, re.IGNORECASE) for h in ph.get("hint", [])):
        return ""
    return text


def _box_text(rows, ph):
    """The DRAFT text inside a boxed composer (opencode); '' when the box is empty or absent.

    COMPOSER, mirroring cct's engines._composer_rows: the box is the run of bar rows directly above
    its bottom border. Its LAST in-box row is the mode/model status line (`|  Build . <model>`) and a
    right-aligned badge (`|  /path/to/project`) can sit further up; neither is a draft. What IS: the
    left-aligned text on the rows above, which is exactly where the editor paints it.
    """
    box = ph.get("box")
    if not box:
        return ""
    border = next((i for i in range(len(rows) - 1, -1, -1) if box["border"] in rows[i]), -1)
    if border < 0:
        return ""  # no box: a permission/question form replaces it, or this is not a session screen
    block = []
    for row in reversed(rows[:border]):
        if _BOX_BAR not in row:
            break  # a row without the left bar (the chat, a footer) ends the composer
        block.append(row)
    block.reverse()
    out = []
    for row in block[:-1]:  # the last in-box row is the status line, never a draft
        text = row.split(_BOX_BAR, 1)[1]
        if text.strip() and len(text) - len(text.lstrip()) <= box["pad"]:
            out.append(_box_strip(text))
    return _not_hint(ph, _box_strip(" ".join(out)))


def input_kind(engine, ansi_row):
    """'hint' (engine's own dim placeholder), 'draft' (typed, non-dim), 'empty', or None (undecidable).
    ansi_row is the prompt row captured WITH escapes (tmux capture-pane -e)."""
    ph = PHRASES.get(engine) or PHRASES["claude"]
    glyph = ph["prompt"]
    if not glyph or not ansi_row or glyph not in ansi_row:
        return None
    rest = ansi_row.split(glyph, 1)[1]
    dim, seen_dim, seen_plain, pos = False, False, False, 0
    for m in _SGR.finditer(rest):
        for ch in rest[pos : m.start()]:
            if not ch.isspace() and not _BOX.match(ch):
                seen_dim, seen_plain = seen_dim or dim, seen_plain or not dim
        pos = m.end()
        for code in (m.group(1) or "0").split(";"):
            if code == "2":
                dim = True
            elif code in ("0", "22", ""):
                dim = False
    for ch in _ANSI_ANY.sub("", rest[pos:]):
        if not ch.isspace() and not _BOX.match(ch):
            seen_dim, seen_plain = seen_dim or dim, seen_plain or not dim
    if seen_plain:
        return "draft"
    return "hint" if seen_dim else "empty"


# an opencode modal overlay (picker, help, update, connect): a title row with `esc` at its right end; mirrors cct prompts._OC_MODAL
_OC_MODAL = re.compile(r"^\S.{0,58}?\s{3,}esc$", re.IGNORECASE)
_OC_BAR = re.compile(r"^[\s┃]+")
_OC_FOOTER = re.compile(r"\s{3,}(ctrl\+|⇆|enter\b|esc\b).*$", re.I)


def _oc_clean(rows, title_row=None):
    """opencode's permission modal as a short summary: from its 'Permission required' header down, left bar (┃) and the footer chrome (ctrl+f fullscreen, enter confirm) stripped, blanks dropped. Never the raw TUI scrape."""
    start = title_row
    if start is None:
        start = next((i for i in range(len(rows) - 1, -1, -1) if "permission required" in rows[i].lower()), max(0, len(rows) - 8))
    out = [_OC_FOOTER.sub("", _OC_BAR.sub("", r)).strip() for r in rows[start:]]
    return [x for x in out if x][:12]


def _codex_model_error(text):
    """Codex's unsupported-model error row when it is the newest event (mirrors cct codexstart.model_error)."""
    rows = [ln.rstrip() for ln in text.splitlines() if ln.strip()][-24:]
    start = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith("\u25a0")), None)
    if start is None:
        return ""
    end = start + 1
    while end < len(rows) and rows[end].startswith("  "):
        end += 1
    if any(r.startswith(("\u2022", "\u25e6")) for r in rows[end:]) or sum(r.startswith("\u203a") for r in rows[end:]) > 1:
        return ""
    block = [r.strip() for r in rows[start:end]]
    return " ".join(block) if "modelisnotsupported" in "".join(block).lower().replace(" ", "") else ""


def classify_pane(engine, text, ansi_row=None, tx=None, idle_s=None):
    """-> {"state","sub","detail","text","need_ansi"}.  Never guesses: no decisive row -> "unknown"."""
    ph = PHRASES.get(engine or "claude") or PHRASES["claude"]
    rows = _rows(text)
    out = {"state": "unknown", "sub": "", "detail": "", "text": "", "need_ansi": False}
    if not rows:
        out["detail"] = "empty pane"
        return out
    # a model-call retry mid-turn is still a turn (sub "retrying"), and a rate limit its row quotes is not an error state
    bottom = rows[-10:]
    retrying = (
        bool(ph.get("retry"))
        and any(re.search(ph["retry"], r, re.IGNORECASE) for r in bottom)
        and any(b in r.lower() for r in bottom for b in ph["busy"])
    )
    busy_out = {**out, "sub": "retrying"} if retrying else out
    refused = _codex_model_error(text) if engine == "codex" else ""
    if refused:
        return {**out, "state": "blocked", "sub": "unsupported model", "detail": refused[:400], "text": refused[:600]}
    for ln in reversed(rows[-8:]):  # errors first: position-limited to the bottom of the pane
        low = ln.lower()
        for label, phrase in ERRORS:
            if phrase in low and not (retrying and label in ("rate limited", "api error")):
                return {
                    **out,
                    "state": "error",
                    "sub": label,
                    "detail": _box_strip(ln)[:200],
                    "text": _box_strip(ln)[:200],
                }
    for i in range(len(rows) - 1, max(len(rows) - 41, -1), -1):  # an engine's modal dialog that leaves its busy/ready footer on screen (crush, opencode): whole-pane marker
        ln = rows[i]
        low = " ".join(ln.lower().split())
        modal = engine == "opencode" and _OC_MODAL.match(ln.strip())
        if modal or any(d in low for d in ph.get("dialog_any", [])):
            blk = _oc_clean(rows, i if modal else None) if engine == "opencode" else [_box_strip(r) for r in rows[-14:] if _box_strip(r)]
            return {**out, "state": "blocked", "detail": " / ".join(blk)[:400], "text": "\n".join(blk)[:600]}
    foot = " ".join(" ".join(rows[-4:]).lower().split())  # a question footer that ends in the busy phrase, wrapped or not
    if not any(foot.endswith(b) for b in ph["busy"]):
        foot = " ".join(rows[-1].lower().split())  # its notes field is open: one row, no busy phrase
    if any(d in foot for d in ph.get("dialog_footer", [])):
        blk = [_box_strip(r) for r in rows[-14:] if _box_strip(r)]
        return {**out, "state": "blocked", "detail": " / ".join(blk)[:400], "text": "\n".join(blk)[:600]}
    spinning = any(SPINNER.match(r) for r in rows[-10:])
    footer_busy, bg_hint = False, ""
    for i in range(len(rows) - 1, -1, -1):
        raw = rows[i]
        ln = raw.lower()
        if any(f in ln for f in ph["footer"]):
            # claude paints "esc to interrupt" in the footer whenever a BACKGROUND task is alive, even at an
            # idle prompt, so the footer alone cannot mean "working": remember it and keep walking.
            if any(b in ln for b in ph["busy"]):
                footer_busy = True
            m = _BG_HINT.search(raw)
            if m and not bg_hint:
                bg_hint = m.group(0)
            continue
        if any(d in ln for d in ph["dialog"]):
            blk = [_box_strip(r) for r in rows[max(0, i - 8) :] if _box_strip(r)]
            return {
                **out,
                "state": "blocked",
                "detail": " / ".join(blk)[:400],
                "text": "\n".join(blk)[:600],
            }
        if any(b in ln for b in ph["busy"]):
            return _working(busy_out, tx)
        if any(r in ln for r in ph["ready"]):
            if ph.get("busy_above") and any(
                b in r2.lower() for r2 in rows[max(0, i - ph["busy_above"]) : i] for b in ph["busy"]
            ):
                return _working(busy_out, tx)
            glyph = ph["prompt"]
            typed = _box_text(rows, ph) or (_box_strip(raw.split(glyph, 1)[1]) if glyph and glyph in raw else "")
            if typed and not ansi_row:  # TEXT only: an exact placeholder is the engine's, not a draft. With the
                typed = _not_hint(ph, typed)  # escape-coded row the poller sends next, input_kind decides (dim = hint)
            if not typed and glyph:  # a wrapped draft only continues below a row that carries the input line
                below = rows[i + 1 :]
                if ph.get("footer_rows"):  # the status block under the composer is furniture, not a draft
                    below = below[: max(0, len(below) - ph["footer_rows"])]
                for row2 in below:  # wrapped draft continuing in the box
                    if any(f in row2.lower() for f in ph["footer"]) or not _box_strip(row2):
                        break
                    typed = _box_strip(row2)
                    break
            if not typed:
                if spinning:
                    return _working(busy_out, tx, "spinner row on screen")
                if not bg_hint:
                    m = next(
                        (
                            _BG_HINT.search(r)
                            for r in reversed(rows[-12:])
                            if "still running" in r.lower() and _BG_HINT.search(r)
                        ),
                        None,
                    )
                    bg_hint = m.group(0) if m else ""
                if footer_busy:
                    if tx and tx.get("age") is not None and tx["age"] < WORK_RECENT_S:
                        return _working(
                            busy_out,
                            tx,
                            f"footer busy marker and transcript written {int(tx['age'])}s ago",
                        )
                    d = "prompt ready, input empty, footer shows the busy marker but no spinner row: a background task is alive"
                    if bg_hint:
                        d += f" ({bg_hint})"
                    if tx is None:
                        d += "; no transcript to confirm"
                    return {**out, "state": "idle", "sub": "bg tasks", "detail": d}
                d = _idle_detail(idle_s, tx)
                if bg_hint:
                    return {
                        **out,
                        "state": "idle",
                        "sub": "bg tasks",
                        "detail": d + f"; background: {bg_hint}",
                    }
                return {**out, "state": "idle", "detail": d}
            if any(q in typed.lower() for q in ph["queue"]):
                return {
                    **out,
                    "state": "idle",
                    "sub": "queued",
                    "detail": "queued messages placeholder in the input line",
                }
            kind = input_kind(engine or "claude", ansi_row) if ansi_row else None
            if kind == "hint":
                return {
                    **out,
                    "state": "idle",
                    "sub": "hint",
                    "detail": "engine hint in the input line; " + _idle_detail(idle_s, tx),
                }
            if kind == "draft":
                return {
                    **out,
                    "state": "input-busy",
                    "sub": "draft",
                    "detail": f"text typed in the input line ({len(typed)} chars)",
                }
            return {
                **out,
                "state": "input-busy",
                "sub": "draft or hint?",
                "need_ansi": ansi_row is None,
                "detail": f"text in the input line ({len(typed)} chars); draft vs engine hint not decidable",
            }
    if footer_busy:  # busy footer and no prompt row at all: cannot call it idle
        return _working(busy_out, tx, "footer busy marker, no prompt row found")
    out["detail"] = " / ".join(_box_strip(r) for r in rows[-3:])[:300]
    return out


def _working(out, tx, why="busy marker on screen"):
    d = why
    if tx and tx.get("age") is not None:
        d += f"; transcript last write {int(tx['age'])}s ago (last row: {tx.get('last') or '?'})"
        if tx["age"] > 300:
            d += f"; NO transcript write for {int(tx['age'] // 60)} min: long tool call or stuck"
    elif tx is not None:
        d += "; no transcript to compare"
    return {**out, "state": "working", "detail": d}


def _idle_detail(idle_s, tx):
    d = "prompt ready"
    if idle_s is not None:
        d += ", just now" if idle_s < 60 else f", no output for {int(idle_s // 60)} min"
    if tx and tx.get("last"):
        d += f"; last transcript row: {tx['last']}"
    return d
