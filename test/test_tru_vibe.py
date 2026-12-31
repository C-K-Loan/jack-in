"""TRV: vibe's "Trust this folder?" dialog must not park a spawn (SPAWN-TRUST, list flavour).

Unit tier: the strict reader/writer of `trusted_folders.toml`, the merge dispositions, the lock, the
catalog entry for the dialog (test/fixtures/vibe-trust.txt, made up). The one end-to-end
proof (a real vibe in a throwaway home, no dialog) is test_tru_vibe_live.py (opt-in).
"""

import fcntl
import os
import time

import pytest
from test_tru import _cfg

from cct import lifecycle, prompts, trust
from cct.engines import ENGINES

pytestmark = pytest.mark.srcscan

VIBE = ENGINES["vibe"]
FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def _file(tmp_path):
    return tmp_path / ".vibe" / "trusted_folders.toml"


def _pane(name="vibe-trust.txt"):
    with open(os.path.join(FIX, name)) as fh:
        return "".join(ln for ln in fh if not ln.startswith("# "))


# ── the reader / writer ─────────────────────────────────────────────────────
def test_trv_01_the_reader_takes_vibes_shape_and_nothing_else():
    assert trust.parse_lists("") == {"trusted": [], "untrusted": []}
    assert trust.parse_lists("trusted = []\nuntrusted = []\n") == {"trusted": [], "untrusted": []}
    text = (
        '# mine\ntrusted = [\n    "/a b",  # why\n    \'/lit\',\n    "/\\u00e9",\n]\n'
        'untrusted = ["/x"]'
    )
    assert trust.parse_lists(text) == {"trusted": ["/a b", "/lit", "/é"], "untrusted": ["/x"]}
    for bad in (
        "[table]\nx = 1\n",  # another shape
        "trusted = []\ntrusted = []\n",  # a key twice
        'trusted = ["a"\n',  # unterminated
        "trusted = [1]\n",  # not a string
        'trusted = ["a" "b"]\n',  # no comma
        'trusted = ["\\q"]\n',  # an escape JSON cannot read
    ):
        assert trust.parse_lists(bad) is None, bad


def test_trv_02_the_writer_is_vibes_own_layout_and_round_trips():
    lists = {"trusted": ["/a", "/é"], "untrusted": []}
    text = trust.dump_lists(lists)
    assert text == 'trusted = [\n    "/a",\n    "/é",\n]\nuntrusted = []\n'
    assert trust.parse_lists(text) == lists


# ── the merge ───────────────────────────────────────────────────────────────
def test_trv_03_a_fresh_home_gets_the_cwd_owner_only_and_a_second_call_writes_nothing(tmp_path):
    cwd = tmp_path / "proj"
    cwd.mkdir()
    cfg = _cfg(tmp_path)
    assert trust.pretrust(cfg, VIBE, {}, str(cwd)) == "added"
    f = _file(tmp_path)
    assert trust.parse_lists(f.read_text()) == {"trusted": [str(cwd.resolve())], "untrusted": []}
    assert f.stat().st_mode & 0o777 == 0o600
    before = f.stat()
    assert trust.pretrust(cfg, VIBE, {}, str(cwd)) == "already"
    assert (f.stat().st_ino, f.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert not [p for p in f.parent.iterdir() if "cct-trust" in p.name]  # no tmp left behind


def test_trv_04_other_entries_survive_in_both_lists_and_the_mode_is_kept(tmp_path):
    cwd = tmp_path / "proj"
    cwd.mkdir()
    f = _file(tmp_path)
    f.parent.mkdir()
    f.write_text('trusted = [\n    "/keep/one",\n]\nuntrusted = [\n    "/no/way",\n]\n')
    f.chmod(0o644)
    assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(cwd)) == "added"
    assert trust.parse_lists(f.read_text()) == {
        "trusted": ["/keep/one", str(cwd.resolve())],
        "untrusted": ["/no/way"],
    }
    assert f.stat().st_mode & 0o777 == 0o644


def test_trv_05_only_the_spawns_own_physical_cwd_is_trusted(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(link)) == "added"
    got = trust.parse_lists(_file(tmp_path).read_text())["trusted"]
    assert got == [str(real)]  # the resolved path vibe looks up; never the parent, never a glob


def test_trv_06_an_explicit_refusal_is_not_overridden(tmp_path):
    cwd = tmp_path / "proj"
    cwd.mkdir()
    f = _file(tmp_path)
    f.parent.mkdir()
    text = f'trusted = []\nuntrusted = [\n    "{cwd.resolve()}",\n]\n'
    f.write_text(text)
    assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(cwd)) == "declined"
    assert f.read_text() == text


def test_trv_07_a_file_that_is_not_vibes_is_left_byte_for_byte(tmp_path, capsys):
    f = _file(tmp_path)
    f.parent.mkdir()
    f.write_text("[oops]\nx = 1\n")
    assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(tmp_path)) == "unreadable"
    assert f.read_text() == "[oops]\nx = 1\n"


def test_trv_08_the_home_is_vibe_home_when_set_else_dot_vibe(tmp_path):
    elsewhere = tmp_path / "vh"
    cfg = _cfg(tmp_path, VIBE_HOME=str(elsewhere))
    assert trust.list_file(cfg, VIBE, {}) == str(elsewhere / "trusted_folders.toml")
    # the env the engine will receive wins over cct's own
    assert trust.list_file(cfg, VIBE, {"VIBE_HOME": "~/x"}) == os.path.expanduser(
        "~/x/trusted_folders.toml"
    )
    assert trust.list_file(_cfg(tmp_path), VIBE, {}) == str(_file(tmp_path))
    assert trust.pretrust(cfg, VIBE, {}, str(tmp_path)) == "added"
    assert (elsewhere / "trusted_folders.toml").exists()
    assert not _file(tmp_path).exists()  # the decoy default is not written


def test_trv_09_vibes_own_lock_is_honoured_and_a_timeout_is_not_a_failure(tmp_path, monkeypatch):
    (tmp_path / ".vibe").mkdir()
    monkeypatch.setattr(trust, "_LOCK_WAIT_S", 0.15)
    with open(tmp_path / ".vibe" / ".trusted_folders.toml.lock", "ab") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        t0 = time.monotonic()
        assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(tmp_path)) == "locked"
        assert time.monotonic() - t0 >= 0.15
    assert not _file(tmp_path).exists()
    assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(tmp_path)) == "added"  # lock released


def test_trv_10_a_failure_is_surfaced_never_fatal_and_leaves_no_tmp(tmp_path, monkeypatch, capsys):
    def boom(*_a):
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    assert trust.pretrust(_cfg(tmp_path), VIBE, {}, str(tmp_path)) == "failed"
    assert "pre-trust of" in capsys.readouterr().err
    assert not [p for p in (tmp_path / ".vibe").iterdir() if "cct-trust" in p.name]


def test_trv_11_the_spawn_hook_pretrusts_and_says_so(tmp_path, capsys):
    cwd = tmp_path / "proj"
    cwd.mkdir()
    assert lifecycle._pretrust_cwd(_cfg(tmp_path), VIBE, {}, str(cwd)) == "added"
    assert f"pre-trusted {cwd.resolve()} for vibe" in capsys.readouterr().err


# ── the catalog ─────────────────────────────────────────────────────────────
def test_trv_20_the_real_trust_dialog_is_recognised_and_answered_by_its_digit():
    det = prompts.detect("vibe", _pane(), quiet=1)
    assert (det.kind, det.form) == ("trust", "trust")
    assert [(o["n"], o["label"], o["key"]) for o in det.options] == [
        (1, "Trust folder", "1"),
        (2, "Don't trust", "2"),
    ]
    assert det.question == "/work/proj"
    assert "digit" in det.keys  # not the generic "Up/Down to Yes / No"
    # vibe's other screens are not it
    for ready in ("vibe-live-send.txt", "vibe-live-permission.txt", "vibe-signin.txt"):
        got = prompts.detect("vibe", _pane(ready), quiet=1)
        assert got is None or got.kind != "trust"


def test_trv_21_side_by_side_options_split_one_per_row():
    assert prompts._split_inline("  1. A b    2. C    3. D e") == ["  1. A b", "2. C", "3. D e"]
    assert prompts._split_inline("  1. only one") == ["  1. only one"]
    assert prompts._split_inline("see 1. x and 2. y") == ["see 1. x and 2. y"]  # single spaces
