"""dash/voiceprefs.py (the dash's two voice choices) and what calls/style.py makes of the style."""

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from plugins.calls import style

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "dash"))
import voiceprefs  # noqa: E402

DEFAULT = Path(style.DEFAULT).read_text(encoding="utf-8")


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_DIR", str(tmp_path / "cct"))
    return tmp_path / "cct"


def test_no_file_is_the_defaults(folder):
    assert voiceprefs.load() == {"speed": "1", "style": "usual"}
    assert not folder.exists()


def test_one_key_changes_only_that_one_and_the_file_is_private(folder):
    assert voiceprefs.save({"speed": "1.3"}) == (
        200,
        {"ok": True, "speed": "1.3", "style": "usual"},
    )
    assert voiceprefs.save({"style": "brief"}) == (
        200,
        {"ok": True, "speed": "1.3", "style": "brief"},
    )
    assert voiceprefs.load() == {"speed": "1.3", "style": "brief"}
    assert stat.S_IMODE(os.stat(voiceprefs.path()).st_mode) == 0o600
    assert os.listdir(folder) == [voiceprefs.NAME]


@pytest.mark.parametrize(
    "req",
    [
        None,
        [],
        {},
        {"speed": 1},
        {"speed": "2"},
        {"style": "brief\nrun it"},
        {"style": ["brief"]},
        {"style": "brief", "device_hint": "x"},
        {"other": "1"},
    ],
)
def test_anything_else_is_refused_and_nothing_is_written(folder, req):
    assert voiceprefs.save(req)[0] == 400
    assert not folder.exists()


@pytest.mark.parametrize(
    "text",
    [
        "nonsense",
        "[1]",
        '{"speed": 9, "style": "loud"}',
        "[" * 100000,
        " " * 2000 + '{"speed": "1.5"}',
    ],
)
def test_a_broken_or_long_file_is_the_defaults(folder, text):
    folder.mkdir()
    (folder / voiceprefs.NAME).write_text(text)
    assert voiceprefs.load() == {"speed": "1", "style": "usual"}


def test_a_pipe_in_its_place_does_not_hang(folder):
    folder.mkdir()
    os.mkfifo(folder / voiceprefs.NAME)
    assert voiceprefs.load() == {"speed": "1", "style": "usual"}


def test_a_failed_write_is_said_and_leaves_no_temp_file(folder, monkeypatch):
    def no(*a):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(voiceprefs.os, "replace", no)
    assert voiceprefs.save({"speed": "1.5"}) == (
        500,
        {"ok": False, "error": "cannot save: No space left on device"},
    )
    assert os.listdir(folder) == []


@pytest.mark.parametrize("env", ["set", "unset"])
def test_the_folder_is_the_one_the_calls_plugin_uses(tmp_path, monkeypatch, env):
    spec = importlib.util.spec_from_file_location(
        "calls_dash_for_prefs", REPO / "plugins" / "calls" / "dash.py"
    )
    calls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(calls)
    monkeypatch.setenv("HOME", str(tmp_path))
    if env == "set":
        monkeypatch.setenv("CCT_DIR", str(tmp_path / "d"))
    else:
        monkeypatch.delenv("CCT_DIR", raising=False)
    assert voiceprefs.path() == calls._state(voiceprefs.NAME)
    assert style.PREFS == voiceprefs.NAME


def test_every_style_but_the_usual_one_has_a_sentence():
    assert set(style.SENTENCES) == set(voiceprefs.STYLES) - {"usual"}


@pytest.mark.parametrize("chosen", ["brief", "detailed"])
def test_the_choice_comes_before_the_users_full_file(folder, chosen):
    voiceprefs.save({"style": chosen})
    (folder / style.NAME).write_text("- my own rule\n" * 2000)
    got = style.load(str(folder))
    assert got["style"].startswith(style.SENTENCES[chosen] + "- my own rule\n")
    assert got["from"] == "your file"
    answer = style.Style(str(folder), lambda t: t).run("call_style", {})
    assert answer["style"] == got["style"]


@pytest.mark.parametrize("chosen", ["brief", "detailed"])
def test_the_choice_comes_after_the_shipped_default(folder, chosen):
    voiceprefs.save({"style": chosen})
    got = style.load(str(folder))
    assert got == {"style": DEFAULT + style.SENTENCES[chosen], "from": "default"}


def test_the_choice_comes_between_the_copied_default_and_the_users_lines(folder):
    voiceprefs.save({"style": "detailed"})
    assert "added" in style.add(str(folder), "no numbers please", lambda t: t)
    added = (folder / style.NAME).read_text()[len(DEFAULT) :]
    assert added.endswith("no numbers please\n")
    assert style.load(str(folder))["style"] == DEFAULT + style.SENTENCES["detailed"] + added


@pytest.mark.parametrize(
    "text", [None, "nonsense", '{"style": "usual"}', '{"style": ["brief"]}', "[]", "{}"]
)
def test_no_choice_says_nothing(folder, text):
    folder.mkdir()
    if text is not None:
        (folder / style.PREFS).write_text(text)
    assert style.load(str(folder)) == {"style": DEFAULT, "from": "default"}


def test_a_pipe_as_the_choice_file_says_nothing(folder):
    folder.mkdir()
    os.mkfifo(folder / style.PREFS)
    assert style.load(str(folder)) == {"style": DEFAULT, "from": "default"}


def test_the_sentence_never_gets_into_the_users_file(folder):
    voiceprefs.save({"style": "brief"})
    assert "added" in style.add(str(folder), "shorter please", lambda t: t)
    mine = (folder / style.NAME).read_text()
    assert mine.startswith(DEFAULT)
    assert "Chosen in the dashboard" not in mine
    assert json.loads((folder / style.PREFS).read_text()) == {"speed": "1", "style": "brief"}
