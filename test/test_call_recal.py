"""etc/calls/cct-call-recal: new pictures for the press helper, on a private Xvfb with drawn pages.

Never the call host's display, never sudo: "root" is this user, and every fixed place is in a temp
folder (the `lab` of test_call_press.py).
"""

import hashlib
import importlib.machinery
import importlib.util
import itertools
import os
import re
import shutil
import struct
import types
import zlib
from pathlib import Path

import pytest
from test_call_press import (
    AT,
    COMPOSER,
    CYAN,
    EMPTY,
    GREEN,
    NEW,
    NEW_CHAT,
    WHITE,
    app,
    button,
    config,
    greeting,
    lab,  # noqa: F401  a fixture
    ppm,
    xvfb,  # noqa: F401  a fixture
)

SCRIPT = Path(__file__).resolve().parent.parent / "etc" / "calls" / "cct-call-recal"
pytestmark = pytest.mark.skipif(
    not shutil.which("Xvfb"), reason="needs Xvfb (package xvfb) for a private display"
)
MOVED = (NEW[0], NEW[1] - 8)  # the new "New chat" button: higher, with one more line in it
LOOKS_NEW = (*button(*MOVED, GREEN), (NEW[0] - 8, NEW[1] - 3, 16, 2, CYAN))


@pytest.fixture
def recal(lab, tmp_path, monkeypatch):  # noqa: F811
    loader = importlib.machinery.SourceFileLoader("cct_call_recal", str(SCRIPT))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    monkeypatch.setattr(mod, "P", lab.mod)
    monkeypatch.setattr(mod, "Refused", lab.mod.Refused)
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(**vars(lab.mod.time)))
    mod.time.strftime = lambda _f: "20260102T030405"
    monkeypatch.setattr(mod, "pwd", lab.mod.pwd)
    # the calls run as this user, so root must be another number until a test installs
    monkeypatch.setattr(mod, "ROOT", -1)
    lab.recal, lab.to = mod, tmp_path / "staged"

    def grab(*args):
        environ = dict(os.environ)
        try:
            return mod.main(["grab", "--to", str(lab.to), *args])
        finally:
            os.environ.update(environ)

    def install(*args):
        monkeypatch.setattr(mod, "ROOT", os.getuid())
        monkeypatch.setattr(lab.mod, "IMAGES", str(lab.images))
        monkeypatch.setattr(lab.mod, "CONF", str(lab.conf))
        mask = os.umask(0o077)
        try:
            return mod.main(["install", *args])
        finally:
            os.umask(mask)
            lab.mod.IMAGES, lab.mod.CONF = str(lab.images), str(lab.conf)

    def add(*args):
        monkeypatch.setattr(mod, "ROOT", os.getuid())
        mask = os.umask(0o077)
        try:
            return mod.main(["add", *args])
        finally:
            os.umask(mask)

    lab.mod.pwd.getpwnam = lambda _name: lab.me
    lab.grab, lab.install, lab.add = grab, install, add
    return lab


def sums_of(lab):  # noqa: F811
    return hashlib.sha256((lab.to / "SHA256SUMS").read_bytes()).hexdigest()


def resum(lab):  # noqa: F811
    """Sums for what is in the folder now, as somebody who changed it would make them."""
    files = [p for p in sorted(lab.to.iterdir()) if p.name.endswith((".ppm", "press.conf"))]
    lines = [f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n" for p in files]
    (lab.to / "SHA256SUMS").write_text("".join(lines))
    return sums_of(lab)


def test_a_moved_button_with_a_new_look_is_proposed_and_installed(recal, capsys):
    a = app(recal, page=(*LOOKS_NEW,), then=NEW_CHAT)
    before = {p.name: p.read_bytes() for p in recal.images.iterdir()}
    assert recal.grab("newchat") == 0
    out = capsys.readouterr().out
    assert a.got() == []  # it only looks
    assert f"installed: 24x24 at {NEW[0]},{NEW[1]}  sha256 " in out
    assert f"proposed:  24x24 at {MOVED[0]},{MOVED[1]}  sha256 " in out
    command = f"sudo {recal.recal.INSTALLED} install {recal.to} {sums_of(recal)}"
    assert out.endswith(command + "\n")
    assert {p.name: p.read_bytes() for p in recal.images.iterdir()} == before  # nothing installed
    assert (recal.to / "end.ppm").read_bytes() == before["end.ppm"]  # taken over
    assert recal.install(*command.split()[3:]) == 0
    out = capsys.readouterr().out
    old = Path(f"{recal.images}.20260102T030405.0")
    assert {p.name: p.read_bytes() for p in old.iterdir()} == before  # moved aside, whole
    assert str(old) in out
    assert f"newchat = {NEW[0]},{NEW[1]}\n" in Path(f"{recal.conf}.20260102T030405.0").read_text()
    assert f"newchat = {MOVED[0]},{MOVED[1]}\n" in recal.conf.read_text()
    assert recal.images.stat().st_mode & 0o777 == 0o755
    assert {p.stat().st_mode & 0o777 for p in recal.images.iterdir()} == {0o644}
    assert recal.mod.main(["start"]) == 0  # and the press helper finds the button
    assert a.got() == [MOVED, COMPOSER]


def test_the_png_shows_both(recal):
    app(recal, page=LOOKS_NEW)
    assert recal.grab("newchat") == 0
    data = (recal.to / "newchat.compare.png").read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    wide, high = struct.unpack(">II", data[16:24])
    assert (wide, high) == ((24 + 4) * 2 * 3, 24 * 3)
    size = struct.unpack(">I", data[33:37])[0]
    raw = zlib.decompress(data[41 : 41 + size])
    row = raw[(wide * 3 + 1) * 3 * 17 :][1 : wide * 3 + 1]  # line 17 of both
    left, right = row[4 * 9 : 4 * 9 + 3], row[(28 + 4) * 9 :][:3]
    assert left == GREEN.to_bytes(3, "big")
    assert right == CYAN.to_bytes(3, "big")


def test_a_second_grab_keeps_the_first_and_moves_its_file_aside(recal, capsys):
    app(recal, page=(*LOOKS_NEW, *NEW_CHAT[2:]))
    assert recal.grab("newchat") == 0
    first = (recal.to / "newchat.ppm").read_bytes()
    assert recal.grab("--at", "composer=200,130", "--size", "composer=20x16", "composer") == 0
    assert (recal.to / "newchat.ppm").read_bytes() == first
    assert (recal.to / "composer.ppm").read_bytes().startswith(b"P6\n20 16\n")
    assert f"newchat = {MOVED[0]},{MOVED[1]}\n" in (recal.to / "press.conf").read_text()
    assert (recal.to / "press.conf.20260102T030405.0").exists()
    assert recal.grab("newchat") == 0
    assert (recal.to / "newchat.ppm.20260102T030405.0").read_bytes() == first
    assert (recal.to / "press.conf.20260102T030405.1").exists()


def test_a_folder_somebody_else_can_write_is_refused(recal, capsys):
    app(recal, page=LOOKS_NEW)
    why = "DIR must be a folder of yours that nobody else can write"
    assert recal.grab("newchat") == 0
    assert recal.to.stat().st_mode & 0o777 == 0o755
    before = sorted(recal.to.iterdir())
    for mode in (0o775, 0o757):
        recal.to.chmod(mode)
        assert recal.grab("newchat") == 1
        assert why in capsys.readouterr().err
    recal.to.chmod(0o755)
    assert sorted(recal.to.iterdir()) == before
    link = recal.to.with_name("link")
    link.symlink_to(recal.to)
    recal.to = link
    assert recal.grab("newchat") == 1
    assert why in capsys.readouterr().err


def test_every_file_of_the_set_is_named(recal, capsys):
    app(recal, page=LOOKS_NEW)
    recal.to.mkdir(mode=0o755)
    (recal.to / "empty.ppm").write_bytes(ppm(CYAN))  # left there before
    assert recal.grab("newchat") == 0
    said = capsys.readouterr().out.split("The set:\n")[1].split("\n\n")[0].splitlines()
    assert [ln.strip() for ln in said] == [
        "press.conf: new",
        "newchat.ppm: new",
        f"empty.ppm: taken over from {recal.to}, differs from installed",
        "composer.ppm: same as installed",
        "end.ppm: same as installed",
    ]


def test_a_place_that_moves_is_no_reference(recal, capsys):
    a = app(recal, page=NEW_CHAT)
    flake = iter([(EMPTY[0] + 3, EMPTY[1] - 9, 1, 1, WHITE)])
    recal.hooks.append(lambda _s: a.paint(*NEW_CHAT, *flake))
    assert recal.grab("empty") == 1  # one pixel, once
    assert "choose a still part with --at and --size" in capsys.readouterr().err
    assert not (recal.to / "empty.ppm").exists()
    recal.hooks[:] = [lambda _s: a.paint(*NEW_CHAT, (*COMPOSER, 1, 1, CYAN))]
    assert recal.grab("composer") == 0  # the helper lets 2 % differ there
    pages = itertools.cycle([NEW_CHAT, (*NEW_CHAT[:4], *button(*COMPOSER, CYAN))])
    recal.hooks[:] = [lambda _s: a.paint(*next(pages))]
    assert recal.grab("composer") == 1


def test_an_optional_place_is_added_and_a_missing_picture_is_said(recal, capsys):
    app(recal, page=(*button(*AT, CYAN), *greeting(*EMPTY)))
    (recal.images / "newchat.ppm").unlink()
    assert recal.grab("end_bar") == 1
    assert "give --size end_bar=WxH" in capsys.readouterr().err
    assert recal.grab("--size", "end_bar=24x24", "end_bar") == 1
    assert "give --at end_bar=X,Y" in capsys.readouterr().err
    assert recal.grab("--size", "end_bar=24x24", "--at", "end_bar=60,50", "end_bar") == 0
    out = capsys.readouterr().out
    assert "end_bar  installed: none" in out
    assert out.endswith("not a whole set yet, also grab: newchat\n")
    assert (recal.to / "press.conf").read_text().endswith("end_bar = 60,50\n")


def test_a_place_near_the_edge_is_searched_as_far_as_the_window_goes(recal, capsys):
    app(recal, page=button(NEW[0], 14, GREEN))
    assert recal.grab("newchat") == 0
    assert f"proposed:  24x24 at {NEW[0]},14 " in capsys.readouterr().out
    recal.conf.write_text(config(newchat=(5, 20)))
    assert recal.grab("newchat") == 1  # the staged config is used, the place comes from root's
    assert "outside the app's window" in capsys.readouterr().err


def test_who_may_do_what(recal, capsys, monkeypatch):
    assert recal.recal.main(["install", str(recal.to), "0" * 64]) == 1
    assert "never becomes root by itself" in capsys.readouterr().err
    recal.me.pw_name = "somebody"
    assert recal.grab("empty") == 1
    recal.me.pw_name = "cct-voice"
    monkeypatch.setattr(recal.recal, "ROOT", os.getuid())
    assert recal.grab("empty") == 1
    assert capsys.readouterr().err.count("grab runs only as cct-voice") == 2


@pytest.fixture
def staged(recal, capsys):
    app(recal, page=LOOKS_NEW)
    assert recal.grab("newchat") == 0
    recal.before = sorted(recal.images.parent.iterdir())
    capsys.readouterr()
    return recal


def nothing_installed(lab, capsys, why, want=None):  # noqa: F811
    images = {p.name: p.read_bytes() for p in lab.images.iterdir()}
    conf = lab.conf.read_text()
    assert lab.install(str(lab.to), want or sums_of(lab)) == 1
    assert re.search(why, capsys.readouterr().err)
    assert {p.name: p.read_bytes() for p in lab.images.iterdir()} == images
    assert lab.conf.read_text() == conf
    return True


def test_only_the_set_that_was_shown_is_installed(staged, capsys):
    shown = sums_of(staged)
    (staged.to / "newchat.ppm").write_bytes(ppm(CYAN))
    assert nothing_installed(staged, capsys, "newchat.ppm is not what SHA256SUMS says")
    resum(staged)
    assert nothing_installed(staged, capsys, "not the one with this sha256", shown)
    (staged.to / "SHA256SUMS").write_text("0  ../../etc/passwd\n")
    assert nothing_installed(staged, capsys, "SHA256SUMS is not what")
    (staged.to / "SHA256SUMS").unlink()
    assert nothing_installed(staged, capsys, "not the one with this sha256", shown)
    assert sorted(staged.images.parent.iterdir()) == staged.before  # not even a new folder


@pytest.mark.parametrize(
    ("find", "put", "why"),
    [
        ("user = cct-voice", "user = mallory", "in more than positions"),
        ("title = Claude", "title = .*", "in more than positions"),
        ("\nuser", "\n  user", "in more than positions"),  # read as a part of the title
        ("\nuser", "\x0buser", "in more than positions"),
        ("[press]", "[other]\n[press]", "in more than positions"),
        ("[press]", "[DEFAULT]\nend = 1,2\n[press]", "in more than positions"),
        ("[press]", "press", "a config cannot be read"),
        ("title", "title = x\ntitle", "a config cannot be read"),
    ],
)
def test_a_config_may_change_positions_only(staged, capsys, find, put, why):
    conf = staged.to / "press.conf"
    good = conf.read_text()
    assert find in good
    conf.write_text(good.replace(find, put, 1))
    resum(staged)
    assert nothing_installed(staged, capsys, why)
    conf.write_text("# the pictures of today\n" + good)
    assert staged.install(str(staged.to), resum(staged)) == 0  # a comment is nothing it reads


def test_a_set_the_helper_would_refuse_is_not_installed(staged, capsys):
    (staged.to / "end.ppm").write_bytes(ppm(bar=False))
    resum(staged)
    assert nothing_installed(staged, capsys, "almost one flat colour.*Nothing was installed")


def test_a_set_without_one_of_its_pictures_is_not_installed(staged, capsys):
    (staged.to / "end.ppm").unlink()
    resum(staged)
    assert nothing_installed(staged, capsys, "are not the same ones")


def test_links_and_folders_are_not_read(staged, capsys):
    want = sums_of(staged)
    (staged.to / "SHA256SUMS").rename(staged.to / "real")
    (staged.to / "SHA256SUMS").symlink_to("real")
    assert nothing_installed(staged, capsys, "cannot read .*SHA256SUMS", want)
    (staged.to / "SHA256SUMS").unlink()
    (staged.to / "SHA256SUMS").mkdir()
    assert nothing_installed(staged, capsys, "", want)
    (staged.to / "SHA256SUMS").rmdir()
    os.mkfifo(staged.to / "SHA256SUMS")
    assert nothing_installed(staged, capsys, "is not a plain file", want)


@pytest.mark.parametrize("args", [["--at", "empty=1"], ["--size", "other=1x2"]])
def test_usage(recal, args):
    with pytest.raises(SystemExit) as e:
        recal.grab(*args, "empty")
    assert e.value.code == 2


def test_the_files_name_each_other():
    text = SCRIPT.read_text()
    assert 'HERE}/cct-call-press"' in text
    assert "/usr/local/libexec/cct-call-recal" in text


# ---- `add`: one more look, from the crop a refused start kept
def refused_start(lab, capsys):  # noqa: F811
    """A call that does not know the button -> the digits its refusal line says to add."""
    a = app(lab, page=(*LOOKS_NEW,), then=NEW_CHAT)
    assert lab.mod.main(["start"]) == 1
    err = capsys.readouterr().err
    return a, re.search(r"cct-call-recal add ([0-9a-f]{16}),", err)[1]


def added(lab):  # noqa: F811
    return sorted(p.name for p in lab.images.glob("newchat-*"))


def test_the_one_command_adds_the_look_and_the_call_starts(recal, capsys):
    a, digits = refused_start(recal, capsys)
    assert recal.add(digits) == 0
    out = capsys.readouterr().out
    name = f"newchat-{digits}.ppm"
    assert f"added {recal.images}/{name}" in out and "cct calls check" in out
    assert "% of its pixels differ" in out
    assert added(recal) == [name]
    assert (recal.images / name).stat().st_mode & 0o777 == 0o644
    assert (recal.images / "newchat.ppm").read_bytes() == ppm(GREEN)
    assert recal.mod.main(["start"]) == 0
    assert a.got() == [MOVED, COMPOSER]
    assert recal.add(digits) == 0
    assert "known already" in capsys.readouterr().out
    assert added(recal) == [name]


@pytest.mark.parametrize(
    ("digits", "why"),
    [("0" * 16, "not the one with this sha256"), ("", "not the one with this sha256")],
)
def test_add_takes_only_the_file_that_was_named(recal, capsys, digits, why):
    refused_start(recal, capsys)
    assert recal.add(digits) == 1
    assert why in capsys.readouterr().err
    assert added(recal) == []


def test_add_refusals(recal, capsys, monkeypatch):
    def no(digits, why):
        assert recal.add(digits) == 1
        assert why in capsys.readouterr().err

    seen = recal.home / recal.mod.SEEN.format("newchat")
    no("0" * 16, f"there is no {seen}")
    seen.write_bytes(ppm(CYAN, size=30))
    no(hashlib.sha256(seen.read_bytes()).hexdigest(), "is not the size of newchat.ppm")
    seen.write_bytes(b"junk")
    no(hashlib.sha256(b"junk").hexdigest(), "is not a P6 image")
    seen.write_bytes(ppm(CYAN))
    digits = hashlib.sha256(ppm(CYAN)).hexdigest()[:16]
    no(digits[:15], "not the one with this sha256")
    monkeypatch.setattr(recal.mod, "EXTRAS", 0)
    no(digits, "0 other looks already")
    monkeypatch.setattr(recal.recal, "ROOT", -1)
    assert recal.recal.main(["add", digits]) == 1
    assert "root's step" in capsys.readouterr().err
    assert added(recal) == []


@pytest.mark.parametrize("changed", [False, True])
def test_install_keeps_the_other_looks_of_an_unchanged_picture(recal, capsys, changed):
    name = "newchat-1.ppm"
    (recal.images / name).write_bytes(ppm(CYAN))
    (recal.images / name).chmod(0o644)
    app(recal, page=LOOKS_NEW if changed else button(*NEW, GREEN))
    assert recal.grab("newchat") == 0
    command = capsys.readouterr().out.split()[-3:]
    assert recal.install(*command[1:]) == 0
    said = f"not taken over, as their picture changed: {name}"
    assert (said in capsys.readouterr().out) is changed
    assert added(recal) == ([] if changed else [name])
    old = Path(f"{recal.images}.20260102T030405.0")
    assert (old / name).read_bytes() == ppm(CYAN)


def test_add_takes_the_end_button_a_hang_up_kept(recal, capsys):
    seen = recal.home / recal.mod.SEEN.format("end")
    seen.write_bytes(ppm(CYAN))
    digits = hashlib.sha256(ppm(CYAN)).hexdigest()[:16]
    assert recal.add(digits, "end") == 0
    assert (recal.images / f"end-{digits}.ppm").read_bytes() == ppm(CYAN)
    assert added(recal) == []


@pytest.mark.parametrize("name", ["empty", "composer", "signin"])
def test_add_takes_no_other_name(recal, name):
    with pytest.raises(SystemExit) as out:
        recal.add("0" * 16, name)
    assert out.value.code == 2


@pytest.mark.parametrize("colour", [0xC83232, GREEN])
def test_add_takes_no_voice_button_and_no_new_chat_as_an_end(recal, capsys, colour):
    seen = recal.home / recal.mod.SEEN.format("end")
    seen.write_bytes(ppm(colour))
    assert recal.add(hashlib.sha256(ppm(colour)).hexdigest()[:16], "end") == 1
    assert "it is no end button" in capsys.readouterr().err
    assert not list(recal.images.glob("end-*"))
