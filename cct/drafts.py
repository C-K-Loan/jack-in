"""#49 stuck-draft recovery: surface a draft stranded in an input box, never touch a human's.

A draft in a target's input line is either someone's WORK or a leftover from a send that could
not submit (#37 wedge class). They look identical, so the job here is classification; the
clearing is `messaging._clear_input`. THREE STATES: HUMAN-ATTACHED (a non-control client is
attached, never touch), REMNANT (nothing attached, recoverable), UNDECIDABLE (the emptiness
read returned None: surface it, act on nothing, #15 c2). SAVE BEFORE CLEAR, always. Recovered
drafts are keyed by cct_uuid, not name, so a rename cannot strand them; the name is written
inside the file.
"""

from __future__ import annotations

import os
import re
import time
from typing import TYPE_CHECKING, Any

from . import engines
from . import mapping as mapping_mod
from .jsonio import write_json_atomic
from .messaging import _clear_input

if TYPE_CHECKING:
    from .config import Config
    from .resolve import World

HUMAN_ATTACHED = "human-attached"  # a person may be mid-sentence -> never touch
REMNANT = "remnant"  # detached leftover -> recoverable
UNDECIDABLE = "undecidable"  # the read could not decide -> surface only
EMPTY = "empty"  # nothing there
PLACEHOLDER = "placeholder"  # a collapsed paste/image chip: the content is NOT on screen

# DRF (#18): claude COLLAPSES a multi-line or long paste into '[Pasted text #N +M lines]' and an
# attached image into '[Image #N]'. The chip is all the pane shows; the real content lives only
# in the TUI's own buffer. Saving the chip and clearing the box would save eleven characters
# and destroy the draft -- the exact loss PAINPOINTS §1 reports. Same shape as messaging's
# _PASTE_PLACEHOLDER_RE, matched ANYWHERE in the text rather than as the whole line, because a
# draft typed around a chip is still a draft whose content is not on screen.
# VIBE (P1 2026-12-21): vibe collapses a long paste into '[Pasted N characters]' -- the same
# class of chip, read through engines' ONE marker definition.
_CHIP_RE = re.compile(r"\[(pasted text|image) #\d+[^\]]*\]", re.IGNORECASE)


def has_placeholder(text: str) -> bool:
    """True when the visible input text carries a collapsed paste/image chip."""
    return bool(_CHIP_RE.search(text or "")) or engines.vibe_chip_visible(text)


def drafts_dir(cfg: Config) -> str:
    """Where recovered drafts live: ``{cct_dir}/drafts`` (uuid-keyed files inside)."""
    return os.path.join(cfg.cct_dir, "drafts")


def set_aside(cfg: Config, name: str) -> list[str]:
    """The draft stashes of `name`'s face that were set aside, newest first (paths only)."""
    from .ptydraft import parked_stashes

    ident = mapping_mod.session_ident(mapping_mod.load(cfg, name), name)
    return parked_stashes(os.path.join(cfg.pty_dir, ident + ".draft.json"))


def classify(world: World, name: str, engine_name: str) -> tuple[str, str]:
    """``(state, visible_text)`` for the target's input line: read-only, types nothing.

    Reuses ``_input_empty``, the ONE emptiness resolver (#15 c2).
    """
    from .ptydraft import diagnostic, empty_authoritative, inspect

    probe, text = inspect(world, name, engine_name)
    if probe:
        if (
            not probe.get("unavailable")
            and not probe.get("draft_cache")
            and empty_authoritative(text, probe)
        ):
            return EMPTY, ""
        raw = (text or "").encode("utf-8").hex()
        if (
            probe.get("unavailable")
            or probe.get("draft_cache")
            or not probe.get("human_exact")
            or probe.get("human_hex") != raw
            or probe.get("human_pending") != len(bytes.fromhex(raw))
        ):
            return UNDECIDABLE, (
                f"screen={text!r}; {diagnostic(probe)}; "
                f"cache={probe.get('draft_cache', 'none')} "
                f"held={probe.get('held_bytes', 0)} byte(s)"
            )
    if text == "":
        return EMPTY, ""
    if text is None:
        # Preserve the visible opaque chip for read-only inspection/recovery saving.
        visible = (
            engines.input_line_text(engine_name, world.tmux.capture_pane(name, scrollback=50)) or ""
        )
        return UNDECIDABLE, visible
    return (HUMAN_ATTACHED if world.tmux.has_human_client(name) else REMNANT), text


_PANE_LINES = 300  # scrollback depth saved beside a recovered draft
_PANE_CHARS = 40_000  # and a byte-ish cap so one recovery file stays small


def _fresh_path(cfg: Config, ident: str, now: int) -> str:
    """A save path that NEVER overwrites an earlier recovery (#18).

    ``{ident}.json`` meant the second recovery for one session replaced the first -- the
    evidence this feature exists to keep. Timestamped, and suffixed when two recoveries land
    inside one second (a retry loop), so every file that was ever written is still there.
    """
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    base = os.path.join(drafts_dir(cfg), f"{ident}-{stamp}")
    path = base + ".json"
    n = 1
    while os.path.exists(path):
        n += 1
        path = f"{base}-{n}.json"
    return path


def _save(
    cfg: Config,
    world: World,
    name: str,
    engine_name: str,
    text: str,
    now: int,
    **extra: Any,
) -> str:
    """Save the recovery record (visible text + pane scrollback) atomically; return its path.

    THE BOX IS NOT THE DRAFT (#18): a draft taller than the input box shows only its visible
    rows, and the clear that follows destroys the rest. tmux cannot hand back what the TUI
    clipped, so the pane WITH SCROLLBACK is kept beside the visible text: whatever the
    terminal still holds is then in the file, which is the evidence this feature exists to keep.
    """
    m = mapping_mod.load(cfg, name) or {}
    ident = mapping_mod.session_ident(m, name)  # the ONE resolver; drafts had its own copy
    path = _fresh_path(cfg, ident, now)
    rec: dict[str, Any] = {
        "cct_uuid": ident,
        "name": name,  # for the human reading it; identity is the filename
        "engine": engine_name,
        "recovered_at": now,
        "text": text,
        "pane": world.tmux.capture_pane(name, scrollback=_PANE_LINES)[-_PANE_CHARS:],
        **extra,
    }
    write_json_atomic(path, rec)
    return path


def recover(cfg: Config, world: World, name: str, engine_name: str) -> tuple[str, str | None]:
    """``(state, saved_path|None)``. Saves the draft, THEN clears, and only for a REMNANT.

    HUMAN_ATTACHED and UNDECIDABLE are refused with their state, so the caller can say why.
    PLACEHOLDER (#18) is SAVED BUT NOT CLEARED: the chip on screen is not the draft, so the
    file records what was visible and the box is left for a human to expand or submit.
    EXCEPT OUR OWN VIBE MARKER (P1 2026-12-21): a bare "[Pasted N characters]" whose count
    names a payload cct typed/parked for this target is PROVEN ours, so --recover saves the
    marker and CLEARS the box -- the 20-minute wedge on a Vibe target existed precisely
    because no reader could prove that and every later send refused instead.
    """
    from . import messaging

    state, text = classify(world, name, engine_name)
    if state not in (EMPTY, HUMAN_ATTACHED):
        visible = engines.input_line_text(engine_name, world.tmux.capture_pane(name, scrollback=50))
        if visible and messaging.own_vibe_chip(cfg, name, visible):
            path = _save(
                cfg,
                world,
                name,
                engine_name,
                visible,
                int(time.time()),
                placeholder=True,  # the marker is what the pane showed, not the content
                own_paste=True,  # PROVEN cct's own (the exact count names our payload)
            )
            _clear_input(world.tmux, name, engine_name)  # only ever AFTER the save landed
            return REMNANT, path
    if state is not REMNANT or not text:
        return state, None
    chip = has_placeholder(text)
    path = _save(
        cfg,
        world,
        name,
        engine_name,
        text,
        int(time.time()),
        **({"placeholder": True} if chip else {}),  # the PANE showed a chip, not the content
    )
    if chip:
        return PLACEHOLDER, path
    _clear_input(world.tmux, name, engine_name)  # only ever AFTER the save landed
    return state, path


def restore(cfg: Config, world: World, name: str) -> int:
    """Retry a face-owned stash without injecting another message or clearing input."""
    import sys

    from . import ptyhost
    from .errors import EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, CctError

    m = mapping_mod.load(cfg, name) or {}
    sock = ptyhost.socket_for(cfg, world, name, mapping_mod.session_ident(m, name))
    if not sock:
        raise CctError("cct draft: --restore requires a live PTY face", EXIT_FAILED)
    rep = ptyhost.request(sock, {"op": "draft-restore"}, timeout=35)
    print(
        f"cct draft: restored={rep.get('draft_restored', False)} "
        f"{rep.get('draft_error') or rep.get('reason', '')} "
        f"cache={rep.get('draft_cache', 'none')}",
        file=sys.stderr,
    )
    return EXIT_OK if rep.get("ok") and rep.get("draft_restored") else EXIT_BLOCKED
