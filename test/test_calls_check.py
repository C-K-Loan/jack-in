"""`cct calls check` (plugins/calls/check.py): a made-up press helper and keyring."""

import json
import os
import subprocess
import time
import types

import pytest

from cct import items
from cct.config import Config
from cct.errors import EXIT_USAGE, CctError
from plugins.calls import check, oldhost, switch

CHAT = {"bare": False, "ok": {"newchat"}}
FRESH = {"bare": True, "ok": {"newchat", "empty", "composer"}}


@pytest.fixture
def lab(iso, tmp_path, monkeypatch):
    """`lab.says` is what the press helper finds; None: it prints nothing. No program is started."""
    monkeypatch.setattr(switch, "LIVE", str(tmp_path / "live"))
    monkeypatch.setattr(oldhost, "HOST", str(tmp_path / "no-call-host"))
    lab = types.SimpleNamespace(cfg=Config.from_env(iso.env), says=CHAT, during=None, tmp=tmp_path)
    lab.keyring, lab.ran = "b false\n", []

    def run(argv, **kw):
        lab.ran.append(argv)
        assert kw["timeout"] == check.WAIT_S
        if argv is check.KEYRING:
            out = lab.keyring
        else:
            assert argv == ["/usr/local/libexec/cct-call-press", "check"]
            if lab.during:
                lab.during()
            out = lab.says if isinstance(lab.says, Exception) else ""
            if isinstance(lab.says, dict):
                out = json.dumps(answer(lab.says))
        if isinstance(out, Exception):
            raise out
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    lab.run = lambda *argv: switch.command(lab.cfg, ["check", *argv])
    return lab


def answer(says):
    if "ok" not in says:
        return {"at": time.time(), **says}
    refs = {
        n: {"ok": n in says["ok"], "at": [5, 6], "off": 0.0 if n in says["ok"] else 0.31}
        for n in check.NAMES
    }
    return {"at": time.time(), "bare": says["bare"], "refs": refs}


def verdicts(capsys):
    """{name: verdict} of what was printed."""
    out = {}
    for ln in capsys.readouterr().out.splitlines()[:-1]:
        name = next(n for n in (*check.NAMES, check.ITSELF, check.APP) if ln.startswith(n + " "))
        rest = ln[len(name) :].lstrip()
        kinds = (check.SIGNED_OUT, check.NO_MATCH, check.WRONG, check.HIDDEN, check.MATCH)
        out[name] = next(v for v in kinds if rest.startswith(v))
    return out


def alerts(lab):
    folder = items.items_dir(lab.cfg)
    names = sorted(os.listdir(folder)) if os.path.isdir(folder) else []
    out = []
    for name in names:
        with open(os.path.join(folder, name)) as f:
            out.append(json.load(f))
    return out


def live(lab, age):
    (lab.tmp / "live").write_text(json.dumps({"since": int(time.time() - age), "pid": 7}))


def test_a_chat_page_shows_only_new_chat(lab, capsys):
    assert lab.run() == 0
    out = capsys.readouterr().out
    assert "newchat   MATCH       0.00% of the pixels differ, 2% may; at 5,6\n" in out
    assert "empty     NOT SHOWN   only on the empty new chat page; last matched: never\n" in out
    assert out.endswith("cct calls check: 0 wrong, 5 not on this page, of 6\n")


def test_the_empty_page_shows_its_pictures_and_that_is_remembered(lab, capsys):
    lab.says = FRESH
    assert lab.run() == 0
    assert list(verdicts(capsys).values()) == [check.MATCH] * 3 + [check.HIDDEN] * 3
    lab.says = CHAT
    assert lab.run() == 0
    assert f"last matched: {time.strftime('%Y-')}" in capsys.readouterr().out


def test_the_chosen_new_chat_button_is_no_failure_where_a_call_would_start(lab, capsys):
    lab.says = {"bare": True, "ok": {"empty", "composer"}}
    assert lab.run() == 0
    assert verdicts(capsys)["newchat"] == check.HIDDEN


@pytest.mark.parametrize(
    ("bare", "ok", "bad"),
    [
        (False, set(), {"newchat": check.NO_MATCH}),
        (True, {"newchat", "composer"}, {"empty": check.NO_MATCH}),
        (True, {"empty"}, {"newchat": check.NO_MATCH, "composer": check.NO_MATCH}),
        (False, {"newchat", "empty"}, {"empty": check.WRONG}),
        (False, {"newchat", "end"}, {"end": check.WRONG}),
    ],
)
def test_what_is_wrong_on_a_page(lab, capsys, bare, ok, bad):
    lab.says = {"bare": bare, "ok": ok}
    assert lab.run() == 1
    got = verdicts(capsys)
    assert {n: v for n, v in got.items() if v in (check.NO_MATCH, check.WRONG)} == bad


def test_a_failure_says_the_score_and_where_it_looked(lab, capsys):
    lab.says = {"bare": False, "ok": set()}
    lab.run()
    line = capsys.readouterr().out.splitlines()[0]
    assert "31.00% of the pixels differ, 2% may" in line
    assert "at 5,6, up to 40 pixels above and below" in line


@pytest.mark.parametrize(
    ("ok", "rc", "end"),
    [({"newchat", "end"}, 0, check.MATCH), ({"newchat"}, 1, check.NO_MATCH)],
)
def test_during_a_call_one_end_button_must_be_there(lab, capsys, ok, rc, end):
    live(lab, 600)
    lab.says = {"bare": False, "ok": ok}
    assert lab.run() == rc
    got = verdicts(capsys)
    assert (got["end"], got["empty"]) == (end, check.HIDDEN)
    assert got["end_bar"] == (check.HIDDEN if rc == 0 else check.NO_MATCH)


def test_a_call_that_begins_or_ends_proves_nothing_wrong(lab, capsys):
    lab.says = {"bare": False, "ok": set()}
    live(lab, 2)
    assert lab.run() == 0
    assert set(verdicts(capsys).values()) == {check.HIDDEN}
    live(lab, 600)
    lab.during = lambda: os.unlink(switch.LIVE)
    assert lab.run() == 0


@pytest.mark.parametrize(
    ("says", "why"),
    [
        (None, "the press helper gave no answer"),
        (
            FileNotFoundError(2, "No such file"),
            "cannot run /usr/local/libexec/cct-call-press: No such",
        ),
        (subprocess.TimeoutExpired("press", 25), "the press helper did not finish"),
        ({"error": "0 visible windows\x1b[2J"}, "0 visible windows?[2J"),
        ({"bare": True, "refs": {}}, "not one of this helper's version"),
    ],
)
def test_no_look_is_a_failure(lab, capsys, says, why):
    lab.says = says
    assert lab.run("--alert") == 1
    assert why in capsys.readouterr().out
    assert why in alerts(lab)[0]["text"]


def signin(ok):
    refs = answer({"bare": True, "ok": set()})["refs"]
    return {"bare": True, "refs": {**refs, "signin": {"ok": ok, "at": [1, 2], "off": 0.0}}}


@pytest.mark.parametrize(
    ("says", "keyring", "why"),
    [
        (signin(True), "b false\n", "it shows its sign-in page"),
        ({"bare": True, "ok": set()}, "b true\n", "the keyring with its sign-in is locked"),
        (signin(False), "b true\n", "the keyring with its sign-in is locked"),
    ],
)
def test_a_signed_out_app_is_said_as_that(lab, capsys, says, keyring, why):
    lab.says, lab.keyring = says, keyring
    for _ in range(2):  # one alert, not one an hour
        assert lab.run("--alert") == 1
        out = capsys.readouterr().out
        assert out.startswith("the app   SIGNED OUT  it shows")
        assert why in out
        assert "NO MATCH" not in out
    (one,) = alerts(lab)
    assert one["text"].startswith("The Claude app for voice calls is signed out: it shows")
    assert "sign in on the app's display" in one["text"]
    lab.says = FRESH
    assert lab.run("--alert") == 0
    lab.says = says
    lab.run("--alert")
    assert len(alerts(lab)) == 2  # signed in once in between


@pytest.mark.parametrize(
    "keyring", ["b false\n", "", FileNotFoundError(), subprocess.TimeoutExpired("busctl", 25)]
)
def test_an_open_keyring_or_none_leaves_wrong_pictures(lab, capsys, keyring):
    lab.says, lab.keyring = signin(False), keyring
    assert lab.run("--alert") == 1
    assert verdicts(capsys)["composer"] == check.NO_MATCH
    assert "Look at the app (is it signed in?)" in alerts(lab)[0]["text"]


def test_a_locked_keyring_alone_says_nothing(lab):
    lab.keyring = "b true\n"  # the app read its sign-in before
    assert lab.run() == 0
    live(lab, 2)
    lab.says = {"bare": True, "ok": set()}  # a call begins: the page is on its way
    assert lab.run() == 0
    assert check.KEYRING not in lab.ran


def test_a_place_that_could_not_be_read_says_why(lab, capsys):
    refs = answer(CHAT)["refs"]
    refs["newchat"] = {"ok": False, "why": "another window covers the button"}
    lab.says = {"bare": False, "refs": refs}
    assert lab.run() == 1
    assert "newchat   NO MATCH    another window covers the button" in capsys.readouterr().out


def test_a_place_the_helpers_config_does_not_name_is_left_out(lab, capsys):
    refs = answer(CHAT)["refs"]
    del refs["end_bar"], refs["end_empty"]
    lab.says = {"bare": False, "refs": refs}
    assert lab.run() == 0
    assert list(verdicts(capsys)) == ["newchat", "empty", "composer", "end"]


def test_one_alert_per_failure_and_none_without_the_option(lab):
    lab.says = {"bare": True, "ok": {"newchat", "composer"}}
    assert lab.run() == 1
    assert alerts(lab) == []
    for _ in range(3):
        assert lab.run("--alert") == 1
    (one,) = alerts(lab)
    assert (one["kind"], one["from"], one["on"]) == ("fyi", check.SENDER, "human")
    assert "empty: NO MATCH (31.00% of the pixels differ, must be 0; at 5,6)" in one["text"]
    lab.says = CHAT  # the picture is not on this page: that proves nothing
    assert lab.run("--alert") == 0
    lab.says = {"bare": True, "ok": {"newchat", "composer"}}
    lab.run("--alert")
    assert len(alerts(lab)) == 1
    lab.says = FRESH  # right again, so the next failure is a new one
    assert lab.run("--alert") == 0
    lab.says = {"bare": True, "ok": {"newchat", "composer"}}
    lab.run("--alert")
    assert len(alerts(lab)) == 2


def test_a_wrong_match_that_went_away_may_be_said_again(lab):
    for ok in ({"newchat", "end"}, {"newchat"}, {"newchat", "end"}):
        lab.says = {"bare": False, "ok": ok}
        lab.run("--alert")
    assert len(alerts(lab)) == 2


def test_a_check_that_works_again_clears_only_its_own_failure(lab):
    lab.says = {"bare": False, "ok": set()}
    lab.run("--alert")
    for says in (None, {"bare": False, "ok": set()}, None):
        lab.says = says
        lab.run("--alert")
    assert len(alerts(lab)) == 3  # the picture once, the check itself twice


def test_usage(lab):
    with pytest.raises(CctError, match="usage: cct calls check") as e:
        lab.run("--now")
    assert e.value.exit_code == EXIT_USAGE


@pytest.fixture
def old(lab, monkeypatch):
    """A host that was not migrated: `old.answers` are what LOOK has at each look into it."""
    monkeypatch.setattr(oldhost, "there", lambda: True)
    monkeypatch.setattr(check, "ASK", str(lab.tmp / "ask-check"))
    monkeypatch.setattr(check, "LOOK", str(lab.tmp / "check.json"))
    lab.now, lab.answers = 0.0, []

    def sleep(seconds):
        lab.now += seconds
        if lab.answers:
            (lab.tmp / "check.json").write_text(lab.answers.pop(0))

    clock = types.SimpleNamespace(
        time=time.time,
        monotonic=lambda: lab.now,
        sleep=sleep,
        strftime=time.strftime,
        localtime=time.localtime,
    )
    monkeypatch.setattr(check, "time", clock)
    return lab


def test_an_old_host_is_asked_with_a_file(old, capsys):
    stale = json.dumps({"at": 1.0, "error": "an earlier look"})
    ahead = json.dumps({"at": time.time() + 600, "error": "a look to come"})
    old.answers = [
        stale,
        ahead,
        "7",
        '{"at": ',
        json.dumps({**answer(CHAT), "at": time.time() + 2}),
    ]
    assert old.run("--alert") == 0
    assert verdicts(capsys)["newchat"] == check.MATCH
    assert float((old.tmp / "ask-check").read_text()) > 1
    assert (old.ran, alerts(old)) == ([], [])


def test_an_old_host_that_does_not_look(old, monkeypatch, capsys):
    assert old.run() == 1
    assert "nobody looked" in capsys.readouterr().out
    assert old.now >= check.WAIT_S
    monkeypatch.setattr(check, "ASK", str(old.tmp / "none" / "check"))
    assert old.run() == 1
    assert "cannot ask for a look" in capsys.readouterr().out


def test_our_own_keyring_says_nothing_about_an_old_host(old, capsys):
    old.keyring = "b true\n"
    nothing = {"bare": True, "ok": set()}
    old.answers = [json.dumps({**answer(nothing), "at": time.time() + 2})]
    assert old.run() == 1
    assert check.APP not in verdicts(capsys)
    assert old.ran == []
