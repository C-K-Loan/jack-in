"""The polite reaper: ask a long-idle session "can I reap you?" before suspending it.

`monitor.reap_due` / `reap_ok` decide WHETHER a session is a candidate; this module owns the
conversation. State per session lives in `MON_DIR/reap-ask/<name>.json`:

    {"asked": <epoch or null>, "idle": <seconds idle when asked>, "keep_until": <epoch or 0>}

`decide()` is a pure function of that state, the pane's last activity and the clock:

    skip   not a candidate yet, or the session was active after the ask (state cleared)
    defer  a KEEP arrived and its deferral has not run out
    ask    due and never asked: send the question
    wait   asked, window still open
    reap   asked, window over, nobody said KEEP, nothing happened on the pane since

The ask itself touches the pane, which restarts tmux's activity clock; that is why an expired
ask reaps on the recorded ask time rather than re-running the idle gate. Genuine activity AFTER
the window (a human, a long job) clears the ask instead.

A session answers by sending `KEEP` to the virtual target `cct-reaper` (`cct send cct-reaper
KEEP`); `messaging.send` routes that here via `receive()`.
"""

from __future__ import annotations

import os
import platform
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from . import legacy
from .errors import usage
from .jsonio import locked, read_json, write_json_atomic

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .config import Config
    from .resolve import World

__all__ = [
    "ASK_REPLY_GRACE",
    "ASK_SENDER",
    "DEFAULT_ASK_MAX",
    "DEFAULT_ASK_WINDOW",
    "DEFAULT_KEEP_DEFER",
    "REAPER_TARGET",
    "ask_text",
    "decide",
    "hold_unless_kept",
    "needs_human_block",
    "note_human",
    "receive",
    "record_keep",
]

REAPER_TARGET = "cct-reaper"  # the virtual send target a KEEP reply is addressed to
ASK_SENDER = "cct-reaper"  # the name the ask is sent from
DEFAULT_ASK_WINDOW = 900.0  # 15 min to answer
ASK_REPLY_GRACE = 120.0  # the ask's own reply turn is over by now; later activity is real work
DEFAULT_ASK_MAX = 5  # asks per monitor sweep: each one costs the session a model turn
DEFAULT_KEEP_DEFER = 86400.0  # a KEEP defers the reap for a day


def _path(cfg: Config, name: str) -> str:
    return os.path.join(cfg.mon_dir, "reap-ask", name + ".json")


def load(cfg: Config, name: str) -> dict[str, Any]:
    """The ask state for `name`; every field defaulted, a corrupt file reads as 'never asked'."""
    raw = read_json(_path(cfg, name), {})
    raw = raw if isinstance(raw, dict) else {}
    out: dict[str, Any] = {"asked": None, "idle": 0, "keep_until": 0.0}
    for key in out:
        if isinstance(raw.get(key), (int, float)):
            out[key] = raw[key]
    return out


def _save(cfg: Config, name: str, st: dict[str, Any]) -> None:
    write_json_atomic(_path(cfg, name), st)


def mark_asked(cfg: Config, name: str, now: float, idle: float) -> None:
    """Record that the question went out at `now` for a session idle `idle` seconds."""
    with locked(_path(cfg, name)):
        st = load(cfg, name)
        if st["keep_until"] > now:  # a KEEP landed while the ask was going out: it wins (W2)
            return
        st.update(asked=now, idle=idle)
        _save(cfg, name, st)


def clear(cfg: Config, name: str) -> None:
    """Forget an outstanding ask (the session was active again); a KEEP deferral survives."""
    with locked(_path(cfg, name)):
        st = load(cfg, name)
        st.update(asked=None, idle=0)
        _save(cfg, name, st)


def record_keep(cfg: Config, name: str, now: float | None = None) -> float:
    """A KEEP arrived: drop the outstanding ask and defer the reap. Returns the deferral end."""
    now = time.time() if now is None else now
    until = now + float(cfg.env.get("CCT_REAP_KEEP_DEFER") or DEFAULT_KEEP_DEFER)
    with locked(_path(cfg, name)):
        _save(cfg, name, {"asked": None, "idle": 0, "keep_until": until})
    return until


@contextmanager
def hold_unless_kept(cfg: Config, name: str, now: float) -> Iterator[bool]:
    """Yield True when no KEEP is in force for `name`, holding the state lock across the body.

    `decide` reads without the lock, so a KEEP can land after its "reap" (W2). Whoever kills does
    it inside this block: a KEEP is either seen here or recorded after the kill, never between.
    """
    with locked(_path(cfg, name)):
        yield load(cfg, name)["keep_until"] <= now


def decide(
    cfg: Config, name: str, act: float | None, now: float, *, due: bool, window: float
) -> str:
    """The next move for a candidate session; see the module docstring for the five answers."""
    st = load(cfg, name)
    if st["keep_until"] > now:
        return "defer"
    asked = st["asked"]
    if asked is not None and asked < st["keep_until"]:
        asked = None  # an ask older than a KEEP is void: the agent answered it (W2)
    if asked is None:
        return "ask" if due else "skip"
    if now < asked + window:
        return "wait"
    if act is None or act > asked + min(ASK_REPLY_GRACE, window):
        # cct-36 (audit O10): the ask's own reply turn ends within ASK_REPLY_GRACE. Anything
        # after that is real work -- including work that STARTED AND ENDED inside the window,
        # which the old `act > asked + window` test let through to a reap.
        clear(cfg, name)
        return "skip"
    return "reap"


def note_human(cfg: Config, world: World, name: str) -> None:
    """A client attached while an ask is outstanding: a person is looking, so cancel the ask.

    The ask wakes the session and its reply restarts the pane's activity clock exactly as a
    person typing would, so activity cannot tell them apart; a tmux client attached during the
    window can. Sampled once per sweep, and only for sessions with an ask outstanding.
    """
    if load(cfg, name)["asked"] is not None and world.tmux.is_attached(name):
        clear(cfg, name)


def needs_human_block(cfg: Config, name: str) -> str | None:
    """Why `name` must not be reaped on fleet-report grounds, or None.

    A manager (the report's `manager`) or the named owner of an open needs-human item is waiting
    on USER; suspending it would strand the question.
    """
    d = cfg.fleet_report_dir
    try:
        files = sorted(f for f in os.listdir(d) if f.endswith(".json"))
    except OSError:
        return None
    for f in files:
        rep = read_json(os.path.join(d, f), {})
        if not isinstance(rep, dict):
            continue
        try:
            legacy.read_report(rep)
        except legacy.LegacyError as err:
            return str(err)  # an open question may be in there: never reap on a guess
        rows = [e for e in rep.get("needs_human") or [] if isinstance(e, dict)]
        if not rows:
            continue
        if rep.get("manager") == name:
            return f"manager of open needs-human item {rows[0].get('item')!r}"
        for e in rows:
            if e.get("agent") in (name, f"{platform.node()}:{name}", f"{cfg.host_label}:{name}"):
                return f"owns open needs-human item {e.get('item')!r}"
    return None


def human_age(seconds: float) -> str:
    """`3d` / `7h` / `42m`: the coarsest unit that is not zero."""
    s = int(seconds)
    if s >= 86400:
        return f"{s // 86400}d"
    if s >= 3600:
        return f"{s // 3600}h"
    return f"{s // 60}m"


def ask_text(idle: float, window: float) -> str:
    """The question, as the session sees it."""
    return (
        f"cct-reaper: you have been idle {human_age(idle)}. Reply KEEP within "
        f"{human_age(window)} (run: cct send {REAPER_TARGET} KEEP) if you still have live work "
        f"(background jobs, waiting on someone); otherwise you will be suspended "
        f"(mapping kept, resumable)."
    )


DEFAULT_SELF_AFTER = 43200  # 12h: the self-deallocate mode asks after this much idle


def self_ask_text(name: str, idle: float) -> str:
    """The self-deallocate question: the agent decides, nothing is forced.

    Agents used to refuse because they read a kill as "unreachable" and the ask as not from USER.
    The revive claim is true for a plain `cct send` (same host, relayed by the far side's own
    `cct send`, and the dashboard's send): it resumes from the kept mapping and delivers.
    """
    return (
        f"cct-reaper (the operator's standing policy): You've been idle for {human_age(idle)}. "
        f"If nothing is in progress right now, run `cct kill {name}`. Think of it as cryo sleep, "
        "not shutdown: your transcript and mapping are kept, and you are auto-revived the moment "
        "the human or any agent messages you (the message wakes you and is delivered). Waiting for "
        "someone's next message is NOT a reason to stay up. Only stay up if a job you started is "
        "still running (a build, bench, download, timer); then reply "
        f"`cct send {REAPER_TARGET} KEEP`."
    )


def self_mode(cfg: Config) -> bool:
    """CCT_REAP_SELF=on: idle agents are asked to deallocate THEMSELVES; nothing is ever killed."""
    return (cfg.env.get("CCT_REAP_SELF") or "").strip().lower() == "on"


def self_ask_due(cfg: Config, name: str, now: float, after: float) -> bool:
    """False while the last ask is younger than `after`: one ask per full idle stretch."""
    asked = load(cfg, name)["asked"]
    return asked is None or now - asked >= after


def receive(cfg: Config, sender: str, msg: str) -> int:
    """`cct send cct-reaper <msg>`: only KEEP is understood. Returns the send exit code."""
    if msg.strip().split(None, 1)[0].upper() != "KEEP":
        raise usage(f"cct send {REAPER_TARGET}: the only reply the reaper understands is KEEP")
    until = record_keep(cfg, sender)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
    print(f"cct-reaper: KEEP noted for '{sender}' — not reaped until {stamp}", file=sys.stderr)
    return 0
