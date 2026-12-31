"""A hang-up that left the app's own call on puts one note into the Inbox (dash.py)."""

import importlib.util
import io
import json
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOST = (ROOT / "etc" / "calls" / "cct-call-host").read_text()
SAID = "THE APP'S VOICE CALL MAY STILL BE ON: no end button found\n$(id)"


@pytest.fixture
def lab(iso, monkeypatch):
    path = ROOT / "plugins" / "calls" / "dash.py"
    spec = importlib.util.spec_from_file_location("cct_calls_dash_still_on", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for key, value in iso.env.items():
        monkeypatch.setenv(key, value)
    read = threading.Event()
    read.set()
    proc = types.SimpleNamespace(stdin=io.StringIO(), wait=lambda timeout=None: 0)

    def call(**last):
        return types.SimpleNamespace(
            lock=threading.Lock(), ended=threading.Event(), closed=threading.Event(), read=read,
            stt=None, tools=None, proc=proc, last=last, up=False, words=[], why="",
        )  # fmt: skip

    def notes():
        found = Path(iso.env["CCT_DIR"]).rglob("fyi-*.json")
        return [json.loads(p.read_text()) for p in found]

    return types.SimpleNamespace(mod=mod, call=call, notes=notes)


def test_the_service_says_these_words(lab):
    assert f'"app_error": "{lab.mod.NO_PRESS}"' in HOST


@pytest.mark.parametrize(
    "why",
    [
        "the press helper was cut off (-14)",
        "the press helper did not finish",
        "cct-call-press: not pressed: too many presses",
    ],
)
def test_every_end_press_that_failed_gives_one_note(lab, why):
    assert lab.mod.Call.hangup(lab.call(app_error=why), "hung up") is True
    [note] = lab.notes()
    assert "may still be on: it could not be ended" in note["text"] and why not in note["text"]


@pytest.mark.parametrize("known", [True, False])
def test_one_note_for_an_app_that_may_still_listen(lab, monkeypatch, known):
    if not known:  # the dash does not have cct on its path by itself
        monkeypatch.setattr(sys, "path", [p for p in sys.path if p != str(ROOT)])
    else:
        monkeypatch.syspath_prepend(str(ROOT))
    call = lab.call(app_error=SAID)
    assert lab.mod.Call.hangup(call, "hung up") is True
    assert lab.mod.Call.hangup(call, "hung up") is False
    [note] = lab.notes()
    assert (note["kind"], note["from"], note["high"]) == ("fyi", "cct calls", True)
    assert "may still be on" in note["text"] and "$(id)" not in note["text"]


@pytest.mark.parametrize("last", [{}, {"app_error": "the press helper is not installed"}])
def test_no_note_when_the_app_was_ended_or_never_called(lab, last):
    assert lab.mod.Call.hangup(lab.call(**last), "hung up") is True
    assert lab.notes() == []


def test_a_note_that_fails_does_not_fail_the_hang_up(lab, monkeypatch, capsys):
    from cct import items

    def post(*_args, **_more):
        raise OSError("full")

    monkeypatch.setattr(items, "post", post)
    call = lab.call(app_error=SAID)
    assert lab.mod.Call.hangup(call, "hung up") is True
    assert call.closed.is_set()
    assert "no Inbox note" in capsys.readouterr().err
