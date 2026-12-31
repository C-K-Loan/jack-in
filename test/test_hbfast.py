"""cct-39 — `cct _hb-status <name>` is on tmux's status line for EVERY session every
status-interval (1 s in USER's tmux.conf): it must cost ~nothing when there is no heartbeat.

bin/cct decides that BEFORE importing the cct package: no heartbeat file means empty output, so
only a session with a heartbeat file pays for the full start. These tests run the real entry
point under `-X importtime` and read from it whether cct.cli was imported.
"""

import os
import subprocess
import sys

CCT_BIN = os.path.join(os.path.dirname(__file__), "..", "bin", "cct")


def _run(home, *args, env=None):
    e = {"PATH": os.environ["PATH"], "HOME": str(home), **(env or {})}
    r = subprocess.run(
        [sys.executable, "-X", "importtime", CCT_BIN, *args],
        env=e,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return r, "cct.cli" in r.stderr


def test_hb_01_no_heartbeat_file_exits_without_importing_cct(tmp_path):
    r, imported = _run(tmp_path, "_hb-status", "nosuch")
    assert (r.returncode, r.stdout) == (0, "") and not imported


def test_hb_02_an_existing_heartbeat_file_takes_the_full_path(tmp_path):
    hb = tmp_path / ".cct" / "heartbeats"
    hb.mkdir(parents=True)
    (hb / "live.json").write_text("{}")
    r, imported = _run(tmp_path, "_hb-status", "live")
    assert r.returncode == 0 and imported  # the real handler decided (here: dead pid -> empty)


def test_hb_03_env_and_profile_relocation_are_honoured(tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "live.json").write_text("{}")
    _, imported = _run(tmp_path, "_hb-status", "live", env={"CCT_HB_DIR": str(other)})
    assert imported  # env CCT_HB_DIR -> file exists there
    cfgdir = tmp_path / ".cct"
    cfgdir.mkdir()
    (cfgdir / "config").write_text(f"export CCT_HB_DIR={other}\n")
    _, imported = _run(tmp_path, "_hb-status", "live")
    assert imported  # the profile relocates it, and the file exists there
    _, imported = _run(tmp_path, "_hb-status", "absent")
    assert not imported  # same dir, no such file: still the fast exit
    (cfgdir / "config").write_text(f'CCT_HB_DIR="{other}"\n')
    _, imported = _run(tmp_path, "_hb-status", "live")
    assert imported  # quoted form is read too


def test_hb_04_anything_unusual_falls_back_to_the_real_parser(tmp_path):
    cfgdir = tmp_path / ".cct"
    cfgdir.mkdir()
    for line in ("CCT_HB_DIR=$HOME/x\n", "CCT_HB_DIR=~/x\n", "CCT_HB_DIR=\n", "CCT_DIR=a b\n"):
        (cfgdir / "config").write_text(line)
        _, imported = _run(tmp_path, "_hb-status", "nosuch")
        assert imported, line
    (cfgdir / "config").write_text("CCT_DIR=/a\nCCT_DIR=/b\nCCT_HB_DIR=/c\n")
    assert _run(tmp_path, "_hb-status", "nosuch")[1]  # repeated keys: not worth guessing
    (cfgdir / "config").unlink()
    for name in ("../x", ".hid", "a/b"):
        assert _run(tmp_path, "_hb-status", name)[1], name  # path-like names: never skipped
    assert _run(tmp_path, "_hb-status")[1]  # wrong arity: the normal path (usage)
    cfgdir.joinpath("config").mkdir()
    assert _run(tmp_path, "_hb-status", "nosuch")[1]  # unreadable profile: normal path


def test_hb_05_dash_health_peek_is_cached_per_pane(monkeypatch):
    """The dash used to spawn `cct peek --json` per candidate pane per refresh (100/min)."""
    import importlib.util

    dash = os.path.join(os.path.dirname(__file__), "..", "dash")
    monkeypatch.syspath_prepend(dash)
    spec = importlib.util.spec_from_file_location("dash_app_cct39", os.path.join(dash, "app.py"))
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    calls = []
    monkeypatch.setattr(app, "_health_warnings_uncached", lambda n: calls.append(n) or ["w"])
    assert app._health_warnings("a") == ["w"] and app._health_warnings("a") == ["w"]
    assert calls == ["a"]  # the second pass in the TTL reused the answer
    app._health_warnings("b")
    assert calls == ["a", "b"]  # per pane, not global
    app._HEALTH["a"] = (app._HEALTH["a"][0] - app.HEALTH_TTL - 1, ["w"])
    app._health_warnings("a")
    assert calls == ["a", "b", "a"]  # expired -> fresh peek
    # bypass-only candidate: 300 s TTL; a dialog pane keeps 60 s
    assert app.HEALTH_BYPASS_TTL == 300.0 and app.HEALTH_TTL == 60.0
    app._health_warnings("c", True)
    app._HEALTH["c"] = (app._HEALTH["c"][0] - app.HEALTH_TTL - 1, ["w"])  # 61 s old
    app._health_warnings("c", True)
    assert calls[-1] == "c" and calls.count("c") == 1  # still cached under the bypass TTL
    app._health_warnings("c", False)
    assert calls.count("c") == 2  # a dialog pane re-peeks at 60 s
    app._HEALTH["c"] = (app._HEALTH["c"][0] - app.HEALTH_BYPASS_TTL - 1, ["w"])
    app._health_warnings("c", True)
    assert calls.count("c") == 3  # bypass TTL expired
    # the poll loop: a bypass footer alone is bypass_only, a dialog marker is not
    seen = {}
    monkeypatch.setattr(app, "_health_warnings", lambda n, b=False: seen.update({n: b}) or [])
    monkeypatch.setattr(
        app, "tmux_sessions", lambda: {n: {"dead": False, "wactivity": 1} for n in ("byp", "dlg")}
    )
    monkeypatch.setattr(app, "transcript_index_cached", dict)
    foot = "\u276f\n\u23f5\u23f5 bypass permissions on (shift+tab to cycle)\n"
    dlg = "1. Yes\nEnter to confirm\n" + foot
    monkeypatch.setattr(app, "_captures", lambda *a: {"byp": foot, "dlg": dlg})
    app.poll_states_once([{"name": n, "engine": "claude"} for n in ("byp", "dlg")], {})
    assert seen == {"byp": True, "dlg": False}


SH = os.path.join(os.path.dirname(__file__), "..", "bin", "cct-hb-status")


def _fake_cct(tmp_path):
    """A copy of the script next to a fake `cct` that records being reached."""
    import shutil

    d = tmp_path / "bin"
    d.mkdir()
    shutil.copy(SH, d / "cct-hb-status")
    (d / "cct").write_text('#!/bin/sh\necho REACHED "$@"\n')
    (d / "cct").chmod(0o755)
    return str(d / "cct-hb-status")


def test_hb_06_shell_shim_skips_python_unless_a_heartbeat_file_exists(tmp_path):
    shim = _fake_cct(tmp_path)
    home = tmp_path / "home"
    (home / ".cct" / "heartbeats").mkdir(parents=True)

    def run(name, env=None):
        e = {"PATH": os.environ["PATH"], "HOME": str(home), **(env or {})}
        return subprocess.run([shim, name], env=e, capture_output=True, text=True, check=False)

    assert run("nosuch").stdout == ""  # no file: nothing printed, the real cct never started
    (home / ".cct" / "heartbeats" / "live.json").write_text("{}")
    assert run("live").stdout == "REACHED _hb-status live\n"
    assert run("a/b").stdout.startswith("REACHED")  # path-like name: real handler decides
    assert run("").stdout.startswith("REACHED")
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "x.json").write_text("{}")
    assert run("x", {"CCT_HB_DIR": str(other)}).stdout.startswith("REACHED")
    assert run("y", {"CCT_HB_DIR": str(other)}).stdout == ""
    assert run("nosuch", {"CCT_HB_DIR": "$HOME/x"}).stdout.startswith("REACHED")
    cfg = home / ".cct" / "config"
    cfg.write_text(f"export CCT_HB_DIR={other}\n")
    assert run("x").stdout.startswith("REACHED") and run("y").stdout == ""
    cfg.write_text("CCT_DIR=/a\nCCT_DIR=/b\nCCT_HB_DIR=/c\n")
    assert run("nosuch").stdout.startswith("REACHED")  # repeated keys: not worth guessing


def test_hb_07_handler_prints_nothing_for_a_non_dict_state_or_a_dead_pid(monkeypatch):
    """bin/cct now answers the no-file case, so the handler's own early return is pinned here."""
    import io

    from cct import heartbeat

    monkeypatch.setattr(heartbeat, "_state", lambda cfg, name: "x")
    for state in ([1, 2], {"pid": 2**22 + 12345, "started_at": 1}):
        monkeypatch.setattr(heartbeat, "_read_state", lambda path, s=state: s)
        out = io.StringIO()
        assert heartbeat.hb_status(None, None, "n", out=out) == 0  # type: ignore[arg-type]
        assert out.getvalue() == ""


def _profile_shapes(home, live):
    """(profile text, True when the profile must relocate CCT_DIR to `live`)."""
    default = home / ".cct"
    return [
        (f"CCT_DIR={default}\nCCT_DIR={live}\n", True),  # the last line wins
        (f"  export CCT_DIR={live}\n", True),
        (f"\tCCT_DIR={live}\n", True),
        (f"export  CCT_DIR={live}\n", True),
        (f"CCT_DIR={live}#moved\n", True),
        (f"CCT_DIR={live} # moved\n", True),
        (f'CCT_DIR="{live}"\n', True),
        (f"CCT_DIR='{live}'\n", True),
        (f"CCT_DIR={live}\r\n", True),
        (f"# note\rCCT_DIR={live}\n", True),
        (f"# CCT_DIR and CCT_HB_DIR: see the docs\n# CCT_DIR=/x\nCCT_DIR={live}\n", True),
        (f"CCT_HB_DIR={live}/heartbeats\nCCT_DIR=/x\n", True),
        (f"#CCT_DIR={live}\n", False),
        (f"CCT_ROLE=CCT_DIR={live}\n", False),
        (f"CCT_DIR={live} oops\n", False),  # malformed: the real parser drops the line
        ("", False),
    ]


def test_hb_08_every_profile_shape_gives_the_real_parsers_answer(tmp_path):
    """Both fast paths against cct/config.py: a heartbeat where the real parser looks is reached."""
    from cct import config

    shim = _fake_cct(tmp_path)
    home, live = tmp_path / "home", tmp_path / "moved"
    (home / ".cct").mkdir(parents=True)
    (live / "heartbeats").mkdir(parents=True)
    (live / "heartbeats" / "n.json").write_text("{}")
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    for text, moved in _profile_shapes(home, live):
        prof = home / ".cct" / "config"
        prof.write_bytes(text.encode())
        vals = config._load_profile(str(prof))
        real = vals.get("CCT_HB_DIR") or vals.get("CCT_DIR", "") + "/heartbeats"
        assert (real == f"{live}/heartbeats") is moved, text
        r = subprocess.run([shim, "n"], env=env, capture_output=True, text=True, check=False)
        reached = r.stdout == "REACHED _hb-status n\n"
        imported = _run(home, "_hb-status", "n")[1]
        if moved:
            assert reached and imported, text
        else:  # a full start is always allowed; an answer without one must be the empty default
            assert r.stdout in ("", "REACHED _hb-status n\n") and r.returncode == 0, text


def test_hb_09_plain_and_commented_profiles_keep_the_fast_path(tmp_path):
    shim = _fake_cct(tmp_path)
    home = tmp_path / "home"
    (home / ".cct").mkdir(parents=True)
    env = {"PATH": os.environ["PATH"], "HOME": str(home)}
    text = "# CCT_DIR: a\n# CCT_DIR: b\n# CCT_HB_DIR: c\nexport CCT_DIR=/a\nCCT_ROLE=dev\n"
    (home / ".cct" / "config").write_text(text)
    r = subprocess.run([shim, "n"], env=env, capture_output=True, text=True, check=False)
    assert (r.returncode, r.stdout) == (0, "")  # no python
    assert not _run(home, "_hb-status", "n")[1]


def test_hb_10_outbox_revive_starts_cct_when_the_moved_outbox_has_a_row(tmp_path):
    home, moved = tmp_path / "home", tmp_path / "moved"
    (home / ".cct").mkdir(parents=True)
    (moved / "outbox" / "net").mkdir(parents=True)
    row = moved / "outbox" / "net" / "host-a.jsonl"
    row.write_text("")
    (home / ".cct" / "config").write_text(f"CCT_DIR={moved}\n")
    assert not _run(home, "outbox", "--revive")[1]  # an empty journal: nothing to do
    row.write_text("{}\n")
    for text in (f"CCT_DIR=/a\nCCT_DIR={moved}\n", f"  export CCT_DIR={moved}\n"):
        (home / ".cct" / "config").write_text(text)
        assert _run(home, "outbox", "--revive")[1], text


def test_hb_11_the_copied_line_grammar_is_the_real_parsers():
    from cct import config

    src = open(CCT_BIN, encoding="utf-8").read()
    assert f'r"""{config._PROFILE_LINE.pattern}"""' in src
    assert config._PROFILE_KEY_PREFIX.pattern in src
