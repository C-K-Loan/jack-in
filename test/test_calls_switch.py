"""`cct calls [status|off|on]` (plugins/calls/switch.py), with its fixed places in a temp folder."""

import json
import os
import types

import pytest

from cct import isolation
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError
from plugins.calls import oldhost, switch


@pytest.fixture
def lab(iso, tmp_path, monkeypatch):
    (tmp_path / "ask").mkdir()
    monkeypatch.setattr(switch, "OFF", str(tmp_path / "ask" / "off"))
    monkeypatch.setattr(switch, "LIVE", str(tmp_path / "live"))
    for name in ("HOST", "DASH", "HELD"):  # no call host, whatever this computer has
        monkeypatch.setattr(oldhost, name, str(tmp_path / name))
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    return Config.from_env(iso.env)


def _audit(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl")) as f:
        return [(r["verb"], r["verdict"]) for r in map(json.loads, f)]


def test_anyone_switches_off_and_only_the_human_on(lab, monkeypatch, capsys):
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "an agent")
    assert switch.command(lab, ["off"]) == 0
    assert switch.command(lab, ["off"]) == 0  # again: fine
    with pytest.raises(CctError, match="cct calls on: refused: this lets voice calls") as e:
        switch.command(lab, ["on"])
    assert e.value.exit_code == EXIT_BLOCKED
    assert os.path.exists(switch.OFF)
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    capsys.readouterr()
    assert switch.command(lab, ["on"]) == 0
    assert not os.path.exists(switch.OFF)
    assert capsys.readouterr().out == "cct calls: on\n"
    assert switch.command(lab, ["on"]) == 0
    assert capsys.readouterr().out == "cct calls: already on\n"
    assert _audit(lab) == [
        ("calls off", "ok"),
        ("calls off", "ok"),
        ("calls on", "refused"),
        ("calls on", "ok"),
    ]


def test_off_where_nothing_is_installed(lab, monkeypatch, capsys):
    monkeypatch.setattr(switch, "OFF", "/nonexistent/ask/off")
    with pytest.raises(CctError, match="is not installed") as e:
        switch.command(lab, ["off"])
    assert e.value.exit_code == EXIT_BLOCKED
    assert switch.command(lab, []) == 0
    out = capsys.readouterr().out
    assert out == "cct calls: the audio service is not installed on this machine\nno call is up\n"


def test_status(lab, capsys):
    assert switch.command(lab, ["status"]) == 0
    assert capsys.readouterr().out == "cct calls: on\nno call is up\n"
    with open(switch.LIVE, "w") as f:
        json.dump({"since": 0, "pid": 7}, f)
    rows = [
        {"ts": n, "ev": "start", "id": "x", "peer": "192.0.2.1", "app": "pressed"} for n in range(5)
    ]
    rows.append({"ts": 9, "ev": "end", "id": "x", "secs": 61, "why": "hung up"})
    with open(os.path.join(lab.cct_dir, "calls.jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    os.close(os.open(switch.OFF, os.O_CREAT))
    assert switch.command(lab, []) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "cct calls: switched off (cct calls on)"
    assert out[1].startswith("a call is up since ") and out[1].endswith("(process 7)")
    assert len(out) == 2 + switch.SHOWN
    assert out[2].endswith("start   192.0.2.1, pressed")
    assert out[-1].endswith("end     61 s, hung up")


@pytest.mark.parametrize("argv", [["maybe"], ["off", "now"]])
def test_usage(lab, argv):
    with pytest.raises(CctError, match="usage: cct calls") as e:
        switch.command(lab, argv)
    assert e.value.exit_code == EXIT_USAGE


@pytest.fixture
def old(lab, monkeypatch):
    """A host that was not migrated, whose service holds nothing yet."""
    monkeypatch.setattr(oldhost, "_owners", lambda: (7001, 7002))
    return lab


def test_an_old_host_holds_the_switch_until_root_lets_go(old, monkeypatch, capsys):
    os.close(os.open(oldhost.HELD, os.O_CREAT))
    assert switch.command(old, []) == 0
    assert capsys.readouterr().out.startswith("cct calls: switched off")
    assert switch.command(old, ["off"]) == 0
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "an agent")
    with pytest.raises(CctError, match="refused"):
        switch.command(old, ["on"])
    assert os.path.exists(switch.OFF)
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: "")
    capsys.readouterr()
    assert switch.command(old, ["on"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("cct calls: still off.")
    assert out.endswith(f"  sudo {oldhost.RELEASE}\n")
    assert os.path.exists(oldhost.HELD) and not os.path.exists(switch.OFF)
    os.unlink(oldhost.HELD)
    assert switch.command(old, ["on"]) == 0
    assert capsys.readouterr().out == "cct calls: already on\n"


def test_after_the_migration_the_held_file_says_nothing(lab, monkeypatch, capsys):
    os.close(os.open(oldhost.HELD, os.O_CREAT))
    monkeypatch.setattr(oldhost, "_owners", lambda: (7002, 7002))
    assert switch.command(lab, []) == 0
    assert capsys.readouterr().out.startswith("cct calls: on\n")


def test_off_on_an_old_host_waits_for_the_service(old, monkeypatch, capsys):
    now, holds = [0.0], [True]

    def sleep(seconds):
        now[0] += seconds
        if holds[0]:
            os.close(os.open(oldhost.HELD, os.O_CREAT))
        else:
            os.unlink(switch.OFF)  # another process takes the request back

    clock = types.SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(switch, "time", clock)
    assert switch.command(old, ["off"]) == 0
    assert capsys.readouterr().out.startswith("cct calls: off.")
    os.unlink(oldhost.HELD)
    holds[0] = False
    assert switch.command(old, ["off"]) == 1
    got = capsys.readouterr()
    assert got.out == "" and got.err.endswith(f"  sudo touch {oldhost.HELD}\n")
    assert now[0] >= switch.HOLD_S
