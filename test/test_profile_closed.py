"""A host profile that exists but cannot be read stops cct; it never means "no profile".

The profile holds protections (CCT_REQUIRE_FLEET, CCT_SANDBOX_ORGS, pinned state dirs). Reading
"cannot read it" as "there is none" switched all of them off without a word. Also here: the two
start-up shortcuts (bin/cct, bin/cct-hb-status) read the profile the way cct/config.py does.
"""

import ast
import errno
import io
import json
import os
import shutil
import subprocess
import sys

import pytest

from cct import batchrecv, cli, config, dbenv, ptyentry, ptyholder, ptyhost
from cct.config import Config
from cct.errors import EXIT_PROFILE, CctError

BIN = os.path.join(os.path.dirname(__file__), "..", "bin")
PRIVATE = "do-not-print-me"
PINS = f"CCT_DIR=/data/cct\nCCT_REQUIRE_FLEET=1\nCCT_SANDBOX_ORGS='games {PRIVATE}'\n"
ERRNOS = ("EACCES", "EPERM", "EISDIR", "ENOTDIR", "EIO", "ESTALE", "ELOOP", "EMFILE", "ENFILE")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A throwaway HOME with a profile, as the whole environment of this process."""
    _ = [monkeypatch.delenv(k) for k in list(os.environ) if k.startswith("CCT_")]
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cct").mkdir()
    (tmp_path / ".cct" / "config").write_text(PINS)
    return tmp_path


def _failing(monkeypatch, code, times=99):
    """The first `times` opens of the profile fail with errno `code`; returns (opens, naps)."""
    opens, naps = [], []

    def fake(path, **kw):
        opens.append(path)
        if len(opens) <= times:
            raise OSError(code, os.strerror(code), path)
        return io.StringIO(PINS)

    monkeypatch.setattr(config, "open", fake, raising=False)
    monkeypatch.setattr(config.time, "sleep", naps.append)
    return opens, naps


def _refused(call, path, word):
    with pytest.raises(CctError) as e:
        call()
    text = str(e.value)
    assert e.value.exit_code == EXIT_PROFILE == 11
    assert str(path) in text and word in text and "\n" not in text and PRIVATE not in text
    # nor through a chained traceback: a UnicodeDecodeError carries the file's bytes
    assert e.value.__cause__ is None and e.value.__context__ is None


@pytest.mark.parametrize("name", ERRNOS)
def test_prc_01_every_read_error_refuses_and_names_file_and_errno(home, monkeypatch, name):
    code = getattr(errno, name)
    opens, naps = _failing(monkeypatch, code)
    _refused(Config.from_env, home / ".cct" / "config", name)
    transient = name in ("EMFILE", "ENFILE")
    assert len(opens) == (5 if transient else 1) and len(naps) == len(opens) - 1


@pytest.mark.parametrize("name", ["EMFILE", "ENFILE", "EINTR"])
def test_prc_02_a_short_shortage_is_waited_out(home, monkeypatch, name):
    _, naps = _failing(monkeypatch, getattr(errno, name), times=2)
    assert Config.from_env().cct_dir == "/data/cct"
    assert len(naps) == 2 and sum(naps) < 1


def test_prc_03_real_files_a_directory_and_bad_bytes(home):
    prof = home / ".cct" / "config"
    prof.write_bytes(PINS.encode() + b"# caf\xe9\n")
    _refused(Config.from_env, prof, "UTF-8")
    prof.unlink()
    prof.mkdir()
    _refused(Config.from_env, prof, "EISDIR")
    _refused(lambda: Config.from_env({"HOME": "/h", "CCT_PROFILE": str(prof)}), prof, "EISDIR")


DAMAGED = {
    "only NUL bytes": b"\0" * 64,
    "NUL bytes after the settings": PINS.encode() + b"\0" * 64,
    "byte-order mark": b"\xef\xbb\xbf" + PINS.encode(),
}


@pytest.mark.parametrize("how", DAMAGED)
def test_prc_14_a_readable_but_damaged_profile_refuses_too(home, how):
    prof = home / ".cct" / "config"
    prof.write_bytes(DAMAGED[how])
    _refused(Config.from_env, prof, "damaged")
    assert _launcher()[0](("CCT_DIR", "CCT_HB_DIR")) is None


def test_prc_04_absent_is_the_defaults_and_readable_is_unchanged(home, capsys):
    cfg = Config.from_env()
    assert (cfg.cct_dir, cfg.env["CCT_REQUIRE_FLEET"]) == ("/data/cct", "1")
    assert cfg.env["CCT_SANDBOX_ORGS"] == f"games {PRIVATE}"
    (home / ".cct" / "config").unlink()
    cfg = Config.from_env()
    assert cfg.cct_dir == str(home / ".cct") and "CCT_REQUIRE_FLEET" not in cfg.env
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "argv",
    [[], ["ls"], ["who"], ["send", "a", "b"], ["new-agent", "--detach"], ["org", "ls"], ["doctor"],
     ["_titler", "x", "--cct-dir", "/data/cct"]],
)  # fmt: skip
def test_prc_05_every_verb_refuses_before_it_does_anything(home, monkeypatch, capsys, argv):
    ran = []
    for name in ("_dispatch", "_revive_outbox"):
        monkeypatch.setattr(cli, name, lambda *a: ran.append(a))
    prof = home / ".cct" / "config"
    prof.unlink()
    prof.mkdir()
    assert cli.main(argv) == EXIT_PROFILE
    out, err = capsys.readouterr()
    assert out == "" and err.count("\n") == 1 and str(prof) in err
    assert ran == [] and os.listdir(home / ".cct") == ["config"]


@pytest.mark.parametrize("argv", [["--help"], ["--version"]])
def test_prc_06_help_and_version_still_answer(home, capsys, argv):
    prof = home / ".cct" / "config"
    prof.unlink()
    prof.mkdir()
    assert cli.main(argv) == 0 and capsys.readouterr().out


def test_prc_07_the_pty_entry_and_the_db_diagnosis_refuse_too(home, monkeypatch, capsys):
    cfg = Config.from_env()
    ran = []
    monkeypatch.setattr(ptyhost, "run_face", lambda *a: ran.append(a))
    monkeypatch.setattr(ptyhost, "run_holder", lambda *a: ran.append(a))
    _failing(monkeypatch, errno.EACCES)
    assert ptyentry.main(["pty-host", "x"]) == EXIT_PROFILE
    assert ptyentry.main(["_pty-holder", "id", "--cct-dir", "/data/cct"]) == EXIT_PROFILE
    assert ran == [] and capsys.readouterr().err.count("EACCES") == 2
    _refused(lambda: dbenv.diagnose(cfg, None), home / ".cct" / "config", "EACCES")


def test_prc_08_a_running_holder_keeps_the_ttl_it_has(home, monkeypatch):
    (home / ".cct" / "config").write_text("CCT_PTY_ORPHAN_TTL=0\n")
    h = ptyholder.Holder(ptyholder.HolderFacts(str(home), str(home), {"HOME": str(home)}), "id-prc")
    h.ttl = 77.0
    with monkeypatch.context() as m:
        _failing(m, errno.EMFILE)
        h._refresh_ttl(force=True)
    assert h.ttl == 77.0
    h._refresh_ttl(force=True)
    assert h.ttl == 0.0  # readable again


def test_prc_09_a_batched_send_refuses_its_rows_and_still_frames_them(home, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(cli, "cmd_send", lambda cfg, args: sent.append(args) or 0)
    rows = [{"id": i, "name": n, "args": [n, "hi"], "env": {}} for i, n in (("1", "a"), ("2", "b"))]
    with monkeypatch.context() as m:
        _failing(m, errno.EIO)
        assert batchrecv.run(None, ["N", json.dumps(rows)]) == 0
    out = capsys.readouterr().out
    assert f"@@N 1 {EXIT_PROFILE}\n" in out and f"@@N 2 {EXIT_PROFILE}\n" in out and sent == []
    batchrecv.run(None, ["N", json.dumps(rows)])
    assert "@@N 1 0\n" in capsys.readouterr().out and len(sent) == 2


# ── the two start-up shortcuts ──────────────────────────────────────────────────────────────────
def _launcher():
    """(bin/cct's _plain_dirs, the pattern it carries), without running the script."""
    tree = ast.parse(open(os.path.join(BIN, "cct"), encoding="utf-8").read())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_plain_dirs")
    line = next(
        n for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "_PROFILE_LINE"
    )
    ns = {"os": os}
    exec(compile(ast.Module([line, fn], []), "bin/cct", "exec"), ns)  # noqa: S102 -- just these two
    return ns["_plain_dirs"], [ns["_PROFILE_LINE"]]


# shape -> (profile, does the fast path answer by itself)
SHAPES = {
    "plain": ("CCT_DIR={d}\n", True),
    "exported": ("export CCT_DIR={d}\n", True),
    "quoted": ("CCT_DIR='{d}'\n", True),
    "quoted hash": ('CCT_DIR="{d}#x"\n', True),
    "no newline at the end": ("CCT_DIR={d}", True),
    "windows line ends": ("CCT_DIR={d}\r\n", True),
    "indented export": ("  export CCT_DIR={d}\n", True),
    "tab after export": ("export\tCCT_DIR={d}\n", True),
    "comment glued on": ("CCT_DIR={d}#old\n", True),
    "comment after a space": ("CCT_DIR={d} # old\n", True),
    "commented-out line": ("# CCT_DIR=/old\nCCT_DIR={d}\n", True),
    "a longer key": ("CCT_DIR={d}\nXCCT_DIR=/no\n", True),
    "both keys": ("CCT_DIR=/no\nCCT_HB_DIR={d}/heartbeats\n", True),
    "repeated key": ("CCT_DIR=/first\nCCT_DIR={d}\n", False),
    "repeated in two forms": ("  export CCT_DIR=/first\nCCT_DIR={d}\n", False),
    "half a quote": ('CCT_DIR="{d}\n', True),
    "malformed": ("CCT_DIR={d} x\n", False),
    "form feed": ("CCT_DIR={d}\x0c\n", True),
    "home": ("CCT_DIR=$HOME/x\n", False),
    "tilde": ("CCT_DIR=~/x\n", False),
}


@pytest.mark.parametrize("shape", SHAPES)
def test_prc_10_the_fast_path_reads_the_directory_the_real_parser_reads(home, shape):
    text, certain = SHAPES[shape]
    (home / ".cct" / "config").write_bytes(text.format(d=home / "state").encode())
    plain_dirs, _ = _launcher()
    got = plain_dirs(("CCT_DIR", "CCT_HB_DIR"))
    assert (got is not None) is certain
    if got is not None:
        at = got[1].get("CCT_DIR") or os.path.join(got[0], ".cct")
        hb = got[1].get("CCT_HB_DIR") or os.path.join(at, "heartbeats")
        assert (at, hb) == (Config.from_env().cct_dir, Config.from_env().hb_dir)


def test_prc_11_the_fast_path_is_never_certain_about_a_profile_it_cannot_read(home, monkeypatch):
    plain_dirs, patterns = _launcher()
    assert patterns == [config._PROFILE_LINE.pattern]  # the copy is a copy
    prof = home / ".cct" / "config"
    prof.write_bytes(b"# caf\xe9\n")
    assert plain_dirs(("CCT_DIR",)) is None
    prof.unlink()
    assert plain_dirs(("CCT_DIR",)) == (str(home), {})  # absent: the defaults
    monkeypatch.setenv("CCT_DIR", "")
    assert plain_dirs(("CCT_DIR",)) is None  # set but empty: not the default directory
    monkeypatch.setenv("CCT_DIR", "/env")
    prof.write_text("CCT_DIR=/profile\n")
    assert plain_dirs(("CCT_DIR",)) == (str(home), {"CCT_DIR": "/env"})
    prof.unlink()
    prof.mkdir()
    assert plain_dirs(("CCT_DIR",)) is None


@pytest.mark.parametrize("argv", [["outbox", "--revive"], ["_hb-status", "nosuch"]])
def test_prc_12_the_real_launcher_refuses_where_it_used_to_exit_0(home, argv):
    prof = home / ".cct" / "config"
    prof.unlink()
    prof.mkdir()
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    cmd = [sys.executable, os.path.join(BIN, "cct"), *argv]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=60, check=False)
    assert (r.returncode, r.stdout) == (EXIT_PROFILE, "") and "EISDIR" in r.stderr


def test_prc_13_the_status_shim_never_hides_a_heartbeat_the_real_parser_finds(home, tmp_path):
    where = tmp_path / "shim"
    where.mkdir()
    shutil.copy(os.path.join(BIN, "cct-hb-status"), where / "cct-hb-status")
    (where / "cct").write_text("#!/bin/sh\necho REACHED\n")
    (where / "cct").chmod(0o755)
    prof = home / ".cct" / "config"

    def reached():
        cmd = [str(where / "cct-hb-status"), "live"]
        env = {"PATH": os.environ["PATH"], "HOME": str(home)}
        return "REACHED" in subprocess.run(cmd, env=env, capture_output=True, text=True).stdout

    found = {}
    shapes = {k: v[0] for k, v in SHAPES.items() if k != "half a quote"}  # not a usable path
    for i, (shape, text) in enumerate(shapes.items()):
        prof.write_bytes(text.format(d=tmp_path / f"s{i}").encode())
        hb = Config.from_env().hb_dir
        assert hb.startswith(str(tmp_path)), hb
        os.makedirs(hb, exist_ok=True)
        open(os.path.join(hb, "live.json"), "w").close()
        found[shape] = reached()
    assert [shape for shape, seen in found.items() if not seen] == []
    (home / ".cct" / "heartbeats" / "live.json").unlink()  # "malformed" meant the default dir
    prof.write_text("CCT_HUMAN=alice\n# CCT_DIR=/old#1\n")
    assert not reached()  # nothing relocated, no heartbeat: still the 1 ms exit
    prof.unlink()
    assert not reached()
    prof.mkdir()
    assert reached()  # unreadable: the real cct refuses
