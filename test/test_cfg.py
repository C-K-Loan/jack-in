"""CFG section — config / profile / paths. CFG-06: test-hook env surface is
namespaced CCT_TEST_* and gated behind CCT_TEST_MODE=1 (architect ruling)."""

import os

import pytest

from cct import db
from cct.config import DB_STORES, Config
from cct.errors import EXIT_USAGE, CctError


def _cfg(env):
    base = {"HOME": "/tmp/cfgtest-home"}
    base.update(env)
    return Config.from_env(base)


def test_cfg_06_test_hooks_ignored_without_mode(capsys):
    # a CCT_TEST_* var with NO CCT_TEST_MODE -> ignored, and a loud warning
    # NAMES the leaked var (a test env leaking into prod must be visible)
    cfg = _cfg({"CCT_TEST_SEND_KILL_AFTER": "type", "CCT_TEST_CONTROL_DIE": "before_begin"})
    assert cfg.test_mode is False
    assert cfg.test_hook("CCT_TEST_SEND_KILL_AFTER") is None
    assert cfg.test_hook("CCT_TEST_CONTROL_DIE") is None
    warn = capsys.readouterr().err
    assert "WARNING" in warn and "CCT_TEST_MODE=1" in warn
    assert "CCT_TEST_SEND_KILL_AFTER" in warn  # leaked vars named
    assert "CCT_TEST_CONTROL_DIE" in warn


def test_cfg_06_test_hooks_honored_with_mode(capsys):
    cfg = _cfg({"CCT_TEST_MODE": "1", "CCT_TEST_SEND_KILL_AFTER": "type"})
    assert cfg.test_mode is True
    assert cfg.test_hook("CCT_TEST_SEND_KILL_AFTER") == "type"
    assert capsys.readouterr().err == ""  # no warning when honored


def test_cfg_06_forward_env_gated(capsys):
    # CCT_TEST_FORWARD_ENV only parsed under test mode
    off = _cfg({"CCT_TEST_FORWARD_ENV": "FOO,BAR"})
    assert off.forward_env == ()
    on = _cfg({"CCT_TEST_MODE": "1", "CCT_TEST_FORWARD_ENV": "FOO,BAR"})
    assert on.forward_env == ("FOO", "BAR")


def test_cfg_06_mode_alone_no_warning(capsys):
    _cfg({"CCT_TEST_MODE": "1"})
    assert capsys.readouterr().err == ""  # CCT_TEST_MODE itself isn't "leaked"


def test_cfg_06_non_test_vars_stay_strict_cfg05(capsys):
    # a normal (non-CCT_TEST_) var is unaffected — the gate is scoped
    cfg = _cfg({"CCT_SEND_THROTTLE": "3"})
    assert cfg.send_throttle == 3.0
    assert capsys.readouterr().err == ""


# ── CFG-07 — engine command override (prod knob, ungated) ───────────────────
def test_cfg_07a_override_shlex_split_no_shell():
    from cct.engines import ENGINES

    cfg = _cfg({"CCT_ENGINE_CMD_CLAUDE": "/usr/bin/python3 /path/to/fake engine"})
    argv = ENGINES["claude"].launch_argv(cfg, session_id="")
    # multi-token override is shlex-split into an argv VECTOR (never a shell str)
    assert argv[:3] == ["/usr/bin/python3", "/path/to/fake", "engine"]


def test_cfg_07b_notice_every_launch_no_mapping_record():
    from cct.engines import ENGINES

    cfg = _cfg({"CCT_ENGINE_CMD_CLAUDE": "/bin/fake"})
    assert ENGINES["claude"].override(cfg) == "/bin/fake"  # re-read each call
    # (the loud per-launch notice + no-mapping-record are asserted in the
    # integration harness — every test spawn already exercises the override
    # notice via CCT_ENGINE_CMD_CLAUDE=<dummy>; mapping never carries the cmd)


def test_cfg_07d_not_gated_by_test_mode(capsys):
    # CFG-07 is a PROD knob — NOT a CCT_TEST_ var, so no gate, no warning
    cfg = _cfg({"CCT_ENGINE_CMD_CLAUDE": "/bin/fake"})
    from cct.engines import ENGINES

    assert ENGINES["claude"].override(cfg) == "/bin/fake"
    assert "WARNING" not in capsys.readouterr().err


def test_cfg_07e_unset_is_builtin():
    from cct.engines import ENGINES

    cfg = _cfg({})
    assert ENGINES["claude"].override(cfg) is None
    assert ENGINES["claude"].launch_argv(cfg)[0] == "claude"  # builtin binary
    assert ENGINES["codex"].launch_argv(cfg)[0] == "codex"


# ── CFG-01..05 — profile / paths / precedence ───────────────────────────────
def _write_profile(tmp_path, lines):
    p = tmp_path / "profile"
    p.write_text("\n".join(lines) + "\n")
    return str(p)


def test_cfg_01_no_profile_pure_defaults(tmp_path):
    home = str(tmp_path / "h")
    os.makedirs(home)
    cfg = Config.from_env({"HOME": home, "CCT_PROFILE": str(tmp_path / "none")})
    assert cfg.cct_dir == os.path.join(home, ".cct")
    assert cfg.map_dir == os.path.join(home, ".cct", "sessions")
    assert cfg.bus == os.path.join(home, ".cct", "messages.jsonl")
    # each path individually overridable
    cfg2 = Config.from_env(
        {"HOME": home, "CCT_MAP_DIR": "/custom/maps", "CCT_PROFILE": str(tmp_path / "none")}
    )
    assert cfg2.map_dir == "/custom/maps"


def test_cfg_02_tracker_profile_pins_legacy(tmp_path):
    home = str(tmp_path / "h")
    os.makedirs(home)
    # the 8 legacy pins (PUBLIC_RELEASE table)
    prof = _write_profile(
        tmp_path,
        [
            f"CCT_MAP_DIR={home}/.claude/tmux-sessions",
            f"CCT_BUS={home}/.claude/bus-messages.jsonl",
            f"CCT_HB_DIR={home}/.claude/heartbeats",
            f"CCT_MON_DIR={home}/.claude/cct-monitor",
            f"CCT_STATUS_DIR={home}/.claude/agent-status",
            f"CCT_KEY_DIR={home}/.config/tracker/openrouter",
            f"CCT_ACCT_MAP={home}/.config/tracker/fleet-accounts.json",
            "CCT_REGISTRY_FILE=agents.json",
        ],
    )
    cfg = Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert cfg.map_dir == f"{home}/.claude/tmux-sessions"
    assert cfg.bus == f"{home}/.claude/bus-messages.jsonl"
    assert cfg.hb_dir == f"{home}/.claude/heartbeats"
    assert cfg.mon_dir == f"{home}/.claude/cct-monitor"
    assert cfg.status_dir == f"{home}/.claude/agent-status"
    assert cfg.key_dir == f"{home}/.config/tracker/openrouter"
    assert cfg.acct_map == f"{home}/.config/tracker/fleet-accounts.json"
    assert cfg.registry_file == "agents.json"


def test_cfg_03_unknown_keys_warn_unset_critical_hard_errors(tmp_path, capsys):
    home = str(tmp_path / "h")
    os.makedirs(home)
    prof = _write_profile(tmp_path, ["CCT_FROBNICATE=1", "CCT_MAP_DIR=/x"])
    Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert "unknown key" in capsys.readouterr().err.lower()
    # a profile that UNSETS a critical var -> hard error at STARTUP
    prof2 = _write_profile(tmp_path, ["CCT_DIR="])
    with pytest.raises(CctError_, match="unsets critical var CCT_DIR"):
        Config.from_env({"HOME": home, "CCT_PROFILE": prof2})


def test_cfg_08_honored_keys_are_allowlisted():
    # CFG-08 STRUCTURAL invariant: every env/profile key from_env HONORS (each get() call) is
    # in the CFG-03 allowlist — so a var config APPLIES can never be one the "unknown ...
    # ignored" warning names (stating the opposite of truth). Iterated over the RECORDED
    # honored set, never hand-listed, so the drift class can't come back.
    from cct import config

    # exercise every get() -> populate config._HONORED_KEYS
    Config.from_env({"CCT_PROFILE": os.devnull})
    assert config._HONORED_KEYS, "from_env must record the honored surface"
    unlisted = config._HONORED_KEYS - config._KNOWN_PROFILE_KEYS
    assert unlisted == set(), (
        f"honored but NOT allowlisted (CFG-03 would falsely warn 'ignored'): {sorted(unlisted)}"
    )


def test_cfg_08_shadow_mark_honored_not_falsely_ignored(tmp_path, capsys):
    # the concrete case CFG-08 fixes: CCT_SHADOW_MARK is HONORED (cfg.shadow_mark), so a
    # profile pinning it must be applied AND never warned as 'ignored'.
    home = str(tmp_path / "h")
    os.makedirs(home)
    prof = _write_profile(tmp_path, ["CCT_SHADOW_MARK=via:cct2"])
    cfg = Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert cfg.shadow_mark == "via:cct2"  # HONORED
    assert "unknown key" not in capsys.readouterr().err.lower()  # not falsely warned


def test_cfg_08_history_knobs_apply_from_a_profile(tmp_path, capsys):
    # a file-mode host sets these two knobs in its profile; before they were allowlisted,
    # the profile line was warned about and ignored, so cfg.env never saw them
    home = str(tmp_path / "h")
    os.makedirs(home)
    lines = ["CCT_BUS_MAX_BYTES=1048576", "CCT_HEADLESS_RETENTION_HOURS=720"]
    prof = _write_profile(tmp_path, lines)
    cfg = Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert cfg.env.get("CCT_BUS_MAX_BYTES") == "1048576"
    assert cfg.env.get("CCT_HEADLESS_RETENTION_HOURS") == "720"
    assert "unknown key" not in capsys.readouterr().err.lower()


def test_cfg_04_readonly_fs_fails_clean(iso):
    # a CCT_DIR under a read-only parent -> commands fail CLEANLY (no traceback)
    ro = os.path.join(iso.state_dir, "ro")
    os.makedirs(ro)
    os.chmod(ro, 0o500)
    try:
        # a WRITE command (yolo-forever calls ensure_dirs -> makedirs under the
        # read-only parent) MUST fail — and fail CLEANLY (no traceback), with
        # the filesystem-error guidance surfaced.
        r = iso.run("yolo", "forever", env={"CCT_DIR": os.path.join(ro, "cct")}, check=None)
        assert "Traceback" not in r.stderr
        assert r.returncode != 0
        assert "filesystem error" in r.stderr or "permission" in r.stderr.lower()
    finally:
        os.chmod(ro, 0o700)


def test_cfg_05_precedence_cli_env_profile_default(tmp_path):
    home = str(tmp_path / "h")
    os.makedirs(home)
    prof = _write_profile(tmp_path, ["CCT_SEND_THROTTLE=9"])
    # profile beats default
    cfg = Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert cfg.send_throttle == 9.0
    # env beats profile
    cfg2 = Config.from_env({"HOME": home, "CCT_PROFILE": prof, "CCT_SEND_THROTTLE": "3"})
    assert cfg2.send_throttle == 3.0
    # (CLI > env is exercised end-to-end in the send/monitor sections; the
    # RP-08b documented exception — CCT_REAP=off over --reap — is in test_rp)


def test_cfg_04b_help_and_refusals_create_zero_dirs(iso):
    # LAZY SKELETON (X-07 structural): read-only / refused commands must create
    # NOTHING under CCT_DIR — a misconfigured default-CCT_DIR invocation leaves
    # zero footprint (UX-01 no-side-effects extends to dir creation).
    import shutil

    # a leftover skeleton from a prior run must be removed so the loop's
    # per-iteration cleanup guard (rmtree) is exercised on the first pass.
    os.makedirs(iso.cct_dir, exist_ok=True)
    # read-only + refused commands only (a bare unknown WORD is a spawn by the
    # name-first design — that's a legitimate writer, not a refusal)
    for args in (
        ["--help"],
        ["--version"],
        ["--frobnicate"],
        ["ls"],
        ["who", "nofleet"],
        ["peek", "ghost"],
        ["log"],
        ["send"],
        ["up"],
        ["rename", "onlyone"],
    ):
        if os.path.isdir(iso.cct_dir):
            shutil.rmtree(iso.cct_dir)
        iso.run(*args, check=None)
        assert not os.path.exists(iso.cct_dir), (
            f"cct {' '.join(args)} created CCT_DIR (must be lazy)"
        )


def test_cfg_04c_titler_refuses_without_cct_dir(iso):
    # architect X-07 defense-in-depth: the detached _rename-when-ready refuses to
    # run without --cct-dir (never the default ~/.cct), creating NOTHING.
    import shutil
    import subprocess

    from conftest import CCT_BIN

    # seed a leftover skeleton, then remove it (unconditional — proves the titler
    # below re-creates NOTHING even after a pre-existing dir is cleared)
    os.makedirs(iso.cct_dir, exist_ok=True)
    shutil.rmtree(iso.cct_dir)
    # invoke the titler WITHOUT --cct-dir (env still sandboxed, but the pin is
    # argv-based defense for env-stripped orphans)
    r = subprocess.run(
        [CCT_BIN, "_rename-when-ready", iso.name("x")],
        capture_output=True,
        text=True,
        env=iso.env,
        timeout=15,
    )
    assert r.returncode != 0
    assert "--cct-dir" in r.stderr
    assert not os.path.exists(iso.cct_dir)  # created nothing
    # WITH --cct-dir it runs (and gives up gracefully — session absent)
    r2 = subprocess.run(
        [CCT_BIN, "_rename-when-ready", "--cct-dir", iso.cct_dir, iso.name("x")],
        capture_output=True,
        text=True,
        env=iso.env,
        timeout=15,
    )
    assert r2.returncode == 0


from cct.errors import CctError as CctError_  # noqa: E402


def test_cfg_28_cct_human_is_a_known_key(tmp_path, capsys):
    # #28 (CFG-08): CCT_HUMAN is an allowlisted profile key -> no unknown-key warning.
    home = str(tmp_path / "h")
    os.makedirs(home)
    prof = _write_profile(tmp_path, ["CCT_HUMAN=user"])
    Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert "unknown key" not in capsys.readouterr().err.lower()


def test_cfg_32_reaper_keys_from_profile_reach_cfg_env(tmp_path, capsys):
    # #32: reaper knobs set in the PROFILE reach cfg.env so the profile configures
    # the reaper (which reads cfg.env.get) -- not just os.environ. And env WINS
    # over profile (CFG-05). (b): the reaper keys are CFG-08-allowlisted (no warn).
    home = str(tmp_path / "h")
    os.makedirs(home)
    prof = _write_profile(
        tmp_path, ["CCT_REAP=dry", "CCT_REAP_AFTER=99", "CCT_REAP_PROTECT=keepme"]
    )
    cfg = Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    assert cfg.env.get("CCT_REAP") == "dry"
    assert cfg.env.get("CCT_REAP_AFTER") == "99"
    assert cfg.env.get("CCT_REAP_PROTECT") == "keepme"
    assert "unknown key" not in capsys.readouterr().err.lower()  # (b) allowlisted
    # env > profile: an env value overrides the profile
    cfg2 = Config.from_env({"HOME": home, "CCT_PROFILE": prof, "CCT_REAP": "off"})
    assert cfg2.env.get("CCT_REAP") == "off"


def test_cfg_32_unquoted_space_in_profile_warns(tmp_path, capsys):
    # #32: a profile value with an UNQUOTED SPACE is a silent-config-loss trap ->
    # WARN (not dropped quietly). A comment + a quoted value do NOT warn.
    home = str(tmp_path / "h")
    os.makedirs(home)
    prof = _write_profile(
        tmp_path, ["CCT_REAP_PROTECT=alpha beta", "# a comment", 'CCT_HUMAN="ok val"']
    )
    Config.from_env({"HOME": home, "CCT_PROFILE": prof})
    err = capsys.readouterr().err.lower()
    assert "unquoted space" in err and "cct_reap_protect" in err  # the bad line warned
    assert "cct_human" not in err  # quoted value did NOT warn


def test_cfg_human_name_warns_once_per_bad_value(iso, own, capsys):
    from cct import display

    display._WARNED.discard("Bad Name")
    cfg = iso.cfg
    own(CCT_HUMAN="Bad Name")
    assert display.human_name(cfg) == "user" and display.human_name(cfg) == "user"
    assert capsys.readouterr().err.count("is not a usable human name") == 1


# ── a typo in a setting that decides where isolation and privacy are read is refused ─────────
@pytest.mark.parametrize("raw", ["orgs settings", "orgs,settings", " orgs ,  settings,"])
def test_cfg_20_db_stores_takes_commas_and_spaces(raw):
    cfg = _cfg({"CCT_DB": "on", "CCT_DB_STORES": raw})
    assert cfg.db_stores == {"orgs", "settings"} and db.enabled(cfg, "settings")


@pytest.mark.parametrize("raw", ["orgs,setting", "orgs;settings", "Orgs"])
def test_cfg_21_a_store_that_does_not_exist_is_refused_with_the_db_on(raw):
    with pytest.raises(CctError, match="CCT_DB_STORES names no such store") as ei:
        _cfg({"CCT_DB": "on", "CCT_DB_STORES": raw})
    assert ei.value.exit_code == EXIT_USAGE and "settings" in str(ei.value)
    assert not _cfg({"CCT_DB": "off", "CCT_DB_STORES": raw}).db_enabled  # the kill switch works


def test_cfg_22_the_setting_and_the_db_share_one_closed_store_list():
    assert db.STORES is DB_STORES
    assert _cfg({"CCT_DB": "on", "CCT_DB_STORES": ",".join(DB_STORES)}).db_stores == set(DB_STORES)


@pytest.mark.parametrize(
    "raw", ["settings.json", "./s.json", " ", "$NO_SUCH_VAR_HERE/s.json", "/x/$NO_SUCH_VAR_HERE/s"]
)
def test_cfg_23_a_settings_file_that_is_no_fixed_path_is_refused(raw):
    with pytest.raises(CctError, match="CCT_SETTINGS_FILE must be an absolute path") as ei:
        _cfg({"CCT_SETTINGS_FILE": raw})
    assert ei.value.exit_code == EXIT_USAGE


def test_cfg_24_a_settings_file_that_is_absolute_or_empty_is_accepted():
    from cct import dbsmall

    for raw in ("/x/s.json", "~/s.json", "$HOME/s.json"):
        want = os.path.expanduser(os.path.expandvars(raw))
        assert dbsmall.path(_cfg({"CCT_SETTINGS_FILE": raw}), "settings") == want
    cfg = _cfg({"CCT_SETTINGS_FILE": ""})  # empty = unset
    assert dbsmall.path(cfg, "settings") == os.path.join(cfg.cct_dir, "settings.json")


def test_cfg_a_number_knob_that_is_no_number_warns_and_keeps_its_default(capsys):
    cfg = _cfg({"CCT_TMUX_TIMEOUT": "soon", "CCT_SEND_MAX_ATTEMPTS": "3.5"})
    assert (cfg.tmux_timeout, cfg.send_max_attempts) == (30.0, 3)
    err = capsys.readouterr().err
    assert "CCT_TMUX_TIMEOUT is not a number" in err and "soon" not in err
    assert "CCT_SEND_MAX_ATTEMPTS is not a number" in err
