"""Logs that rotate by size keep every generation (USER's rule: history is never deleted).

One helper, `errlog.rotate`, for errors.jsonl, clip-audit.log and the two shadow logs.
"""

import json
import os

import pytest

from cct import channels, cli, clip, errlog, shadow
from cct.config import Config


def _write(path, text):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _all(path):
    return "".join(_read(f) for f in [*errlog.generations(path), path] if os.path.exists(f))


@pytest.fixture
def log(tmp_path):
    return str(tmp_path / "x.log")


@pytest.fixture
def cfg(tmp_path):
    return Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})


def test_lg_01_every_rotation_takes_a_new_name(log):
    _write(log + ".1", "old1 ")
    _write(log + ".3", "old3 ")
    for i in range(5):
        _write(log, f"g{i} ")
        assert errlog.rotate(log)
    names = [os.path.basename(f) for f in errlog.generations(log)]
    assert names == ["x.log.3", "x.log.1", *(f"x.log.{n:06d}" for n in range(1, 6))]
    assert _all(log) == "old3 old1 g0 g1 g2 g3 g4 "


def test_lg_02_only_six_digits_or_more_are_a_number(log):
    for other in (".1", ".2", ".tmp", ".lock", ".00007", ".000009.gz", ".000008x"):
        _write(log + other, "")
    _write(log + ".1000000", "far ")
    _write(log, "next ")
    assert errlog.rotate(log)
    assert _read(log + ".1000001") == "next "


def test_lg_03_a_folder_that_cannot_be_listed_means_no_rotation(log, monkeypatch):
    _write(log + ".000001", "first ")
    _write(log, "big ")

    def refuse(d):
        raise PermissionError(13, "no listing", d)

    with monkeypatch.context() as m:
        m.setattr(errlog.os, "listdir", refuse)
        assert not errlog.rotate(log)
        assert errlog.generations(log) == []
    assert _all(log) == "first big "


@pytest.mark.parametrize("fresh", ["", "small "])
def test_lg_04_two_writers_that_both_saw_it_big_lose_nothing(log, monkeypatch, fresh):
    """The other writer rotates between our listing and our reservation, so our number is taken;
    then `path` is gone, or is its new small file."""
    _write(log, "big ")
    real = errlog._numbers
    other = []

    def listed_then_overtaken(p):
        got = real(p)
        if not other:
            other.append(True)
            assert errlog.rotate(p)
            if fresh:
                _write(p, fresh)
        return got

    monkeypatch.setattr(errlog, "_numbers", listed_then_overtaken)
    assert errlog.rotate(log) is bool(fresh)
    monkeypatch.undo()
    assert _all(log) == "big " + fresh
    # the loser took back only the empty name it had reserved
    assert [os.path.getsize(f) for f in errlog.generations(log)] == [4, 6][: 1 + bool(fresh)]


def test_lg_05_a_kill_between_reserving_and_renaming_loses_nothing(log, monkeypatch):
    _write(log, "one ")

    def killed(src, dst):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(errlog.os, "rename", killed)
        with pytest.raises(KeyboardInterrupt):
            errlog.rotate(log)
    assert _all(log) == "one "
    assert errlog.rotate(log)
    assert _read(log + ".000002") == "one " and _read(log + ".000001") == ""


# ── the four callers ────────────────────────────────────────────────────────────────────────────
def _errors(cfg, i):
    assert errlog.record(cfg.cct_dir, "c", f"row {i}", now=float(i))


def _audit(cfg, i):
    assert clip._audit(cfg, ["x"], "refused", f"row {i}")


def _shadow(cfg, i):
    shadow._log(cfg, {"signature": f"row {i}"})


def _channel(cfg, i):
    path = os.path.join(cfg.cct_dir, "channel.jsonl")
    channels.shadow_log(path, {"signature": f"row {i}"}, cap=1)


CALLERS = [
    (_errors, "errors.jsonl"),
    (_audit, clip.AUDIT_NAME),
    (_shadow, "shadow/disagreements.jsonl"),
    (_channel, "channel.jsonl"),
]


@pytest.fixture
def tiny(monkeypatch):
    monkeypatch.setattr(errlog, "MAX_BYTES", 1)
    monkeypatch.setattr(clip, "AUDIT_MAX_BYTES", 1)
    monkeypatch.setattr(shadow, "LOG_MAX_BYTES", 1)


def _said(path):
    rows = [json.loads(ln) for ln in _all(path).splitlines()]
    return [r.get("signature") or r["reason"] for r in rows]


@pytest.mark.parametrize(("write", "name"), CALLERS)
def test_lg_06_no_log_ever_loses_a_row(cfg, tiny, write, name):
    for i in range(9):
        write(cfg, i)
    path = os.path.join(cfg.cct_dir, name)
    assert _said(path) == [f"row {i}" for i in range(9)]
    assert len(errlog.generations(path)) >= 4  # the old schemes kept 1 or 3
    assert not os.path.exists(path + ".1")


@pytest.mark.parametrize(("write", "name"), CALLERS)
def test_lg_07_a_rotation_that_fails_never_costs_the_row(cfg, tiny, monkeypatch, write, name):
    write(cfg, 0)

    def refuse(src, dst):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(errlog.os, "rename", refuse)
    write(cfg, 1)
    write(cfg, 2)
    path = os.path.join(cfg.cct_dir, name)
    assert _said(path) == ["row 0", "row 1", "row 2"]
    assert errlog.generations(path) == []  # it grows on, and no empty name is left


@pytest.mark.parametrize("gone", [False, True])
def test_lg_08_a_writer_that_waited_through_a_rotation_does_not_rotate_the_new_file(
    cfg, monkeypatch, gone
):
    """It holds the moved file (big) while `path` is the new one, or is not there yet."""
    path = errlog.path(cfg.cct_dir)
    _errors(cfg, 0)
    monkeypatch.setattr(errlog, "MAX_BYTES", 1)
    real = errlog.fcntl.flock

    def rotated_while_we_waited(fh, op):  # one row takes the lock once
        assert errlog.rotate(path)
        if not gone:
            _write(path, '{"ts": 5, "signature": "new file"}\n')
        return real(fh, op)

    monkeypatch.setattr(errlog.fcntl, "flock", rotated_while_we_waited)
    _errors(cfg, 1)
    assert len(errlog.generations(path)) == 1
    assert _said(path) == ["row 0", "row 1"] + ["new file"] * (not gone)


# ── reading ─────────────────────────────────────────────────────────────────────────────────────
def test_lg_09_a_limit_stops_at_the_newest_files_that_hold_enough(cfg, tiny, monkeypatch, capsys):
    for i in range(12):
        _errors(cfg, i)
    assert len(errlog.read(cfg.cct_dir)) == 12
    few = errlog.read(cfg.cct_dir, limit=3)
    assert 3 < len(few) < 12 and few[-1]["signature"] == "row 11"
    assert cli.cmd_errors(cfg, ["-n", "3"]) == 0
    out = capsys.readouterr().out
    assert "row 9" in out and "row 8" not in out and "older not shown" in out
    assert cli.cmd_errors(cfg, ["-n", "3", "--by-signature"]) == 0
    assert "12 error(s), 12 signature(s)" in capsys.readouterr().out


def test_lg_10_since_skips_a_generation_written_before_it(cfg, tiny):
    for i in range(4):
        _errors(cfg, i)
    path = errlog.path(cfg.cct_dir)
    first = errlog.generations(path)[0]
    held = len(_read(first).splitlines())
    os.utime(first, (1, 1))
    assert len(errlog.read(cfg.cct_dir, since=0.0)) == 4
    # its rows are newer than `since` by their ts, so only the file time can have left them out
    _write(first, _read(first).replace('"ts": 0.0', '"ts": 9.0').replace('"ts": 1', '"ts": 9'))
    os.utime(first, (1, 1))
    assert len(errlog.read(cfg.cct_dir, since=2.0)) == 4 - held


def test_lg_11_a_rotation_during_the_read_shows_every_row_once(cfg, monkeypatch):
    _errors(cfg, 0)
    path = errlog.path(cfg.cct_dir)
    real = errlog.generations
    monkeypatch.setattr(errlog, "generations", lambda p: errlog.rotate(p) and real(p))
    assert [r["signature"] for r in errlog.read(cfg.cct_dir)] == ["row 0"]
    monkeypatch.undo()
    assert len(errlog.generations(path)) == 1
