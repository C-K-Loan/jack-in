"""`cct calls smoke` (plugins/calls/smoke.py), root's ticket program and the dash's check of it.

Stand-ins only: a made-up dash, caller and sudo, and every place in a temp folder. No call is made.
"""

import http.server
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest
from conftest import wait_for

from cct.config import Config
from plugins.calls import dash, nightly, oldhost, smoke, smoketicket, switch, toolsock

GIVER = Path(__file__).resolve().parent.parent / "etc" / "calls" / "cct-call-smoke-ticket"
PROOF = "ab" * 32
MINE = "c" * 16
ONE_FLEET = ("ls", "--plain", "--host", "h", "--no-subfleets", "--fleet", "calls")
GOOD = "Fleet overview: payroll and web shop. C C T L S shows zero live. The user is a n n."
OVERVIEW = {"tool": "fleet_overview", "target": "", "result": "ok"}
LS = {"tool": "cct", "cmd": "cct ls --plain --fleet calls", "result": "ok", "rc": 0}
BRIEF = {"tool": "call_brief", "target": "", "result": "ok"}
FIRST = {"tool": "fleet_overview", "target": "", "result": toolsock.FIRST}
NOTE = {"tool": "call_note", "target": "", "result": toolsock.NOT_FOR_SMOKE}
NO_LS = "the call log has no cct ls that worked in this call"
SHELL = {"tool": "shell", "cmd": "id -un", "result": "ok", "rc": 0}


# ---- the ticket
def _giver():
    loader = importlib.machinery.SourceFileLoader("cct_call_smoke_ticket", str(GIVER))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


@pytest.fixture
def give(tmp_path, monkeypatch, capsys):
    """Root's program and the dash's check, in a temp folder, with this user as root."""
    mod, path = _giver(), tmp_path / "ticket"
    assert (mod.FILE, mod.ROOT) == (smoketicket.FILE, smoketicket.ROOT) == (mod.FILE, 0)
    for m in (mod, smoketicket):
        monkeypatch.setattr(m, "FILE", str(path))
        monkeypatch.setattr(m, "ROOT", os.geteuid())
    monkeypatch.setattr(smoketicket, "used", set())

    def one():
        assert mod.main([]) == 0
        return capsys.readouterr().out.strip()

    return types.SimpleNamespace(mod=mod, path=path, one=one)


def test_a_ticket_is_taken_once(give):
    first = give.one()
    assert first not in give.path.read_text()  # whoever reads the file has no ticket
    assert give.path.stat().st_mode & 0o777 == 0o644
    assert smoketicket.take(first) == ""
    assert smoketicket.take(first) == "the ticket was used already"
    second = give.one()
    assert smoketicket.take(first) == "the ticket is not the one root gave out last"
    assert smoketicket.take(second) == ""
    assert [p.name for p in give.path.parent.iterdir()] == ["ticket"]


@pytest.mark.parametrize("ticket", [None, 5, "", "x" * 64, "ab" * 31, "ab" * 32 + "\n"])
def test_what_is_no_ticket(give, ticket):
    give.one()
    assert smoketicket.take(ticket) == "that is not a ticket"


def test_only_a_file_of_root_counts(give, monkeypatch):
    ticket = give.one()
    monkeypatch.setattr(smoketicket, "ROOT", os.geteuid() + 1)
    assert smoketicket.take(ticket) == "the ticket file is not root's"
    monkeypatch.setattr(smoketicket, "ROOT", os.geteuid())
    for mode in (0o664, 0o646):
        give.path.chmod(mode)
        assert smoketicket.take(ticket) == "the ticket file is not root's"
    give.path.chmod(0o644)
    real = give.path.rename(give.path.with_name("real"))
    give.path.symlink_to(real)
    assert smoketicket.take(ticket).startswith("there is no ticket (")
    give.path.unlink()
    os.mkfifo(give.path, 0o600)
    assert smoketicket.take(ticket) == "the ticket file is not root's"
    give.path.unlink()
    assert smoketicket.take(ticket) == "there is no ticket (No such file or directory)"


@pytest.mark.parametrize("age", [smoketicket.MAX_AGE_S + 5, -30])
def test_a_ticket_is_good_for_a_minute(give, age):
    ticket = give.one()
    made = give.path.stat().st_mtime - age
    os.utime(give.path, (made, made))
    assert smoketicket.take(ticket) == "the ticket is too old"


def test_the_ticket_program_refuses(give, monkeypatch, capsys):
    assert give.mod.main(["x"]) == 2
    monkeypatch.setattr(give.mod, "FILE", str(give.path / "no" / "ticket"))
    assert give.mod.main([]) == 1
    assert "No such file" in capsys.readouterr().err
    monkeypatch.setattr(give.mod, "ROOT", os.geteuid() + 1)
    assert give.mod.main([]) == 1
    got = capsys.readouterr()
    assert (got.out, "only root" in got.err) == ("", True)
    assert not give.path.exists()
    assert GIVER.read_text().startswith("#!/usr/bin/python3 -I\n")
    assert os.access(GIVER, os.X_OK)


# ---- one test call, with a made-up dash and caller, and a clock that only moves while it waits
class Fake:
    """The dash and the caller in one: what was asked, and what each answers."""

    def __init__(self):
        self.now, self.asked, self.sent, self.queue, self.said = 0.0, [], [], [], []
        self.first = [{"offer": "v=0"}]
        self.up = [{"up": True}]
        self.plays = [([{"played": 1, "over": 0, "got": 9}, {"sound": True}], GOOD)]
        self.ran = [[FIRST, BRIEF, OVERVIEW, {**LS, "result": "started"}, LS]]
        self.offer = (200, {"call_id": MINE, "app": "pressed", "smoke": True, "sdp": "answer"})
        self.ping = (200, {"ok": True})
        self.hangup = (200, {"ok": True, "was_active": True})
        self.state = (200, {"active": False, "outside": False})
        self.closed = self.tickets = 0

    # the dash
    def call(self, what, body=None, wait=10.0):
        self.asked.append((what, body))
        status, got = getattr(self, what)
        if what == "offer" and status == 200:
            self.write({"ev": "start"})
        if what == "ping" and status == 200:
            got = {**got, "said": list(self.said)}
        return status, got

    def write(self, *rows, **more):
        """Rows of this call, as the dash logs them."""
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.touch(0o600)
        with self.log.open("a") as f:
            for row in rows:
                f.write(json.dumps({"ts": 1, "id": MINE, "ev": "tool", **row, **more}) + "\n")

    # the caller
    def send(self, obj):
        self.sent.append(obj)
        if "answer" in obj:
            self.queue += self.up
        else:
            lines, text = self.plays.pop(0)
            self.queue += [*lines, {"text": text, "ran": self.ran.pop(0) if self.ran else ()}]

    def get(self, wait):
        if self.first:
            return self.first.pop(0)
        if (
            self.queue and isinstance(self.queue[0], dict) and "text" in self.queue[0]
        ):  # heard a little after the sound
            last = self.queue.pop(0)
            self.said += [last["text"]] if last["text"] else []
            self.write(*last["ran"])
        if self.queue:
            got = self.queue.pop(0)
            if isinstance(got, BaseException):
                raise got
            return got
        self.now += wait
        return {}

    def close(self):
        self.closed += 1

    def hangups(self):
        return [body for what, body in self.asked if what == "hangup"]


@pytest.fixture
def lab(iso, monkeypatch, capsys, tmp_path):
    fake = Fake()
    fake.cfg = Config.from_env(iso.env)
    fake.log = Path(fake.cfg.cct_dir) / "calls.jsonl"
    clock = types.SimpleNamespace(monotonic=lambda: fake.now, time=lambda: 1_000_000.5)
    monkeypatch.setattr(smoke, "time", clock)
    fake.conf = tmp_path / "press.conf"
    monkeypatch.setattr(smoke, "CONF", str(fake.conf))
    for name in ("OFF", "LIVE"):
        monkeypatch.setattr(switch, name, str(tmp_path / name))
    monkeypatch.setattr(oldhost, "HOST", str(tmp_path / "no-call-host"))
    fleets = [{"fleet": f} for f in ("payroll", "web-shop", "ann-lee", "calls")]
    monkeypatch.setattr(smoke.tools, "fleet_counts", lambda _cfg, _args: {"fleets": fleets})
    monkeypatch.setattr(smoke.tools, "agents", lambda _cfg: ["ann-lee"])
    fake.cfg.env["CCT_PLUGIN_CALLS_FLEET"] = "calls"
    monkeypatch.setattr(smoke, "Dash", lambda _cfg: fake)
    monkeypatch.setattr(smoke, "Peer", lambda _python: fake)

    def ticket():
        fake.tickets += 1
        return PROOF

    monkeypatch.setattr(smoke, "ticket", ticket)

    def run(*argv, closed=1):
        rc = switch.command(fake.cfg, ["smoke", *(argv or ("--user", "ann"))])
        got = capsys.readouterr()
        fake.out, fake.err = got.out, got.err
        assert fake.closed == closed
        return rc

    fake.run = run
    fake.every = lambda: [json.loads(ln) for ln in fake.log.read_text().splitlines()]
    fake.rows = lambda: [r for r in fake.every() if r["ev"].startswith("smoke")]
    return fake


def test_a_call_that_works(lab):
    assert lab.run() == 0
    assert lab.out.splitlines()[1:] == [
        "  ok    offer: the app's call button was pressed",
        "  ok    answer",
        "  ok    audio in",
        "  ok    reply heard",
        "  ok    tools: fleet_overview and cct ls ran in this call, no tool answered an error",
        f'        the app said: "{GOOD}"',
        "  ok    transcript: id -un: by the transcript only",
        "  ok    hang-up: the app's call has ended",
        "PASS",
    ]
    assert lab.asked[0] == ("offer", {"type": "offer", "sdp": "v=0", "smoke": PROOF})
    assert lab.hangups() == [{"call_id": MINE}]
    assert lab.sent == [{"answer": "answer"}, {"play": True}]
    assert lab.rows() == [{"ts": 1_000_000, "ev": "smoke", "ok": True}]
    assert lab.log.stat().st_mode & 0o777 == 0o600


def fail(lab, step, why, more=""):
    """It failed there, for that reason. The call log has the reason, only the terminal `more`."""
    assert lab.run() == 1
    assert lab.out.splitlines()[-1] == f"FAIL at {step}: {why}{f': {more}' if more else ''}"
    assert lab.rows()[-1] == {
        "ts": 1_000_000, "ev": "smoke", "ok": False, "step": step, "why": why,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("status", "why"), [(409, "a call is already up"), (503, "the dash refused it")]
)
def test_a_refused_offer_hangs_nothing_up(lab, status, why):
    lab.offer = (status, {"error": "it says so"})  # the call that is up is a person's
    fail(lab, "offer", why, "it says so")
    assert [what for what, _ in lab.asked] == ["offer"]


def test_an_answer_without_its_id_hangs_nothing_up(lab):
    lab.offer = (200, {"app": "pressed", "smoke": True})
    lab.ping = (404, {"error": "no such call"})
    lab.up = []
    fail(lab, "answer", "the call ended", "no such call")
    assert lab.hangups() == []


@pytest.mark.parametrize("more", [{"app": "refused"}, {"smoke": None}])
def test_a_call_that_is_no_pressed_test_call_is_ended(lab, more):
    lab.offer[1].update(more)
    fail(lab, "offer", "the app's call button was not pressed for a test call")
    assert lab.hangups() == [{"call_id": MINE}]


def test_no_speech_service_is_no_result(lab):
    lab.offer = (503, {"error": "no transcript", "not_run": True})
    assert lab.run() == 2
    assert lab.err == "cct calls smoke: not run: the dash cannot make a test call: no transcript\n"
    assert not lab.log.exists()


@pytest.mark.parametrize(
    ("first", "why"), [({"end": "aiortc is not here"}, "aiortc is not here"), ({}, "made no offer")]
)
def test_a_caller_that_cannot_start_asks_for_no_ticket(lab, first, why):
    lab.first = [first]
    assert lab.run() == 2
    assert why in lab.err
    assert (lab.tickets, lab.asked) == (0, [])


def test_no_connection(lab):
    lab.up = []
    fail(lab, "answer", "no connection within 15 s")
    assert lab.now == smoke.UP_S
    assert ("ping", {"call_id": MINE}) in lab.asked  # the lease is kept meanwhile
    assert lab.hangups() == [{"call_id": MINE}]


def test_the_caller_stops(lab):
    lab.up = [{"end": "ValueError: odd"}]
    fail(lab, "answer", "the test's caller stopped", "ValueError: odd")


@pytest.mark.parametrize(
    ("lines", "step", "why"),
    [
        ([], "audio in", "the clip was not played"),
        ([{"played": 1, "over": 0, "got": 0}], "audio in", "no sound frames came back"),
        ([{"played": 1, "over": 0, "got": 9}], "reply heard", "the app said nothing"),
        ([{"played": 1, "over": 99, "got": 9}, {"sound": True}], "reply heard", "sound came while"),
        ([{"played": 1, "over": 0, "got": 9}, {"sound": True}], "transcript", "gave no text"),
    ],
)
def test_no_reply(lab, lines, step, why):
    lab.plays = [(lines, ""), (lines, "")]
    lab.ran = lab.ran if step == "transcript" else []
    assert lab.run() == 1
    assert lab.out.splitlines()[-1].startswith(f"FAIL at {step}: ")
    assert why in lab.out
    assert lab.now < 90  # under the dash's own limit for a test call
    assert lab.hangups() == [{"call_id": MINE}]


HEARD = [{"played": 1, "over": 0, "got": 9}, {"sound": True}]


def test_a_reply_without_the_results_is_shown_and_not_kept(lab):
    lab.plays = [(HEARD, "I can not\x1b[2J hear you.")]
    why = "the reply does not have the result of fleet_overview, cct ls, id -un"
    fail(lab, "transcript", why)
    assert 'the app said: "I can not[2J hear you."' in lab.out
    assert "hear you" not in lab.log.read_text()
    assert lab.now >= smoke.TALK_S  # it had all the time there is


def test_one_missing_result_fails(lab):
    lab.plays = [(HEARD, GOOD.replace("a n n", "bob"))]
    fail(lab, "transcript", "the reply does not have the result of id -un")


def test_our_shell_proves_the_user(lab):
    lab.ran[0].append(SHELL)
    assert lab.run() == 0
    assert "  ok    transcript: id -un: our shell ran it" in lab.out


def test_the_clip_is_played_again_when_nothing_happens(lab):
    lab.plays = [([{"played": 1, "over": 0, "got": 9}], ""), *lab.plays]
    lab.ran = [[], *lab.ran]
    assert lab.run() == 0
    assert lab.sent.count({"play": True}) == 2


def test_an_app_that_works_silently_is_not_asked_again(lab):
    lab.plays = [([{"played": 1, "over": 0, "got": 9}], "")]
    fail(lab, "reply heard", "the app said nothing")
    assert lab.sent.count({"play": True}) == 1


def test_our_own_clip_is_no_reply(lab):
    own = "Please test your tools. Run fleet overview."
    lab.plays = [(HEARD, own), (HEARD, own)]
    assert lab.run() == 1
    assert "FAIL at reply heard: sound came while the clip played" in lab.out


def test_the_words_of_before_do_not_count(lab):
    lab.said = [GOOD]
    lab.up = [{"odd": 1}, {"up": True}]  # one ping, which brings them
    lab.plays = [(HEARD, "Hello.")]
    assert lab.run() == 1
    assert "FAIL at transcript" in lab.out


@pytest.mark.parametrize(
    ("ran", "why", "more"),
    [
        ([OVERVIEW, {**LS, "rc": 2}], "cct answered an error", "exit 2"),
        ([{**OVERVIEW, "result": "no call"}], "fleet_overview answered an error", "no call"),
        ([OVERVIEW, LS, NOTE], "call_note answered an error", toolsock.NOT_FOR_SMOKE),
        ([FIRST, OVERVIEW, LS], "fleet_overview answered an error", toolsock.FIRST),
        ([OVERVIEW, LS, FIRST], "fleet_overview answered an error", toolsock.FIRST),
        ([LS], "the call log has no fleet_overview that worked in this call", ""),
        ([OVERVIEW], NO_LS, ""),
        ([OVERVIEW, {**LS, "result": "started"}], NO_LS, ""),
    ],
)
def test_a_tool_that_did_not_work_fails_also_when_the_reply_is_good(lab, ran, why, more):
    lab.ran = [ran]
    if more == toolsock.FIRST and ran[-1] is FIRST:
        lab.plays = [(HEARD, "Hello.")]  # it is the last row until the end
    fail(lab, "tools", why, more)
    assert lab.hangups() == [{"call_id": MINE}]


def test_good_words_without_a_single_tool_row_fail(lab):
    lab.ran = [[]]  # the app talks, and nothing of it reached the tools
    fail(lab, "tools", "the call log has no fleet_overview that worked in this call")
    assert lab.hangups() == [{"call_id": MINE}]


def test_the_app_says_that_a_tool_did_not_work(lab):
    lab.plays = [(HEARD, GOOD + " But the fleet overview tool returned an error.")]
    fail(lab, "transcript", "the app says that fleet_overview did not work")


def test_rows_of_another_call_and_of_before_the_start_prove_nothing(lab):
    lab.write(OVERVIEW, LS)  # as if an earlier call had this id
    lab.ran = []
    lab.up = [{"up": True}]
    real = lab.call

    def call(what, body=None, wait=10.0):
        if what == "offer":
            lab.write(OVERVIEW, LS)  # of this call, but ahead of its start
        return real(what, body, wait)

    lab.call = call
    lab.write(OVERVIEW, LS, id="d" * 16)
    fail(lab, "tools", "the call log has no fleet_overview that worked in this call")


@pytest.mark.parametrize("where", ["offer", "ping"])
def test_an_app_that_does_not_reach_the_tools(lab, where):
    getattr(lab, where)[1]["tools_error"] = "somebody answers"
    fail(lab, "tools", "the app's fleet tools do not work in this call", "somebody answers")
    assert lab.hangups() == [{"call_id": MINE}]


def test_a_log_that_cannot_be_read(lab, monkeypatch):
    def broken(*_a):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(smoke.smokeproof, "rows", broken)
    fail(lab, "reply heard", "the call log cannot be read", "Input/output error")


# ---- what the reply must have
@pytest.mark.parametrize("argv", [["x"], ["--user"], ["--user", "A b"], ["--user", "a", "b"]])
def test_odd_arguments(lab, argv):
    with pytest.raises(smoke.usage("x").__class__, match="usage: cct calls smoke"):
        lab.run(*argv)


def test_without_a_user_there_is_no_test(lab):
    assert switch.command(lab.cfg, ["smoke"]) == 2
    assert (lab.tickets, lab.asked, lab.closed) == (0, [], 0)
    for bad in ("[press]\nuser = A b\n", "[press]\nend = 1,2\n", "user = ann\n", "\0"):
        lab.conf.write_text(bad)
        assert switch.command(lab.cfg, ["smoke"]) == 2
    lab.conf.write_text("[press]\nuser = ann\n")
    assert switch.command(lab.cfg, ["smoke"]) == 0


def test_on_an_old_host_the_apps_shell_is_the_dashs(lab, monkeypatch):
    lab.conf.write_text("[press]\nuser = voice\n")
    monkeypatch.setattr(oldhost, "there", lambda: True)
    monkeypatch.setattr(oldhost, "dash_user", lambda: "ann")
    assert smoke.expected(lab.cfg, "")[0] == "ann"
    assert smoke.expected(lab.cfg, "bob")[0] == "bob"
    monkeypatch.setattr(oldhost, "dash_user", lambda: "")
    with pytest.raises(smoke.NotRunError, match="has no owner with a plain name"):
        smoke.expected(lab.cfg, "")
    monkeypatch.setattr(oldhost, "there", lambda: False)
    assert smoke.expected(lab.cfg, "")[0] == "voice"


def test_without_a_telling_fleet_there_is_no_test(lab, monkeypatch):
    fleets = {"fleets": [{"fleet": f} for f in ("ann-lee", "calls", "cct", "ab")]}
    monkeypatch.setattr(smoke.tools, "fleet_counts", lambda _cfg, _args: fleets)
    assert lab.run("--user", "ann", closed=0) == 2
    assert "no fleet has a name that proves fleet_overview" in lab.err


def test_the_names_a_call_may_know_of(iso):
    assert list(smoke.tools.agents(Config.from_env(iso.env))) == []


# ---- the nightly test
@pytest.fixture
def night(lab, monkeypatch):
    lab.conf.write_text("[press]\nuser = ann\n")
    lab.today, lab.posted = "2026-01-01", []
    clock = types.SimpleNamespace(
        time=lambda: 0, localtime=lambda _t: 0, strftime=lambda *_a: lab.today
    )
    monkeypatch.setattr(nightly, "time", clock)

    def post(_cfg, _world, kind, text, **more):
        lab.posted.append((kind, text, more["high"]))

    monkeypatch.setattr("cct.items.post", post)
    stdin = types.SimpleNamespace(readline=lambda _n: PROOF + "\n")
    monkeypatch.setattr(smoke.sys, "stdin", stdin)

    def run(closed=1):
        lab.closed = 0
        lab.first = [{"offer": "v=0"}]
        lab.up, lab.queue, lab.said = [{"up": True}], [], []
        return lab.run("--nightly", closed=closed)

    lab.nightly = run
    return lab


def test_a_good_night_uses_roots_ticket_and_prints_no_words(night):
    assert night.nightly() == 0
    assert night.tickets == 0  # no sudo
    assert night.asked[0][1]["smoke"] == PROOF
    assert "payroll" not in night.out + night.err
    assert night.out.splitlines()[-1] == "PASS"
    assert (night.posted, night.rows()[-1]["ok"]) == ([], True)


def test_a_night_that_fails_is_told_once_without_words(night):
    for _ in range(2):
        night.plays, night.ran = [(HEARD, "Secret words.")], [[{**OVERVIEW, "result": "odd text"}]]
        assert night.nightly() == 1
        for said in (night.out, night.err, night.log.read_text().split("smoke")[-1]):
            assert "Secret" not in said
            assert "odd text" not in said
    [(kind, text, high)] = night.posted
    assert (kind, high) == ("fyi", True)
    assert "FAIL at tools: fleet_overview answered an error." in text
    night.plays, night.ran = [(HEARD, GOOD)], [[OVERVIEW, LS]]
    assert night.nightly() == 0
    night.plays, night.ran = [(HEARD, "x")], [[{**OVERVIEW, "result": "odd text"}]]
    assert night.nightly() == 1
    assert len(night.posted) == 2  # it was right in between


def test_a_night_without_a_ticket_is_told(night, monkeypatch):
    monkeypatch.setattr(smoke.sys, "stdin", types.SimpleNamespace(readline=lambda _n: ""))
    for _ in range(2):
        assert night.nightly() == 2
    assert [what for what, _ in night.asked] == []
    assert len(night.posted) == 1
    assert "not run: no ticket from root" in night.posted[0][1]
    assert night.rows()[-1]["ev"] == "smoke-skip"


@pytest.mark.parametrize(("name", "why"), [("LIVE", nightly.UP), ("OFF", nightly.OFF)])
def test_a_night_with_a_call_or_with_calls_off_is_skipped(night, name, why):
    Path(getattr(switch, name)).touch()
    assert night.nightly(closed=0) == 0
    assert night.out == f"cct calls smoke: skipped: {why}\n"
    assert night.asked == []
    assert night.rows() == [{"ts": 1_000_000, "ev": "smoke-skip", "why": why}]
    assert night.log.stat().st_mode & 0o777 == 0o600
    assert night.posted == []


def test_a_call_that_came_first_is_a_skip_too(night):
    night.offer = (409, {"error": "a call is already up (hang it up first)"})
    assert night.nightly() == 0
    assert "skipped: a call is already up" in night.out
    assert (night.posted, night.rows()[-1]["ev"]) == ([], "smoke-skip")


def test_seven_nights_without_a_test_call_are_told_once(night):
    Path(switch.OFF).touch()
    for day in range(1, 11):
        night.today = f"2026-01-{day:02}"
        for _ in range(2):  # a deploy's run on the same day is no other night
            assert night.nightly(closed=0) == 0
        assert len(night.posted) == (day >= 7)
    [(kind, text, high)] = night.posted
    assert (kind, high) == ("fyi", False)
    assert text.startswith("No call smoke for 7 days: calls were switched off.")
    os.unlink(switch.OFF)
    assert night.nightly() == 0
    state = json.loads((Path(night.cfg.cct_dir) / "calls-smoke.json").read_text())
    assert state == {}


@pytest.mark.parametrize(
    ("ping", "why", "more"),
    [
        ((404, {"ended": "the 90 second limit"}), "the call ended", "the 90 second limit"),
        ((200, {"held": "somebody clicked"}), "the call was held", "somebody clicked"),
        ((200, {"stt_error": "busy"}), "the speech service does not work", "busy"),
    ],
)
def test_a_call_that_goes_wrong(lab, ping, why, more):
    lab.ping, lab.up = ping, []
    fail(lab, "answer", why, more)


@pytest.mark.parametrize(
    ("hangup", "state", "why"),
    [
        ((500, {"error": "broken"}), None, "the dash did not hang up: broken"),
        (
            (200, {"was_active": True, "app_error": "x"}),
            None,
            "the app's own call may still be on: x",
        ),
        ((200, {"was_active": True, "held": "a click"}), None, "the call was held: a click"),
        ((200, {"was_active": False}), None, "the call had ended before the hang-up"),
        (None, {"active": True, "outside": False}, "the dash still shows a call"),
        (None, {"active": False, "outside": True}, "the dash still shows a call"),
    ],
)
def test_a_hang_up_that_did_not_work(lab, hangup, state, why):
    lab.hangup = hangup or lab.hangup
    lab.state = (200, state) if state else lab.state
    fail(lab, "hang-up", *why.split(": "))
    assert len(lab.hangups()) == 1


def test_stopped_by_hand_hangs_up(lab):
    lab.up = [KeyboardInterrupt()]
    lab.hangup = (200, {"was_active": True, "app_error": "MAY STILL BE ON"})
    fail(lab, "answer", "stopped by hand")
    assert lab.hangups() == [{"call_id": MINE}]
    assert "the hang-up: the app's own call may still be on: MAY STILL BE ON" in lab.err


def test_stopped_before_the_offer_is_no_result(lab, monkeypatch):
    def at_the_password():
        raise KeyboardInterrupt

    monkeypatch.setattr(smoke, "ticket", at_the_password)
    assert lab.run() == 2
    assert lab.err == "cct calls smoke: not run: stopped by hand\n"
    assert lab.asked == []
    assert not lab.log.exists()


def test_stopped_while_the_dash_presses_is_a_result(lab, monkeypatch):
    def pressing(what, _body=None, _wait=10.0):
        lab.asked.append((what, _body))
        raise KeyboardInterrupt

    monkeypatch.setattr(lab, "call", pressing)
    fail(lab, "offer", "stopped by hand")
    assert lab.hangups() == []  # no id: the lease ends it


def test_a_log_that_cannot_be_written_is_said(lab, monkeypatch):
    monkeypatch.setattr(smoke, "log_of", lambda _cfg: str(lab.log.parent))
    monkeypatch.setattr(smoke.smokeproof, "rows", lambda *_a: ([], [OVERVIEW, LS]))
    assert lab.run() == 0
    assert "cannot write the call log" in lab.err


def test_status_has_the_last_test(lab, monkeypatch, tmp_path, capsys):
    for name in ("OFF", "LIVE"):
        monkeypatch.setattr(switch, name, str(tmp_path / name))
    monkeypatch.setattr(oldhost, "HOST", str(tmp_path / "no-call-host"))
    monkeypatch.setattr(switch, "SHOWN", 1)
    lab.log.parent.mkdir(parents=True, exist_ok=True)
    good = {"ts": 0, "ev": "smoke", "ok": True}
    bad = {"ts": 0, "ev": "smoke", "ok": False, "step": "offer", "why": "calls are off"}
    end = {"ts": 0, "ev": "end", "secs": 9, "why": "hung up", "smoke": True}
    for rows, want in (([end, bad, good], "PASS"), ([end, bad], "FAIL at offer: calls are off")):
        lab.log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        assert switch.command(lab.cfg, []) == 0
        said = capsys.readouterr().out.splitlines()
        [last] = [ln for ln in said if ln.startswith("last test call ") and "passed" not in ln]
        assert last.endswith(f": {want}")
        assert ("last test call that passed: never" in said) == (want != "PASS")
        assert said[-1].endswith("9 s, test call, hung up")
    skip = {"ts": 0, "ev": "smoke-skip", "why": "calls are switched off"}
    lab.log.write_text("".join(json.dumps(r) + "\n" for r in [good, bad, skip, end]))
    assert switch.command(lab.cfg, []) == 0
    said = capsys.readouterr().out.splitlines()
    assert said[-3].endswith(": calls are switched off")
    assert said[-2].startswith("last test call that passed: 19")


# ---- the parts the call is made of
@pytest.fixture
def web(iso):
    """A small web server in the dash's place."""
    got = types.SimpleNamespace(page=f'<script>const DASH_TOKEN="{"0" * 32}",B=1', asked=[])
    got.answer = (200, '{"active": false}')

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            size = int(self.headers.get("Content-Length") or 0)
            got.asked.append((self.path, dict(self.headers), self.rfile.read(size)))
            status, text = (200, got.page) if self.path == "/" else got.answer
            self.send_response(status)
            self.end_headers()
            self.wfile.write(text.encode())

        do_POST = do_GET

        def log_message(self, *_args):
            """Quiet."""

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    got.env = {**iso.env, "CCT_DASH_URL": f"http://127.0.0.1:{srv.server_address[1]}"}
    got.dash = lambda: smoke.Dash(Config.from_env(got.env))
    got.stop = lambda: (srv.shutdown(), srv.server_close())
    yield got
    got.stop()


def test_the_dash_is_asked_as_a_program_not_as_a_browser(web):
    dash = web.dash()
    assert dash.call("state") == (200, {"active": False})
    assert dash.call("ping", {"call_id": "x"}) == (200, {"active": False})
    path, headers, body = web.asked[-1]
    assert (path, json.loads(body)) == ("/api/calls/ping", {"call_id": "x"})
    assert headers["X-Dash"] == "0" * 32
    assert not {"Origin", "User-Agent", "X-Cct-Peer"} & set(headers)  # else it could register
    web.answer = (502, "<html>")
    assert dash.call("state") == (502, {"error": "HTTP 502"})
    web.answer = (200, "[1]")
    assert dash.call("state") == (200, {"error": "HTTP 200"})


def test_only_the_dash_of_this_computer(web, capsys):
    web.page = "no token"
    with pytest.raises(smoke.NotRunError, match="no token"):
        web.dash()
    for url in ("http://192.0.2.1:8765", "https://127.0.0.1"):
        web.env["CCT_DASH_URL"] = url
        with pytest.raises(smoke.NotRunError, match="not on this computer"):
            web.dash()
    web.env["CCT_DASH_URL"] = "http://127.0.0.1:1"
    assert smoke.command(Config.from_env(web.env), ["--user", "ann"]) == 2
    assert "not run: the dash does not answer: ConnectionRefusedError" in capsys.readouterr().err


def test_the_caller_is_a_process_of_its_own(tmp_path, monkeypatch):
    script = tmp_path / "peer.py"
    script.write_text(
        "import json, os, sys\n"
        "print(json.dumps({'env': sorted(os.environ), 'sid': os.getsid(0) == os.getpid()}))\n"
        "sys.stdout.flush()\n"
        "print(sys.stdin.readline())\n"
    )
    monkeypatch.setattr(smoke, "PEER", str(script))
    monkeypatch.setenv("CCT_SECRET_TEST", "must-not-reach-it")
    peer = smoke.Peer(sys.executable)
    first = peer.get(30)
    assert first["sid"] is True
    assert "CCT_SECRET_TEST" not in first["env"]
    assert peer.get(0) == {}
    peer.send({"answer": "x"})
    assert peer.get(30) == {"answer": "x"}
    assert peer.get(30) == {"end": "the test's caller stopped"}
    wait_for(lambda: peer.proc.poll() is not None)
    peer.send({"play": True})  # nobody reads it: said by the line above
    peer.close()
    with pytest.raises(smoke.NotRunError, match="caller cannot start"):
        smoke.Peer("/nonexistent")


def test_the_ticket_comes_through_sudo(tmp_path, monkeypatch):
    assert (smoke.SUDO, os.path.isabs(smoke.TICKET)) == ("/usr/bin/sudo", True)
    fake = tmp_path / "sudo"

    def sudo(body):
        fake.write_text(f'#!/bin/sh\necho "$*" > "{tmp_path}/args"\n{body}\n')
        fake.chmod(0o755)

    monkeypatch.setattr(smoke, "SUDO", str(fake))
    sudo(f"echo {PROOF}")
    assert smoke.ticket() == PROOF
    assert (tmp_path / "args").read_text() == f"-k -- {smoke.TICKET}\n"
    for body in (f"echo {PROOF}; exit 1", "echo something"):
        sudo(body)
        with pytest.raises(smoke.NotRunError, match="no ticket from root"):
            smoke.ticket()
    monkeypatch.setattr(smoke, "SUDO", str(tmp_path / "none"))
    with pytest.raises(smoke.NotRunError, match="sudo cannot start"):
        smoke.ticket()


def test_the_ticket_program_runs_as_a_script():
    r = subprocess.run([sys.executable, "-I", str(GIVER), "x"], capture_output=True, text=True)
    assert (r.returncode, r.stdout, "usage" in r.stderr) == (2, "", True)


# ---- the dash's side: no line in a chat, and its own limit
@pytest.fixture
def answered(tmp_path, monkeypatch):
    """A test call that was answered just now."""
    monkeypatch.setenv("CCT_DIR", str(tmp_path))
    gone = types.SimpleNamespace(close=lambda: None)
    proc = types.SimpleNamespace(stdin=gone, wait=lambda timeout=None: 0, poll=lambda: None)
    call = dash.Call(MINE, proc, 20.0, smoke=True)
    call.read.set()
    call.up, call.t_up = True, call.t0
    return call


def test_a_test_call_leaves_no_line_in_a_chat(answered, tmp_path):
    answered._keep(n=1, role="said", text="Acknowledged.")
    answered._keep(n=2, role="heard", text="Please answer.")
    assert answered.said() == {"said": ["Acknowledged."]}
    assert answered.hangup("hung up")
    assert answered.words == []
    [row] = [json.loads(ln) for ln in (tmp_path / "calls.jsonl").read_text().splitlines()]
    assert (row["ev"], row["smoke"]) == ("end", True)
    assert [p.name for p in tmp_path.iterdir()] == ["calls.jsonl"]


def test_a_test_call_ends_whatever_pings_come(answered):
    answered.tick()
    assert not answered.ended.is_set()
    answered.t_up -= dash.SMOKE_S
    answered.ping()
    answered.tick()
    assert answered.why == "the 90 second limit of a test call"


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        ({"fleet": "calls"}, (ONE_FLEET, "", False)),
        ({"error": "no fleet", "did_you_mean": []}, ((), "it is private", True)),
        ({"error": "not set up"}, ((), "not set up", False)),
        (OSError(2, "none"), ((), "cct does not answer", False)),
    ],
)
def test_the_ls_of_a_test_call_shows_one_fleet_of_this_computer(answer, want):
    def cct(argv, _seconds):
        assert argv[:3] == ["calls", "tool", "fleet_counts"]
        if isinstance(answer, OSError):
            raise answer
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(answer))

    keys = {"CCT_HOST": "h", "CCT_PLUGIN_CALLS_FLEET": "calls"}
    app = types.SimpleNamespace(_profile_value=lambda key: keys.get(key, ""), _cct=cct)
    args, why, not_run = dash._smoke_ls(app)
    assert (args, want[1] in why, not_run) == (want[0], True, want[2])
    keys.clear()
    assert dash._smoke_ls(app) == ((), "CCT_PLUGIN_CALLS_FLEET is not set", True)
