"""`cct calls smoke`: one real test call (docs/CALLS-BRIDGE.md, "The test call").

A WebRTC caller (smokepeer.py) calls through the dash of this computer, as the page does. It asks
the app to run three tools and to tell the results. The call log must show that the tools ran in
this call, and the answer, as the dash's speech service heard it, must have each result
(smokeproof.py). Root's one-time ticket lets the call start. It never switches calls on or off, and
it hangs up only the call it started.

The app's words are printed for a person at the terminal and stored nowhere. `--nightly` is run by
root's timer (nightly.py): its output is the system journal, so it prints no words and only the
fixed reasons. The call log gets the fixed reasons too.
"""

from __future__ import annotations

import configparser
import contextlib
import http.client
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import TYPE_CHECKING, Any

from cct import fleetview
from cct.errors import usage

from . import nightly, oldhost, smokeproof, tools

if TYPE_CHECKING:
    from cct.config import Config

SUDO = "/usr/bin/sudo"  # by its full path: a `sudo` in a folder of PATH would get the password
TICKET = "/usr/local/libexec/cct-call-smoke-ticket"
PEER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "smokepeer.py")
STEPS = ("offer", "answer", "audio in", "reply heard", "tools", "transcript", "hang-up")
OFFER_S = 60.0  # the dash gives the audio service 45 s, a start and an end press
HANGUP_S = 60.0
PEER_S = 20.0  # for the caller to start and make its offer
UP_S = 15.0  # for the connection
PLAY_S = 25.0  # for the app to be silent and the clip to be played
TALK_S = 78.0  # from the answer until the last result was said: the dash ends the call at 90
NUDGE_S = 15.0  # nothing said and no tool asked for this long after the clip: play it again
TRIES = 2
PING_S = 1.0
ECHO = 25  # pieces of 20 ms with sound from the app while the clip plays: more is no silence
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
CONF = "/etc/cct-call-press.conf"  # root's: its `user` is who the calls run as
USAGE = "usage: cct calls smoke [--user <the user the app's shell runs as>] [--nightly]"
TOKEN = re.compile(r'const DASH_TOKEN="([0-9a-f]{32})"')


class ReasonError(Exception):
    """`why` is fixed text, for every reader. `more` may hold anything: for the terminal only."""

    def __init__(self, why: str, more: object = "") -> None:
        """Say why, and what else a person at the terminal should see."""
        super().__init__(why)
        self.why, self.more = why, "".join(c for c in str(more or "") if c.isprintable())

    def text(self, quiet: bool) -> str:
        """What is printed; `quiet`: into the journal."""
        return self.why if quiet or not self.more else f"{self.why}: {self.more}"


class NotRunError(ReasonError):
    """Why the test could not be made: it says nothing about the calls."""


class StepError(ReasonError):
    """Why the step did not work."""


class Dash:
    """The dash of this computer, over its loopback address."""

    def __init__(self, cfg: Config) -> None:
        """Only a loopback address: the call host is this computer."""
        at = urllib.parse.urlsplit(fleetview.dash_url(cfg))
        if at.scheme != "http" or at.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise NotRunError("the dash is not on this computer: run it on the call host")
        self.host, self.port, self.token = at.hostname, at.port or 80, ""
        page = self.ask("GET", "/", 10.0)[1]
        if not (found := TOKEN.search(page)):
            raise NotRunError("this dash's page has no token")
        self.token = found[1]

    def ask(self, method: str, path: str, wait: float, body: Any = None) -> tuple[int, str]:
        """One request. No browser headers: the dash must not take this for the human's press."""
        con = http.client.HTTPConnection(self.host, self.port, timeout=wait)
        headers = {"Content-Type": "application/json", "X-Dash": self.token} if body else {}
        try:
            con.request(method, path, json.dumps(body) if body else None, headers)
            r = con.getresponse()
            return r.status, r.read().decode(errors="replace")
        except (OSError, http.client.HTTPException) as e:
            raise StepError("the dash does not answer", type(e).__name__) from None
        finally:
            con.close()

    def call(self, what: str, body: Any = None, wait: float = 10.0) -> tuple[int, dict[str, Any]]:
        """One of the call routes -> (status, its JSON object)."""
        status, text = self.ask("POST" if body else "GET", f"/api/calls/{what}", wait, body)
        try:
            got = json.loads(text)
        except ValueError:
            got = None
        return status, got if isinstance(got, dict) else {"error": f"HTTP {status}"}


class Peer:
    """The caller, a process of its own (smokepeer.py)."""

    def __init__(self, python: str) -> None:
        """Start it. A session of its own: Ctrl-C is for this program, which then hangs up."""
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG")}
        try:
            self.proc = subprocess.Popen(
                [python, "-I", PEER],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=env,
                start_new_session=True,
            )
        except OSError as e:
            raise NotRunError("the test's caller cannot start", f"{python}: {e.strerror}") from None
        self.lines: queue.Queue[dict[str, Any]] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for ln in self.proc.stdout or ():
            with contextlib.suppress(ValueError):  # a line cut off by its end
                self.lines.put(json.loads(ln))
        self.lines.put({"end": "the test's caller stopped"})

    def send(self, obj: dict[str, Any]) -> None:
        """One line; a caller that is gone says so on its own output."""
        assert self.proc.stdin is not None  # noqa: S101 -- a pipe, see __init__
        with contextlib.suppress(OSError):
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()

    def get(self, wait: float) -> dict[str, Any]:
        """The next line, {} when none came in time."""
        try:
            return self.lines.get(timeout=wait)
        except queue.Empty:
            return {}

    def close(self) -> None:
        """End it: only the process started here."""
        self.proc.kill()
        self.proc.wait()


def ticket() -> str:
    """A ticket from root's program. sudo asks the person at the terminal, each time."""
    # -k: it neither uses nor leaves a kept password, which an agent of this user could use
    try:
        r = subprocess.run(
            [SUDO, "-k", "--", TICKET], stdout=subprocess.PIPE, text=True, check=False
        )
    except OSError as e:
        raise NotRunError("sudo cannot start", f"{SUDO}: {e.strerror}") from None
    return a_ticket("" if r.returncode else r.stdout)


def a_ticket(text: str) -> str:
    """The ticket in what root's program printed."""
    got = text.strip()
    if not re.fullmatch(r"[0-9a-f]{64}", got):
        raise NotRunError("no ticket from root (sudo refused, or its program is not installed)")
    return got


def first_offer(peer: Peer) -> str:
    """The caller's offer. It comes before the ticket, so a missing aiortc asks for no password."""
    got = peer.get(PEER_S)
    if "offer" not in got:
        raise NotRunError("the test's caller made no offer", got.get("end"))
    return str(got["offer"])


class Smoke:
    """One test call. `step` is where it is, `call_id` the call it may hang up."""

    def __init__(self, dash: Dash, peer: Peer, log: str, user: str, fleets: list[str]) -> None:
        """Nothing is asked yet. `log`: the call log; `user`, `fleets`: what the reply must have."""
        self.dash, self.peer, self.log = dash, peer, log
        self.user, self.fleets = user, fleets
        self.quiet = False  # the output is the journal: no word of the app, no error text
        self.step, self.call_id = STEPS[0], ""
        self.asked = False  # the offer was sent: from here on there is a result
        self.busy = False  # refused because a call is up
        self.said: list[str] = []
        self.text = ""  # the reply
        self.at = 0  # where the log ended before this call
        self.until = 0.0

    def passed(self, more: str = "") -> None:
        """This step is done, on to the next."""
        print(f"  ok    {self.step}{f': {more}' if more else ''}", flush=True)
        at = STEPS.index(self.step) + 1
        self.step = STEPS[at] if at < len(STEPS) else ""

    def offer(self, sdp: str, proof: str) -> str:
        """Start the call -> the answer. Without its id nothing is hung up: the lease does it."""
        body = {"type": "offer", "sdp": sdp, "smoke": proof}
        with contextlib.suppress(OSError):  # no log yet
            self.at = os.path.getsize(self.log)
        self.asked = True
        status, got = self.dash.call("offer", body, OFFER_S)
        why = got.get("error") or f"HTTP {status}"
        if got.get("not_run"):
            raise NotRunError("the dash cannot make a test call", why)
        self.busy = status == 409
        if status != 200:
            raise StepError("a call is already up" if self.busy else "the dash refused it", why)
        self.call_id = str(got.get("call_id") or "")
        if got.get("app") != "pressed" or got.get("smoke") is not True:
            raise StepError("the app's call button was not pressed for a test call")
        self.reachable(got)
        return str(got.get("sdp"))

    def reachable(self, got: dict[str, Any]) -> None:
        """Raise when the dash says that the app's questions do not reach it."""
        if got.get("tools_error"):
            self.step = "tools"
            raise StepError("the app's fleet tools do not work in this call", got["tools_error"])

    def ping(self) -> None:
        """Keep the call, and hear how it goes."""
        status, got = self.dash.call("ping", {"call_id": self.call_id})
        if status != 200:
            raise StepError("the call ended", got.get("ended") or got.get("error"))
        if got.get("held"):
            raise StepError("the call was held", got["held"])
        if got.get("stt_error"):
            raise StepError("the speech service does not work", got["stt_error"])
        self.reachable(got)
        self.said = [str(line) for line in got.get("said") or []]

    def wait(self, key: str, seconds: float) -> dict[str, Any]:
        """The caller's next line that has `key` -> it, or {} after `seconds`. The call is kept."""
        stop = time.monotonic() + seconds
        while (left := stop - time.monotonic()) > 0:
            got = self.peer.get(min(PING_S, left))
            if "end" in got:
                raise StepError("the test's caller stopped", got["end"])
            if key in got:
                return got
            self.ping()
        return {}

    def ran(self, *, over: bool = False) -> tuple[int, set[str]]:
        """(how many tool rows this call has, what worked) -> raises when a tool did not work."""
        try:
            every, after = smokeproof.rows(self.log, self.at, self.call_id)
        except OSError as e:
            raise StepError("the call log cannot be read", e.strerror) from None
        if bad := smokeproof.tool_error(every, over=over):
            self.step = "tools"
            raise StepError(f"{bad[0]} answered an error", bad[1])
        return len(every), smokeproof.worked(after)

    def listen(self, again: bool) -> str:
        """Play the clip and wait for the results -> "", or why this playing gave none."""
        self.peer.send({"play": True})
        played = self.wait("played", PLAY_S)
        if not played:
            raise StepError("the clip was not played")
        if self.step == "audio in":
            if not played["got"]:
                raise StepError("no sound frames came back from the call")
            self.passed()
        before, begun, sound = len(self.said), time.monotonic(), False
        if played["over"] > ECHO:
            return "echo"
        asked = self.ran()[0]
        while time.monotonic() < self.until:
            sound = bool(self.wait("sound", PING_S)) or sound
            self.text = " ".join(self.said[before:])
            if smokeproof.OWN.search(self.text):
                return "echo"
            rows, worked = self.ran()
            if sound and {"fleet_overview", "cct ls"} <= worked and not self.lost():
                break
            quiet = not sound and rows == asked
            if again and quiet and time.monotonic() - begun >= NUDGE_S:
                break
        return "" if sound else "silence"

    def lost(self) -> list[str]:
        """The tools whose result was not said."""
        return smokeproof.missing(self.text, self.fleets, self.user)

    def talk(self) -> None:
        """Ask for the three results, twice at most -> raises when one is not there."""
        for left in reversed(range(TRIES)):
            how = self.listen(left > 0)
            if not how or time.monotonic() >= self.until:
                break
        worked = self.ran(over=True)[1]
        if how == "echo":
            raise StepError("sound came while the clip played: our own clip may be coming back")
        if how:
            raise StepError("the app said nothing")
        self.passed()
        for name in ("fleet_overview", "cct ls"):
            if name not in worked:
                self.show()
                raise StepError(f"the call log has no {name} that worked in this call")
        self.passed("fleet_overview and cct ls ran in this call, no tool answered an error")
        if not self.text:
            raise StepError("the speech service gave no text")
        self.show()
        if bad := smokeproof.refusal(self.text):
            raise StepError(f"the app says that {bad} did not work")
        if lost := self.lost():
            raise StepError(f"the reply does not have the result of {', '.join(lost)}")
        own = "id -un" in worked
        self.passed(f"id -un: {'our shell ran it' if own else 'by the transcript only'}")

    def show(self) -> None:
        """What the app said, for the person at the terminal only."""
        if self.text and not self.quiet:
            said = "".join(c for c in self.text if c.isprintable())[:600]
            print(f'        the app said: "{said}"')

    def hang_up(self) -> None:
        """End our own call and look that it is over -> raises when the app may still be in it."""
        status, got = self.dash.call("hangup", {"call_id": self.call_id}, HANGUP_S)
        self.call_id = ""
        if status != 200:
            raise StepError("the dash did not hang up", got.get("error"))
        for key, why in (
            ("app_error", "the app's own call may still be on"),
            ("held", "the call was held"),
        ):
            if got.get(key):
                raise StepError(why, got[key])
        if not got.get("was_active"):
            raise StepError("the call had ended before the hang-up")
        now = self.dash.call("state")[1]
        if now.get("active") is not False or now.get("outside") is not False:
            raise StepError("the dash still shows a call")

    def run(self, sdp: str, proof: str) -> None:
        """All the steps, in their order."""
        answer = self.offer(sdp, proof)
        self.until = time.monotonic() + TALK_S
        self.passed("the app's call button was pressed")
        self.peer.send({"answer": answer})
        if not self.wait("up", UP_S):
            raise StepError(f"no connection within {UP_S:.0f} s")
        self.passed()
        self.talk()
        self.hang_up()
        self.passed("the app's call has ended")


def record(cfg: Config, row: dict[str, Any]) -> None:
    """One row in the call log. Never what was said."""
    try:
        fd = os.open(log_of(cfg), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps({"ts": int(time.time()), **row}) + "\n")
    except OSError as e:
        print(f"cct calls smoke: cannot write the call log: {e.strerror}", file=sys.stderr)


def log_of(cfg: Config) -> str:
    """The call log."""
    return os.path.join(cfg.cct_dir, "calls.jsonl")


def options(argv: list[str]) -> tuple[str, bool]:
    """-> (the user of --user or "", whether --nightly is there)."""
    left = list(argv)
    if night := "--nightly" in left:
        left.remove("--nightly")
    if left and (len(left) != 2 or left[0] != "--user" or not USER.fullmatch(left[1])):
        raise usage(USAGE)
    return (left[1] if left else ""), night


def user_of_calls() -> str:
    """The `user` of root's config, "" without one."""
    conf = configparser.ConfigParser(interpolation=None)
    try:
        conf.read(CONF, encoding="utf-8")
        return conf.get("press", "user", fallback="")
    except (configparser.Error, ValueError):
        return ""


def expected(cfg: Config, user: str) -> tuple[str, list[str]]:
    """(the user `id -un` must give, fleets that prove fleet_overview) -> raises without them."""
    old = oldhost.there()  # there the app's shell is the dash's
    user = user or (oldhost.dash_user() if old else user_of_calls())
    if not USER.fullmatch(user):
        why = (
            f"{oldhost.DASH} has no owner with a plain name"
            if old
            else f"{CONF} has no plain `user`"
        )
        raise NotRunError(f"no user that id -un must give: {why}")
    names = [row["fleet"] for row in tools.fleet_counts(cfg, {})["fleets"]]
    others = (*tools.agents(cfg), str(cfg.env.get("CCT_PLUGIN_CALLS_FLEET") or ""))
    fleets = smokeproof.telling(names, others)
    if not fleets:
        raise NotRunError("no fleet has a name that proves fleet_overview")
    return user, fleets


def command(cfg: Config, argv: list[str]) -> int:
    """0 = PASS or a night that is skipped, 1 = FAIL, 2 = the test could not be made."""
    user, night = options(argv)
    if night and (why := nightly.busy()):
        return nightly.skipped(cfg, why)
    try:
        dash = Dash(cfg)
        user, fleets = expected(cfg, user)
        peer = Peer(cfg.env.get("CCT_PLUGIN_CALLS_PYTHON") or sys.executable)
    except ReasonError as e:
        return not_run(cfg, e, night)
    smoke, step, bad = Smoke(dash, peer, log_of(cfg), user, fleets), "", StepError("")
    smoke.quiet = night
    try:
        sdp = first_offer(peer)
        proof = a_ticket(sys.stdin.readline(100)) if night else ticket()
        print("cct calls smoke: one test call, up to two minutes", flush=True)
        smoke.run(sdp, proof)
    except NotRunError as e:
        return not_run(cfg, e, night)
    except StepError as e:
        step, bad = smoke.step, e
    except KeyboardInterrupt:
        if not smoke.asked:
            return not_run(cfg, NotRunError("stopped by hand"), night)
        step, bad = smoke.step, StepError("stopped by hand")
    finally:
        if smoke.call_id:
            try:
                smoke.hang_up()
            except StepError as e:
                print(f"  the hang-up: {e.text(night)}", file=sys.stderr)
        peer.close()
    if night and smoke.busy:
        return nightly.skipped(cfg, bad.why)
    record(cfg, {"ev": "smoke", "ok": not step, **({"step": step, "why": bad.why} if step else {})})
    print(f"FAIL at {step}: {bad.text(night)}" if step else "PASS")
    if night:
        nightly.ended(cfg, f"FAIL at {step}: {bad.why}" if step else "")
    return 1 if step else 0


def not_run(cfg: Config, e: ReasonError, night: bool) -> int:
    """Say that there was no test, at night also in the Inbox."""
    print(f"cct calls smoke: not run: {e.text(night)}", file=sys.stderr)
    if night:
        record(cfg, {"ev": "smoke-skip", "why": f"not run: {e.why}"})
        nightly.not_run(cfg, e.why)
    return 2
