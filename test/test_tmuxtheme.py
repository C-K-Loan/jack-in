"""cct-tmux-theme: the footer colours follow light/dark (CCT_THEME or detection); pure, no tmux."""

import os
import subprocess

import pytest

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "bin", "cct-tmux-theme")
DOC = os.path.join(os.path.dirname(__file__), "..", "docs", "tmux.conf.example")


@pytest.fixture
def run(tmp_path):
    log = tmp_path / "tmux.log"
    fake = tmp_path / "bin" / "tmux"
    fake.parent.mkdir()
    # `show-environment -g COLORFGBG` answers from $FAKE_TMUX_ENV; everything else is logged
    fake.write_text(
        '#!/bin/sh\nif [ "$1" = show-environment ]; then echo "${FAKE_TMUX_ENV:-}"; exit 0; fi\n'
        f'echo "$@" >> {log}\n'
    )
    fake.chmod(0o755)

    def go(*args, profile="", **env):
        cfg = tmp_path / "config"
        cfg.write_text(profile)
        e = {
            "PATH": f"{fake.parent}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "CCT_PROFILE": str(cfg),
            **env,
        }
        if log.exists():
            log.unlink()
        r = subprocess.run(["sh", SCRIPT, *args], env=e, capture_output=True, text=True, check=True)
        sets = log.read_text().splitlines() if log.exists() else []
        return r.stdout.strip(), sets

    return go


def test_tth_01_an_explicit_theme_sets_its_palette(run):
    _, dark = run("dark")
    _, light = run("light")
    assert "set -g @c_bg #181825" in dark and "set -g @c_bg #eff1f5" in light
    assert "set -g @cct_theme light" in light and "set -g @cct_theme dark" in dark
    assert "set -g status-style bg=#{@c_bg},fg=#{@c_label}" in light
    # both palettes define the same set of options (no footer element is left unset)
    keys = lambda sets: sorted(s.split()[2] for s in sets if "@c_" in s.split()[2])  # noqa: E731
    assert keys(dark) == keys(light) and len(keys(dark)) == 10
    # every colour differs between the two themes (nothing is left dark-on-light)
    pal = lambda sets: dict(s.split()[2:4] for s in sets if "@c_" in s.split()[2])  # noqa: E731
    assert all(pal(dark)[k] != pal(light)[k] for k in pal(dark))


def test_tth_02_ccts_theme_setting_beats_detection(run):
    assert run("--print", profile="CCT_THEME=light\n", COLORFGBG="15;0")[0] == "light"
    assert run("--print", profile='export CCT_THEME="dark"\n', COLORFGBG="0;15")[0] == "dark"
    assert run("--print", CCT_THEME="light")[0] == "light"
    assert run("--print", "dark", profile="CCT_THEME=light\n")[0] == "dark"  # the argument wins


def test_tth_03_auto_reads_colorfgbg_from_tmux_then_the_environment(run):
    assert run("--print", COLORFGBG="0;15")[0] == "light"
    assert run("--print", COLORFGBG="15;0")[0] == "dark"
    assert run("--print", COLORFGBG="15;default;7")[0] == "light"
    assert run("--print", COLORFGBG="12;8")[0] == "dark"
    assert run("--print", FAKE_TMUX_ENV="COLORFGBG=0;15", COLORFGBG="15;0")[0] == "light"
    assert run("auto", COLORFGBG="0;15")[1][-3:] != []  # auto applies it


def test_tth_04_no_signal_means_dark_and_junk_is_ignored(run):
    assert run("--print")[0] == "dark"
    assert run("--print", COLORFGBG="x;y")[0] == "dark"
    assert run("--print", COLORFGBG="rubbish")[0] == "dark"
    assert run("--print", profile="CCT_THEME=auto\n")[0] == "dark"


def test_tth_05_the_example_config_uses_the_options_and_runs_the_script():
    text = open(DOC).read()
    assert 'run-shell -b "cct-tmux-theme auto"' in text
    assert "client-attached" in text and "#{@c_hb}" in text and "#{@c_cur}" in text


def test_the_example_uses_the_sh_heartbeat_helper_not_a_python_start_per_tick():
    """Fable #16: `#(cct _hb-status #S)` costs a python start per session per refresh."""
    doc = open(DOC).read()
    assert "#(cct-hb-status #S)" in doc
    assert "#(cct _hb-status" not in doc


def test_make_installs_the_sh_helpers_beside_cct_on_the_mac():
    """The Mac has no deployed tree: `make install-tmux-helpers` copies them next to its cct."""
    import subprocess

    out = subprocess.run(
        ["make", "-n", "-C", os.path.dirname(DOC) + "/..", "install-tmux-helpers"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert "bin/cct-hb-status bin/cct-tmux-theme $h:.local/bin/" in out
    assert "TMUX_HELPER_HOSTS" not in out and "mac" in out
