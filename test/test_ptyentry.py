"""cct-17 — bin/cct hands pty-host / _pty-holder to cct.ptyentry, which must not import cct.cli."""

import os
import subprocess
import sys

from cct import ptyentry, ptyhost
from cct.errors import EXIT_FAILED, EXIT_USAGE, CctError

CCT_BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cct")


def _bin(tmp_path, *args):
    r = subprocess.run(
        [sys.executable, "-X", "importtime", CCT_BIN, *args],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "d")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return r, "cct.cli" in r.stderr


def test_pe_01_face_usage_error_never_imports_cli(tmp_path):
    r, imported = _bin(tmp_path, "pty-host", "--bogus")
    assert r.returncode == EXIT_USAGE and "cct pty-host" in r.stderr and not imported


def test_pe_02_holder_without_cct_dir_is_the_cli_refusal(tmp_path):
    r, imported = _bin(tmp_path, "_pty-holder", "abc")
    assert (
        r.returncode == EXIT_FAILED and "refuses to run without --cct-dir" in r.stderr and imported
    )
    r, imported = _bin(tmp_path, "_pty-holder", "abc", "--cct-dir")  # dangling value
    assert r.returncode == EXIT_FAILED and "--cct-dir needs a path" in r.stderr and imported


def test_pe_03_help_and_wrong_shapes_fall_back(tmp_path):
    assert ptyentry.main(["pty-host", "--help"]) is None
    assert ptyentry.main(["pty-host", "-h"]) is None
    assert ptyentry.main(["other"]) is None
    assert ptyentry.main(["_pty-holder", "a"]) is None  # no --cct-dir
    assert ptyentry.main(["_pty-holder", "a", "--cct-dir"]) is None  # dangling
    assert ptyentry.main(["_pty-holder", "a", "b", "--cct-dir", "/x"]) is None  # two idents


def test_pe_04_routes_with_the_pinned_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_PROFILE", os.devnull)  # main() builds its config from the env
    monkeypatch.setenv("HOME", str(tmp_path))
    seen = {}
    monkeypatch.setattr(
        ptyhost, "run_holder", lambda cfg, ident: seen.update(h=(cfg.cct_dir, ident)) or 7
    )
    monkeypatch.setattr(ptyhost, "run_face", lambda cfg, argv: seen.update(f=argv) or 9)
    assert ptyentry.main(["_pty-holder", "--cct-dir", str(tmp_path), "id1"]) == 7
    assert seen["h"] == (str(tmp_path), "id1")
    assert ptyentry.main(["pty-host", "--ident", "x", "--", "e"]) == 9
    assert seen["f"] == ["--ident", "x", "--", "e"]


def test_pe_05_errors_map_like_cli_main(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CCT_PROFILE", os.devnull)  # main() builds its config from the env
    monkeypatch.setenv("HOME", str(tmp_path))

    def boom(exc):
        def f(cfg, argv):
            raise exc

        return f

    for exc, rc, text in (
        (CctError("cct: nope", 4), 4, "cct: nope"),
        (
            PermissionError(13, "Permission denied"),
            EXIT_FAILED,
            "filesystem error (Permission denied)",
        ),
        (KeyboardInterrupt(), 130, ""),
    ):
        monkeypatch.setattr(ptyhost, "run_face", boom(exc))
        assert ptyentry.main(["pty-host", "x"]) == rc
        assert text in capsys.readouterr().err


def test_pe_06_lean_cct_bin_matches_lifecycle_and_idle_face_skips_lifecycle(tmp_path):
    from cct import lifecycle

    assert ptyhost.cct_bin() == lifecycle.cct_bin()
    code = (
        "import sys, cct.ptyhost as p; p.wrap_argv('a', 'b', ['e']); "
        "sys.exit(any(m in sys.modules"
        " for m in ('cct.lifecycle', 'cct.cli', 'cct.db', 'cct.remote')))"
    )
    r = subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.path.join(os.path.dirname(__file__), ".."),
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stderr
