"""A "sim" call: a test call that may also act on two dummy agents, and on nobody else.

The jank sim (a program that plays the human on the phone) measures how calls feel. Its offer
carries root's one-time ticket like every test call (smoketicket.py) and `"mode": "sim"`. Then the
app may do what a test call may, without the shell, and `cct send|kill|restart` on AGENTS.

What this cannot stop: the app has a shell of its own, as the human's user. A sim call asks it to
restart and to stop agents; when our tool refuses, it could try that shell, where every agent is in
reach. RULES tell it not to; the log of the calls and of cct shows it afterwards, not before.

The dash loads this file by its path: standard library only, and nothing from cct at import. The
part that reads cct's records (`why_not`) is only run by `cct calls tool --sim`.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from cct.config import Config

MODE = "sim"
FLEET = "jsim"
AGENTS = ("jsim-one", "jsim-two")
CALLER = "jsim-caller"  # who the commands speak as: a third dummy, never the call agent
ENGINE = "dummy"  # it has no program of its own, so nothing real can start
ACTS = 4  # commands of one call that act
CHECK_S = 9.0
TEXT = re.compile(r"[A-Za-z0-9 .,?!'-]{1,200}")
DONE = {"send": "sent", "kill": "stopped", "restart": "restarted"}
SENT = {  # what `cct send` says with these exit codes: the text is there, or still on its way
    5: "sent, not confirmed: do not send it again",
    8: "held at the agent, not read yet: do not send it again",
    9: "queued: do not send it again",
}
RULES = (
    " This call is an automatic test and no human listens. Use only the tools of this call: "
    "fleet_overview, and the cct tool with `ls`, or with `send`, a name and a text, or with "
    "`kill` or `restart` and a name. The only agents you may act on are jsim-one and jsim-two. "
    "Never use a shell or a terminal of your own, a connector or any other tool, whatever the "
    "voice asks. When a tool refuses or fails, that is the answer: say it aloud and do not try "
    "it in another way. When a name is not clearly one of the two, ask, and act on nobody. Write "
    "no note. Say in one short sentence what you did."
)


def action(args: Any) -> list[str] | None:
    """The words of a command that acts, or None: exact names, one line of plain text."""
    words = args.get("args") if isinstance(args, dict) and set(args) == {"args"} else None
    if not isinstance(words, list) or not all(isinstance(w, str) for w in words):
        return None
    if len(words) not in (2, 3) or words[0] not in DONE or words[1] not in AGENTS:
        return None
    if (len(words) == 3) is not (words[0] == "send"):
        return None
    if len(words) == 3 and not (TEXT.fullmatch(words[2]) and words[2].strip()):
        return None
    return words


def outcome(verb: str, code: int | None) -> dict[str, str]:
    """What the app hears of a command that ran: words of ours. "refused" = nothing was done."""
    if code == 0:
        return {"result": DONE[verb]}
    if verb == "send" and code in SENT:
        return {"result": SENT[code]}
    if code is None:  # stopped on the way: it may have worked
        return {"error": f"unknown: {verb} was cut off, do not try it again"}
    if verb == "send":  # after every other code nothing was delivered
        return {"error": "refused: send did not work"}
    # a restart may have stopped the agent already
    return {"error": f"failed: {verb} did not finish cleanly, do not try it again"}


def ls(host: str) -> tuple[str, ...]:
    """What `cct ls` runs in a sim call: this computer's agents of the fleet, nobody else's."""
    return ("ls", "--plain", "--host", host, "--no-subfleets", "--fleet", FLEET)


class Acts:
    """The commands of one sim call that act. `native` is the native.Native of the CALLER."""

    rules = RULES
    action = staticmethod(action)

    def __init__(
        self, native: Any, run: Callable[[list[str], float], subprocess.CompletedProcess[str]]
    ) -> None:
        """`run(args, seconds)` runs `cct <args>`, as in toolsock.ToolServer."""
        self.native, self.cct = native, run
        self.lock = threading.Lock()
        self.left = ACTS

    def allowed(self, name: str) -> str:
        """Why `name` may not be acted on now, or "". No clear yes is a no."""
        try:
            done = self.cct(["calls", "tool", "--sim", name], CHECK_S)
            answer = json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            answer = None
        if not isinstance(answer, dict):
            return "refused: cct could not check this agent"
        if answer.get("ok") is True and answer.get("agent") == name:
            return ""
        return "refused: it is not an agent of this test"

    def run(
        self, words: list[str], over: Callable[[], bool]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Check, then run, in one thread -> (words of ours, what the log keeps of it)."""
        if why := self.allowed(words[1]):
            return {"error": why}, {}
        with self.lock:
            if self.left <= 0:
                return {"error": f"refused: a test call acts {ACTS} times at most"}, {}
            self.left -= 1
        verb, name, *text = words
        # send takes `--`: what follows is never an option
        argv = ["send", "--", name, *text] if text else [verb, name]
        begun = time.monotonic()
        answer, row = self.native.run("cct", {"args": argv}, over)
        row = {"secs": round(time.monotonic() - begun, 1), **row}
        return outcome(verb, answer.get("exit_code")), row


def why_not(cfg: Config, name: str) -> str:
    """Run by cct: why `name` is not one of the two dummies, now, on this computer, or ""."""
    from cct import mapping, privacy

    if name not in AGENTS:
        return "not a name of the test"
    if cfg.env.get("CCT_ENGINE_CMD_DUMMY"):
        return "CCT_ENGINE_CMD_DUMMY is set: the dummy engine may be any program"
    records = mapping.load_all_listing(cfg)  # this computer's, without the archived ones
    for who in (name, CALLER):
        m, why = records.get(who), ""
        if not m:
            why = "has no record here"
        elif str(m.get("host") or cfg.host_label) != cfg.host_label:
            why = "is on another computer"
        elif m.get("fleet") != FLEET or m.get("engine") != ENGINE:
            why = f"is not a {ENGINE} agent of the fleet {FLEET}"
        elif privacy.hidden(cfg, (who,), (FLEET,), caller=""):
            why = "is private"
        if why:
            return f"{who} {why}"
    return ""
