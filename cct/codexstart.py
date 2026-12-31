"""Two codex start failures that looked like a good spawn (both seen live 2026-12-22).

1. The startup "Update available!" dialog replaces the composer, so the --brief was never typed.
   During cct's OWN launch the titler now chooses "Skip", found by its label.
2. A model the account cannot use starts fine and errors on the FIRST turn, so cct said "up".
   A detached codex spawn with --brief now waits for that turn's verdict and exits non-zero.

Dialog wording: "Update available!", "Update now (runs `", "Skip until next version" and
"Release notes:" are strings in the codex 0.179.0 binary; the full layout is the capture
dash/tests/fixtures/codex-update-dialog.txt (0.152.0). The error sentence comes from the API,
not the binary: "model is not supported" and the leading "\u25a0" of codex's error row are ASSUMED.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from typing import TYPE_CHECKING, Any, NamedTuple

from . import privdirs
from .jsonio import write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Callable
    from subprocess import Popen

    from .config import Config
    from .resolve import World

__all__ = [
    "await_verdict",
    "effort_profile",
    "ls_errors",
    "model_error",
    "parse_update_dialog",
    "report_model_error",
    "skip_update_dialog",
    "watch_first_turn",
]

DIALOG = "codex 'Update available' dialog"
ERROR_ROWS = 24  # non-blank rows that can hold a wrapped error row plus the composer
_ERR = "\u25a0"  # codex's error row glyph
_PROMPT = "\u203a"
_BULLETS = ("\u2022", "\u25e6")
_PHRASE = "model is not supported"
_CHOICE = re.compile(rf"^({_PROMPT})?\s*\d+\.\s+(.*)$")
_STEP_S = 2.0  # one selection move to repaint
_GONE_S = 5.0  # the dialog to leave after Enter


# ── reasoning effort without the deprecated `-c` ────────────────────────────
PROFILE_SINCE = (0, 179, 0)  # `-c model_reasoning_effort=` warns from here (measured on 0.179.0)
_EFFORT_KEY = "model_reasoning_effort="


def effort_profile(
    cfg: Config, argv: list[str], env_prefix: dict[str, str], *, contained: bool = False
) -> list[str]:
    """`argv` with `-c model_reasoning_effort=<v>` swapped for `-p cct-effort-<v>`.

    codex 0.179 warns about that `-c` key at startup and names config.toml instead; `-p <name>`
    layers `<CODEX_HOME>/<name>.config.toml`, so cct writes that one small file. codex IGNORES a
    profile whose file is missing (measured), so the swap happens only when the file is in the
    home the engine will read. `--no-daemon` goes with it: the profile belongs to this launch.
    `argv` itself comes back for an older codex, an operator's own engine command (it may carry
    its own `-p` or home), an unwritable home or a `contained` launch (its codex reads a home cct
    did not write): `-c` still works there. Another engine's argv has no such key.
    """
    at = next((i for i, a in enumerate(argv) if a.startswith(_EFFORT_KEY)), 0)
    if contained or not at or argv[0] != "codex" or _codex_version() < PROFILE_SINCE:
        return argv
    level = argv[at][len(_EFFORT_KEY) :]
    # the launch strips an ambient CODEX_HOME (#40), so only the account's own prefix moves it
    home = env_prefix.get("CODEX_HOME") or os.path.join(cfg.home, ".codex")
    name = f"cct-effort-{level}"
    if not _write_profile(os.path.join(home, f"{name}.config.toml"), level):
        return argv
    rest = [*argv[1 : at - 1], "-p", name, *argv[at + 1 :]]
    return [argv[0], *([] if "--no-daemon" in argv else ["--no-daemon"]), *rest]


def _codex_version() -> tuple[int, ...]:
    """`codex --version` as numbers; () (older than anything) when it cannot be read."""
    from . import enginecheck  # lazy: enginecheck -> engines -> this module

    found = re.search(r"(\d+)\.(\d+)\.(\d+)", enginecheck.version_line("codex"))
    return tuple(int(n) for n in found.groups()) if found else ()


def _write_profile(path: str, level: str) -> bool:
    """Put the one-line profile at `path` (atomic); False when its home cannot take it."""
    body = f'# written by cct for --effort {level}\nmodel_reasoning_effort = "{level}"\n'
    with contextlib.suppress(OSError), open(path, encoding="utf-8") as fh:
        if fh.read() == body:
            return True
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, path)
    except OSError:
        return False
    return True


# ── the unsupported-model row ───────────────────────────────────────────────
def model_error(pane: str) -> str:
    """Codex's unsupported-model error row, joined, when it is the NEWEST event; else ''.

    Column 0 only: a reply or a brief that quotes the words is indented or bulleted. A later
    submitted prompt or any output below the row means the session has moved on.
    """
    rows = [ln.rstrip() for ln in pane.splitlines() if ln.strip()][-ERROR_ROWS:]
    start = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith(_ERR)), None)
    if start is None:
        return ""
    end = start + 1
    while end < len(rows) and rows[end].startswith("  "):
        end += 1
    below = rows[end:]
    if any(r.startswith(_BULLETS) for r in below):
        return ""
    if sum(r.startswith(_PROMPT) for r in below) > 1:  # one is the composer
        return ""
    # glued both ways: a narrow pane may break the sentence at a space or inside a word
    block = [r.strip() for r in rows[start:end]]
    text = " ".join(block)
    low = _PHRASE.replace(" ", "")
    return text if low in "".join(block).lower().replace(" ", "") else ""


def _replied(pane: str) -> bool:
    """A finished reply row below the last submitted prompt: the model answered."""
    rows = [ln for ln in pane.splitlines() if ln.strip()]
    prompts = [i for i, r in enumerate(rows) if r.startswith(_PROMPT)]
    if len(prompts) < 2:
        return False
    return any(
        r.startswith(_BULLETS[0]) and "esc to interrupt" not in r
        for r in rows[prompts[-2] + 1 : prompts[-1]]
    )


def watch_first_turn(cfg: Config, world: World, name: str) -> str:
    """The error row of the first turn, or '' once it replied / the confirm window closed."""
    deadline = time.monotonic() + cfg.send_verify_timeout
    while world.tmux.has_session(name):
        pane = world.tmux.capture_pane(name)
        err = model_error(pane)
        if err or _replied(pane) or time.monotonic() >= deadline:
            return err
        time.sleep(0.3)
    return ""


# ── the update dialog ───────────────────────────────────────────────────────
class Dialog(NamedTuple):
    """The live update dialog: its choice labels and which one is highlighted (-1 = unclear)."""

    labels: list[str]
    selected: int

    @property
    def skip(self) -> int:
        """Index of exactly "Skip", -1 unless all three choices are the ones we know."""
        low = [lb.lower() for lb in self.labels]
        known = (
            len(low) == 3
            and sum(lb.startswith("update now") for lb in low) == 1
            and low.count("skip") == 1
            and low.count("skip until next version") == 1
        )
        return low.index("skip") if known and self.selected >= 0 else -1


def parse_update_dialog(pane: str) -> Dialog | None:
    """The update dialog when it is what the pane is showing NOW, else None."""
    rows = [ln.strip() for ln in pane.splitlines() if ln.strip()]
    if not rows or rows[-1].lower() != "press enter to continue":
        return None
    head = next((i for i, r in enumerate(rows) if "update available" in r.lower()), None)
    if head is None:
        return None
    found = [m for r in rows[head + 1 : -1] if (m := _CHOICE.match(r))]
    marked = [i for i, m in enumerate(found) if m[1]]
    return Dialog([m[2].strip() for m in found], marked[0] if len(marked) == 1 else -1)


def _wait(world: World, name: str, done: Callable[[Dialog | None], bool], bound: float) -> bool:
    deadline = time.monotonic() + bound
    while True:
        if done(parse_update_dialog(world.tmux.capture_pane(name))):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def skip_update_dialog(world: World, name: str, ours: Callable[[], bool]) -> str | None:
    """Choose "Skip" on the update dialog. None = nothing was done, '' = gone, else why it failed.

    `ours` says this is still our launch with no human at it; it is asked before EVERY key, and a
    False leaves the dialog to the human. Every arrow press is verified on screen before the next.
    """
    d = parse_update_dialog(world.tmux.capture_pane(name))
    if d is None or not ours():
        return None
    if d.skip < 0:
        # a half-painted dialog gets one chance to finish before it is called unknown
        _wait(world, name, lambda x: x is not None and x.skip >= 0, _STEP_S)
        d = parse_update_dialog(world.tmux.capture_pane(name))
    if d is None or d.skip < 0:
        seen = d.labels if d else []
        return f"the {DIALOG} has no certain 'Skip' choice (saw {seen}); nothing was pressed"
    why = _select_skip(world, name, d, ours)
    if why == "":
        world.tmux.send_enter(name)
        if not _wait(world, name, lambda x: x is None, _GONE_S):
            why = f"the {DIALOG} is still up after choosing 'Skip'"
    return why


def _highlights(index: int) -> Callable[[Dialog | None], bool]:
    return lambda d: d is not None and d.selected == index


def _select_skip(world: World, name: str, d: Dialog, ours: Callable[[], bool]) -> str | None:
    """Move the highlight onto "Skip". '' = it is there and Enter may follow."""
    while d.selected != d.skip:
        down = d.skip > d.selected
        want = d.selected + (1 if down else -1)
        if not ours():
            return None
        moved = world.tmux.send_key(name, "Down" if down else "Up") and _wait(
            world, name, _highlights(want), _STEP_S
        )
        now = parse_update_dialog(world.tmux.capture_pane(name))
        if not moved or now is None or now.skip < 0:
            return f"the {DIALOG}: the selection did not move to 'Skip'; Enter was not pressed"
        d = now
    return "" if ours() else None


# ── the verdict the spawning command reads ──────────────────────────────────
def _verdict_path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.cct_dir, "codex-start", name + ".json")


def clear_verdict(cfg: Config, name: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(_verdict_path(cfg, name))


def report(cfg: Config, name: str, msg: str) -> None:
    """Say a start failure loudly: stderr, the bus, and the file the spawn command reads."""
    from .bus import log_message

    print(f"cct: {msg}", file=sys.stderr)
    log_message(cfg, "cct", name, "", "high", "codex-start", msg, status="codex-start-failed")
    path = _verdict_path(cfg, name)
    privdirs.makedirs(os.path.dirname(path), 0o700)
    # atomic: await_verdict reads as soon as the path exists, a half file would read as "up"
    write_json_atomic(path, {"error": msg})


def describe(name: str, err: str, recorded: str) -> str:
    """The message for an unsupported model: its name, where it came from, the fix."""
    hit = re.search(r"'([^']+)' model", err)
    model = hit[1] if hit else recorded or "(not named)"
    source = (
        "cct -m (given now, or recorded on this agent earlier)"
        if recorded
        else "codex's own config default (config.toml in CODEX_HOME, normally ~/.codex; "
        "cct passed no -m)"
    )
    return (
        f"spawn FAILED for '{name}': model '{model}' is not supported by this codex account. "
        f"It came from {source}. Fix: cct kill {name} && cct {name} -m <a supported model>. "
        f"The pane was left up (cct peek {name} --full)."
    )


def report_model_error(cfg: Config, name: str, err: str, recorded: str) -> None:
    """Report a first turn refused for its model."""
    report(cfg, name, describe(name, err, recorded))


def await_verdict(cfg: Config, name: str, titler: Popen[bytes] | None) -> str:
    """Block until the titler has judged the first turn; its failure message, else ''.

    No titler handle means nobody will judge, so nothing is waited for.
    """
    path = _verdict_path(cfg, name)
    # ready wait, the brief's resend loop, then the two verify windows
    deadline = time.monotonic() + 3 * cfg.ready_timeout + 2 * cfg.send_verify_timeout
    while titler is not None and titler.poll() is None and not os.path.exists(path):
        if time.monotonic() >= deadline:
            print(
                f"cct: WARNING '{name}': the first codex turn was not judged in time "
                f"(cct peek {name} --full)",
                file=sys.stderr,
            )
            break
        time.sleep(0.2)
    try:
        with open(path, encoding="utf-8") as fh:
            return str(json.load(fh)["error"])
    except (OSError, ValueError, KeyError):
        return ""


def ls_errors(world: World, live: list[tuple[str, dict[str, Any], float]]) -> dict[str, str]:
    """{name: note} for live codex agents whose pane ends in the unsupported-model error."""
    out: dict[str, str] = {}
    for n, m, _ in live:
        if m.get("engine") != "codex":
            continue
        try:
            err = model_error(world.tmux.capture_pane(n))
        except (AttributeError, OSError):  # a tmux double / unreadable pane: nothing to say
            continue
        if err:
            out[n] = f"codex: model not supported by the account (cct peek {n})"
    return out
