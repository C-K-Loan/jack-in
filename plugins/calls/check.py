"""`cct calls check [--alert]`: would the next call find the app's buttons? No call, no click.

`cct-call-press check` looks at the app's display with the rule the real presses use and has no way
to click. This module says what each answer means on the page the app shows now: most pictures can
be on the screen only on one page. An app that is signed out is said as that, not as wrong pictures:
the helper knows the sign-in page by its picture `signin`; without that picture, a page on which
nothing is right counts as signed out while the keyring that holds the sign-in is locked.

On a call host that was not migrated (oldhost.py) the app's display and its keyring are another
user's. There this asks with the file ASK, a unit of that user runs the helper, and LOOK has the
answer.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import TYPE_CHECKING, Any

from cct.errors import usage
from cct.jsonio import read_json, write_json_atomic

from . import oldhost, switch

if TYPE_CHECKING:
    from cct.config import Config

PRESS = "/usr/local/libexec/cct-call-press"
ASK = "/var/lib/cct-call/ask/check"  # ASK and LOOK: only on a host of oldhost.py
LOOK = "/run/cct-call/host/check.json"  # the output of its last `cct-call-press check`
WAIT_S = 25.0  # more than the helper's own deadline (15 s)
KEYRING = [  # whether the login keyring is locked; asks for no secret and starts no service
    *("busctl", "--user", "--auto-start=no", "get-property", "org.freedesktop.secrets"),
    *("/org/freedesktop/secrets/collection/login", "org.freedesktop.Secret.Collection", "Locked"),
]
AHEAD_S = 5.0  # an answer of LOOK from further in the future is none
SETTLED_S = 60  # a call this old has its End button on the screen
ENDS = ("end_bar", "end", "end_empty")
NAMES = ("newchat", "empty", "composer", *ENDS)
MUST = ("newchat", "empty", "composer", "end")  # the other two are optional in the helper's config
MATCH, NO_MATCH, WRONG, HIDDEN = "MATCH", "NO MATCH", "WRONG MATCH", "NOT SHOWN"
SIGNED_OUT = "SIGNED OUT"
BAD = (NO_MATCH, WRONG, SIGNED_OUT)
ITSELF = "the check itself"
APP = "the app"
SIGN_IN = (
    "sign in on the app's display"
    ' (docs/CALLS-BRIDGE.md, "Signing in"); until then every call fails'
)
SENDER = "cct calls check"
USAGE = "usage: cct calls check [--alert]"

Rows = list[tuple[str, str, str]]  # name, verdict, why


def _live() -> float | None:
    """Since when a call is up, or None."""
    since = (read_json(switch.LIVE) or {}).get("since")
    return float(since) if isinstance(since, int) else None


def _plain(text: object) -> str:
    """Text of the helper: one short line without control characters."""
    return re.sub(r"[^ -~]", "?", str(text))[:200]


def _run(argv: list[str]) -> str:
    """What the program prints; it may fail, and then says why in there."""
    done = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=WAIT_S, check=False
    )
    return done.stdout


def _ask_the_unit() -> dict[str, Any]:
    """Have the user of the calls look now -> what the helper says, or {"error": why not}."""
    asked = time.time()
    try:
        with open(ASK, "w", encoding="utf-8") as f:
            f.write(f"{asked}\n")  # closing it after a write is what starts the unit
    except OSError as e:
        return {"error": f"cannot ask for a look: {ASK}: {e.strerror}"}
    stop = time.monotonic() + WAIT_S
    while time.monotonic() < stop:
        said = read_json(LOOK)  # half written: None, and the next round has it all
        at = said.get("at") if isinstance(said, dict) else None
        if (
            isinstance(said, dict)
            and isinstance(at, float)
            and asked <= at <= time.time() + AHEAD_S
        ):
            return said
        time.sleep(0.2)
    return {"error": "nobody looked: the check unit of the user of the calls gave no answer"}


def _ask() -> dict[str, Any]:
    """Look now -> what the helper says, or {"error": why there is no answer}."""
    if oldhost.there():
        return _ask_the_unit()
    try:
        said = json.loads(_run([PRESS, "check"]))
    except subprocess.TimeoutExpired:
        return {"error": "the press helper did not finish"}
    except OSError as e:
        return {"error": f"cannot run {PRESS}: {e.strerror}"}
    except ValueError:
        said = None
    return said if isinstance(said, dict) else {"error": "the press helper gave no answer"}


def _keyring_locked() -> bool:
    if oldhost.there():  # the app's keyring is not this user's
        return False
    try:
        return _run(KEYRING).strip() == "b true"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _signed_out(said: dict[str, Any], call: str) -> str:
    """Why the app counts as signed out, or ""."""
    refs = said["refs"]
    if refs.get("signin", {}).get("ok"):
        return "it shows its sign-in page"
    nothing = said["bare"] and not any(one["ok"] for one in refs.values())
    if nothing and call == "none" and _keyring_locked():
        return "it shows none of its pages, and the keyring with its sign-in is locked"
    return ""


def _detail(name: str, one: dict[str, Any]) -> str:
    """The score and the place, as far as the answer has them."""
    out = []
    if isinstance(one.get("off"), float):
        need = "must be 0" if name == "empty" else "2% may"
        out.append(f"{one['off']:.2%} of the pixels differ, {need}")
    at = one.get("at")
    if isinstance(at, list) and len(at) == 2:
        reach = ", up to 40 pixels above and below" if name == "newchat" and not one["ok"] else ""
        out.append(_plain(f"at {at[0]},{at[1]}{reach}"))
    if one.get("why"):
        out.append(_plain(one["why"]))
    return "; ".join(out)


def judge(said: dict[str, Any], call: str) -> Rows:
    """What each picture's answer means. `call`: "none", "up", or "moving" (begins or ends now).

    A page with a name is a chat: the empty page's pictures cannot be there, and must not be. A page
    without one is taken for the empty page. After a call without a word it may be a chat; then this
    says NO MATCH though nothing is wrong.
    """
    refs, rows = said["refs"], []
    fresh = refs["empty"]["ok"] and refs["composer"]["ok"]  # a call would start right here
    ends = [n for n in ENDS if n in refs and refs[n]["ok"]]
    for name in NAMES:
        if name not in refs:
            continue
        ok, why = bool(refs[name]["ok"]), _detail(name, refs[name])
        if name == "newchat":
            verdict = MATCH if ok else NO_MATCH
            if not ok and (call == "moving" or (said["bare"] and (call == "up" or fresh))):
                verdict, why = (
                    HIDDEN,
                    "a new chat page draws it as chosen, and no call needs it there",
                )
        elif call == "moving":
            verdict, why = HIDDEN, "a call begins or ends just now"
        elif name in ENDS and call == "up":
            verdict = MATCH if ok else HIDDEN if ends else NO_MATCH
            why = why if verdict != HIDDEN else "the End button is in another place"
        elif name in ENDS:
            verdict = WRONG if ok else HIDDEN
            why = "an End button without a call" if ok else "only during a call"
        elif call == "up":
            verdict, why = HIDDEN, "only on the empty new chat page"
        elif said["bare"]:
            verdict = MATCH if ok else NO_MATCH
        elif name == "empty" and ok:
            verdict, why = WRONG, "a chat shows it too: a call could start in an old chat"
        else:
            verdict, why = HIDDEN, "only on the empty new chat page"
        rows.append((name, verdict, why))
    return rows


def _sound(said: dict[str, Any]) -> bool:
    """Whether the answer has the shape of an answer."""
    refs = said.get("refs")
    return (
        isinstance(said.get("bare"), bool)
        and isinstance(refs, dict)
        and set(MUST) <= set(refs) <= {*NAMES, "signin"}
        and all(isinstance(one, dict) and isinstance(one.get("ok"), bool) for one in refs.values())
    )


def look() -> Rows:
    """One look at the app, judged."""
    before = _live()
    said = _ask()
    after = _live()
    if "error" in said:
        return [(ITSELF, NO_MATCH, _plain(said["error"]))]
    if not _sound(said):
        return [(ITSELF, NO_MATCH, "the answer is not one of this helper's version")]
    if before is None and after is None:
        call = "none"
    else:
        old = before == after and before is not None and time.time() - before >= SETTLED_S
        call = "up" if old else "moving"
    if why := _signed_out(said, call):
        return [(APP, SIGNED_OUT, f"{why}: {SIGN_IN}")]
    return judge(said, call)


def _alert(cfg: Config, state: dict[str, Any], rows: Rows) -> None:
    """One inbox item per failure: said once, and again only after it was right in between.

    A picture that is not on the screen now is not right again: its failure stays said.
    """
    bad = {name: v for name, v, _ in rows if v in BAD}
    told = {n: v for n, v in state["told"].items() if (n, v) not in _over(rows)}
    new = [name for name, v in bad.items() if told.get(name) != v]
    if new:
        from cct import items
        from cct.resolve import World

        lines = [f"{n}: {v} ({why})" for n, v, why in rows if n in bad]
        text = (
            "Voice calls will fail or are not safe to start: the Claude app no longer looks like"
            " the press helper's pictures. Nothing was clicked. Look at the app (is it signed in?),"
            ' then take new pictures (docs/CALLS-BRIDGE.md, "New pictures").\n' + "\n".join(lines)
        )
        if APP in bad:
            text = f"The Claude app for voice calls is signed out: {rows[0][2]}."
        items.post(cfg, World(cfg), "fyi", text, sender=SENDER, high=True, clip=True)
    state["told"] = {**told, **bad}


def _over(rows: Rows) -> set[tuple[str, str]]:
    """The failures these rows disprove."""
    out = {(ITSELF, NO_MATCH)}  # judged at all: the check works
    for name, verdict, _ in rows:
        if verdict == MATCH:
            out.add((APP, SIGNED_OUT))  # only a signed-in app shows any of these
            out |= {(name, NO_MATCH), (name, WRONG)}
        elif verdict == HIDDEN:
            out.add((name, WRONG))
    return out if rows[0][0] != ITSELF else set()


def _state(path: str) -> dict[str, Any]:
    """What the last checks left: when each picture last matched, and what was said."""
    raw = read_json(path)
    got = raw if isinstance(raw, dict) else {}
    return {k: got[k] if isinstance(got.get(k), dict) else {} for k in ("matched", "told")}


def command(cfg: Config, argv: list[str]) -> int:
    """`cct calls check [--alert]` -> 0 when no picture is wrong, else 1."""
    if argv not in ([], ["--alert"]):
        raise usage(USAGE)
    path = os.path.join(cfg.cct_dir, "calls-check.json")
    state, rows = _state(path), look()
    for name, verdict, detail in rows:
        why = detail
        if verdict == MATCH:
            state["matched"][name] = int(time.time())
        elif verdict == HIDDEN:
            last = state["matched"].get(name)
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else "never"
            why += f"; last matched: {when}"
        print(f"{name:<9} {verdict:<11} {why}")
    failed = sum(v in BAD for _, v, _ in rows)
    hidden = sum(v == HIDDEN for _, v, _ in rows)
    print(f"cct calls check: {failed} wrong, {hidden} not on this page, of {len(rows)}")
    if argv:
        _alert(cfg, state, rows)
    write_json_atomic(path, state)
    return 1 if failed else 0
