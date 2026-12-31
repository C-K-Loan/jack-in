"""#83 `cct paste` (cct/paste.py) and the ~/.local/bin shim link (clip.install_user_shims).

Pure: ssh, scp, xclip and `cct send` are injected fakes, so no test touches a real clipboard,
host or session.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from cct import cli, clip, commands, lifecycle, paste
from cct.errors import CctError

PNG = b"\x89PNG\r\n\x1a\nfake"
NOW = 1_800_000_000.0


class Run:
    """subprocess.run stand-in: records argv, answers (rc, stdout, stderr) per tool."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        ans = self.answers[os.path.basename(argv[0])]
        if isinstance(ans, BaseException):
            raise ans
        rc, out, err = ans
        return subprocess.CompletedProcess(argv, rc, out, err)


def _which(name):
    return f"/usr/bin/{name}"


def _env(iso):
    cfg = iso.cfg
    cfg.env["DISPLAY"] = ":9"
    return cfg


def _paste(cfg, argv, run, sent, **kw):
    return paste.cmd_paste(
        cfg, argv, run=run, send=lambda a: sent.append(a) or 0, which=_which,
        now=lambda: NOW, out=sent.append, **kw,
    )  # fmt: skip


def test_registered_verb_and_dispatch():
    assert "paste" in commands.known_subcommands()
    assert cli._DISPATCH["paste"] == "cmd_paste"


def test_clipboard_to_local_session(iso):
    cfg = _env(iso)
    sent = []
    run = Run(xclip=(0, PNG, b""))
    assert _paste(cfg, ["worker", "look", "at", "this"], run, sent) == 0
    (target, msg) = sent[0]
    assert target == "worker"
    saved = msg.split("] ", 1)[1].split(" — ")[0]
    assert saved.startswith(os.path.join(cfg.cct_dir, "img"))
    assert saved.endswith("-worker.png") and open(saved, "rb").read() == PNG
    assert msg.endswith("— look at this")
    assert oct(os.stat(saved).st_mode & 0o777) == "0o600"
    assert run.calls[0][-3:] == ["-t", "image/png", "-o"]


def test_clipboard_no_caption_and_default_send(iso, monkeypatch):
    cfg = _env(iso)
    got = []
    monkeypatch.setattr(cli, "cmd_send", lambda c, a: got.append((c, a)) or 7)
    rc = paste.cmd_paste(cfg, ["w"], run=Run(xclip=(0, PNG, b"")), which=_which, now=lambda: NOW)
    assert rc == 7 and got[0][0] is cfg and got[0][1][0] == "w"
    assert got[0][1][1].startswith("[image] ") and "—" not in got[0][1][1]


@pytest.mark.parametrize(
    ("run", "why"),
    [
        (Run(xclip=(1, b"", b"")), "no image in the clipboard"),
        (Run(xclip=(0, b"", b"")), "no image in the clipboard"),
        (Run(xclip=subprocess.TimeoutExpired("xclip", 5)), "timed out"),
    ],
)
def test_clipboard_failures_are_rc3(iso, run, why):
    with pytest.raises(CctError, match=why) as e:
        _paste(_env(iso), ["w"], run, [])
    assert e.value.exit_code == 3


def test_no_clipboard_tool_is_rc3(iso):
    cfg = iso.cfg
    cfg.env.pop("DISPLAY", None)
    cfg.env.pop("WAYLAND_DISPLAY", None)
    with pytest.raises(CctError, match="no clipboard tool") as e:
        paste.cmd_paste(
            cfg, ["w"], run=Run(), send=lambda a: 0, which=lambda n: None,
            now=lambda: NOW,
        )  # fmt: skip
    assert e.value.exit_code == 3


def test_file_to_local_session(iso, tmp_path):
    src = tmp_path / "shot.JPG"
    src.write_bytes(b"jpegdata")
    sent = []
    assert _paste(iso.cfg, ["--file", str(src), "w", "cap"], Run(), sent) == 0
    saved = sent[0][1].split("] ", 1)[1].split(" — ")[0]
    assert saved.endswith("-w.jpg") and open(saved, "rb").read() == b"jpegdata"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["-x"],
        ["--file"],
        ["--file", "p"],
        ["--install", "x"],
        ["a:b:c"],
        ["--file", "/nope.png", "w"],
    ],
)
def test_usage_errors(iso, argv):
    with pytest.raises(CctError) as e:
        _paste(iso.cfg, argv, Run(), [])
    assert e.value.exit_code == 1


def test_file_must_be_an_image(iso, tmp_path):
    src = tmp_path / "notes.txt"
    src.write_text("x")
    with pytest.raises(CctError, match="existing image"):
        _paste(iso.cfg, ["--file", str(src), "w"], Run(), [])


def test_remote_scp_then_send_via_relay(iso, tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(PNG)
    sent = []
    run = Run(ssh=(0, "/home/user/.cct/img\n", ""), scp=(0, "", ""))
    assert _paste(iso.cfg, ["--file", str(src), "host-b:social", "fb"], run, sent) == 0
    ssh, scp = run.calls
    assert "mkdir -p ~/.cct/img" in ssh[-1] and "-mtime +30 -delete" in ssh[-1]
    assert scp[0] == "scp" and scp[-1].startswith("host-b:/home/user/.cct/img/")
    assert scp[-1].endswith("-host-b-social.png")
    target, msg = sent[0]
    assert target == "host-b:social"  # the ordinary send path: relay + attribution
    assert msg == f"[image] {scp[-1].split(':', 1)[1]} — fb"


@pytest.mark.parametrize(
    ("answers", "why"),
    [
        ({"ssh": (255, "", "denied")}, "cannot prepare"),
        ({"ssh": (0, "\n", "")}, "cannot prepare"),
        ({"ssh": (0, "/r\n", ""), "scp": (1, "", "boom")}, "scp to host-b failed: boom"),
        ({"ssh": subprocess.TimeoutExpired("ssh", 1)}, "did not take the file"),
    ],
)
def test_remote_failures_are_rc3(iso, tmp_path, answers, why):
    src = tmp_path / "a.png"
    src.write_bytes(PNG)
    sent = []
    with pytest.raises(CctError, match=why) as e:
        _paste(iso.cfg, ["--file", str(src), "host-b:w"], Run(**answers), sent)
    assert e.value.exit_code == 3 and sent == []


def test_prune_by_age(tmp_path):
    old, new = tmp_path / "old.png", tmp_path / "new.png"
    for f in (old, new):
        f.write_bytes(b"x")
    os.utime(old, (NOW - 31 * 86400, NOW - 31 * 86400))
    os.utime(new, (NOW - 29 * 86400, NOW - 29 * 86400))
    (tmp_path / "sub").mkdir()
    assert paste.prune(str(tmp_path), now=NOW) == 1
    assert not old.exists() and new.exists() and (tmp_path / "sub").is_dir()


def test_save_prunes_the_img_dir(iso):
    d = os.path.join(iso.cfg.cct_dir, "img")
    os.makedirs(d)
    stale = os.path.join(d, "stale.png")
    open(stale, "wb").close()
    os.utime(stale, (NOW - 40 * 86400,) * 2)
    _paste(_env(iso), ["w"], Run(xclip=(0, PNG, b"")), [])
    assert not os.path.exists(stale)


# ── --install and the link in ~/.local/bin ─────────────────────────────────────────
def test_install_links_missing_tools_idempotently(iso, tmp_path):
    cfg = iso.cfg
    cfg.env["HOME"] = str(tmp_path)
    cfg.env["PATH"] = "/nonexistent"
    sent = []
    assert paste.cmd_paste(cfg, ["--install"], out=sent.append) == 0
    assert sent == ["cct paste: installed xclip, wl-paste"]
    link = tmp_path / ".local" / "bin" / "xclip"
    assert os.path.realpath(link) == os.path.realpath(os.path.join(clip.shim_dir(), "xclip"))
    assert paste.cmd_paste(cfg, ["--install"], out=sent.append) == 0
    assert sent[-1] == "cct paste: nothing to install"
    # a link to the shim is never mistaken for the real tool (no exec loop)
    assert clip._real_tool("xclip", str(link.parent)) == ""


def test_install_never_shadows_a_real_tool(iso, tmp_path):
    cfg = iso.cfg
    real = tmp_path / "bin"
    real.mkdir()
    for t in clip.SHIM_TOOLS:
        (real / t).write_text("#!/bin/sh\n")
        (real / t).chmod(0o755)
    cfg.env.update(HOME=str(tmp_path), PATH=str(real))
    assert clip.install_user_shims(cfg) == []
    assert not (tmp_path / ".local").exists()


def test_install_needs_home_and_shim_dir(iso, monkeypatch, tmp_path):
    cfg = iso.cfg
    cfg.env.pop("HOME", None)
    assert clip.install_user_shims(cfg) == []
    cfg.env["HOME"] = str(tmp_path)
    monkeypatch.setattr(clip, "shim_dir", lambda: str(tmp_path / "none"))
    assert clip.install_user_shims(cfg) == []


def test_spawn_links_shims_for_running_panes(iso, tmp_path):
    cfg = iso.cfg
    cfg.env.update(HOME=str(tmp_path), PATH="/nonexistent")
    lifecycle._with_clip_shim(cfg, {})
    assert (tmp_path / ".local" / "bin" / "wl-paste").is_symlink()


def test_spawn_survives_unwritable_home(iso, tmp_path):
    cfg = iso.cfg
    cfg.env.update(HOME=str(tmp_path / "nope" / "x"), PATH="/nonexistent")
    (tmp_path / "nope").write_text("a file, so mkdir fails")
    assert "PATH" in lifecycle._with_clip_shim(cfg, {})


def test_shim_script_resolves_through_a_link(tmp_path):
    link = tmp_path / "xclip"
    os.symlink(os.path.join(clip.shim_dir(), "xclip"), link)
    r = subprocess.run([str(link), "-version"], capture_output=True, text=True, check=False,
                       env={"PATH": "/usr/bin:/bin"})  # fmt: skip
    assert "No such file" not in r.stderr


def test_cli_wrapper_delegates(iso, monkeypatch):
    cfg = iso.cfg
    monkeypatch.setattr(paste, "cmd_paste", lambda c, a: (c, a) and 9)
    assert cli.cmd_paste(cfg, ["w"]) == 9
