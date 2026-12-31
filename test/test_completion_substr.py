"""CMP: bash completion falls back to a dash-part match when no name starts with the word."""

import os
import subprocess

FILE = os.path.join(os.path.dirname(__file__), "..", "etc", "completion", "cct.bash")
NAMES = "demo-net-worker-dev user-network-master sonnet-helper cct-master netflix"


def _complete(tmp_path, words, cword=None):
    """Run the real completion function with a fake tmux and no mappings; return COMPREPLY."""
    home = tmp_path / "home"
    (home / ".cct" / "cache").mkdir(parents=True, exist_ok=True)
    (home / ".cct" / "cache" / "remote-names").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    tmux = bindir / "tmux"
    tmux.write_text(f"#!/bin/sh\nfor n in {NAMES}; do echo $n; done\n")
    tmux.chmod(0o755)
    cwords = " ".join(f"'{w}'" for w in words)
    script = (
        f"source {FILE}\n"
        f"COMP_WORDS=({cwords}); COMP_CWORD={len(words) - 1 if cword is None else cword}\n"
        "_cct; printf '%s\\n' \"${COMPREPLY[@]}\"\n"
    )
    r = subprocess.run(
        ["bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(home), "CCT_DIR": str(home / ".cct")},
    )
    return r.stdout.split()


def test_cmp_01_a_prefix_still_wins(tmp_path):
    assert _complete(tmp_path, ["cct", "sonn"]) == ["sonnet-helper"]
    assert _complete(tmp_path, ["cct", "net"]) == ["netflix"]  # a prefix hit hides the fallback


def test_cmp_02_nothing_starts_with_it_falls_back_to_a_dash_part(tmp_path):
    got = _complete(tmp_path, ["cct", "netw"])
    assert got == ["user-network-master"]
    got = _complete(tmp_path, ["cct", "master"])
    assert got == ["user-network-master", "cct-master"]
    assert _complete(tmp_path, ["cct", "NETW"]) == ["user-network-master"]  # case-blind
    assert _complete(tmp_path, ["cct", "onnet"]) == []  # not a dash-part start ("sonnet")
    assert _complete(tmp_path, ["cct", "zzz"]) == []
    assert _complete(tmp_path, ["cct", "n.t"]) == []  # literal, not a regex


def test_cmp_03_names_after_a_verb_fall_back_too(tmp_path):
    assert _complete(tmp_path, ["cct", "send", "netw"]) == ["user-network-master"]
    assert _complete(tmp_path, ["cct", "peek", "dev"]) == ["demo-net-worker-dev"]


def test_cmp_03b_peek_flags_after_the_name(tmp_path):
    got = _complete(tmp_path, ["cct", "peek", "netflix", ""])
    assert got == ["--full", "--code", "--json"]
    assert _complete(tmp_path, ["cct", "peek", "netflix", "--c"]) == ["--code"]


def test_cmp_04_an_empty_word_lists_everything_without_the_fallback(tmp_path):
    got = _complete(tmp_path, ["cct", ""])
    assert "send" in got and "sonnet-helper" in got
