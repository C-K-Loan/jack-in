"""RMT section — remote over ssh (TEST_SPEC §16). Layer A = argv-recorder stub
(CCT_SSH, no sshd); Layer B = real user-mode sshd on localhost (round-trips)."""

import dataclasses
import io
import json
import os
import shutil
import subprocess

import pytest

from cct.errors import CctError

pytestmark = pytest.mark.integration


def rec_env(iso, **kw):
    return {"CCT_SSH": iso.ssh_recorder(**kw)}


# ── Layer A — argv discipline, parsing, hostile input ───────────────────────
def test_rmt_08_host_name_parsing(iso):
    from cct.errors import CctError
    from cct.remote import parse_target

    assert parse_target("host:name") == ("host", "name")
    assert parse_target("plainname") is None
    for bad, why in (
        ("a:b:c", r"too many ':'"),
        ("a:", "empty name"),
        (":b", "empty host"),
        ("::", r"too many ':'"),
    ):
        with pytest.raises(CctError, match=why):
            parse_target(bad)
    # a reject must not have exec'd ssh (recorder stays empty)
    r = iso.run("send", "a:b:c", "msg", env=rec_env(iso))
    assert r.returncode != 0
    assert iso.ssh_argv_lines() == []


def test_rmt_04_batchmode_connecttimeout_every_call(iso):
    iso.run("send", "somehost:agent", "hello", env=rec_env(iso))
    argvs = iso.ssh_argv_lines()
    assert argvs, "ssh was invoked"
    for argv in argvs:
        assert "BatchMode=yes" in argv
        # ConnectTimeout injected: 2 s by default (M13, cold path too), never above 3
        assert "ConnectTimeout=2" in argv


def test_rmt_09_leading_dash_name_refused_before_ssh(iso):
    # C8 shadow-bridge (manager 2026-07-11): with the `--` terminator dropped, a
    # leading-dash remote name must be REFUSED before ssh (RES-23, pre-ssh) — so it
    # can never reach the ssh argv as a bare `-flag`. This is what proves dropping
    # `--` loses nothing: the name defense moved UP to validation.
    r = iso.run("send", "somehost:-weird-name", "hi", env=rec_env(iso))
    assert r.returncode != 0  # refused
    assert iso.ssh_argv_lines() == []  # nothing shipped to ssh at all


def test_rmt_09_hostile_body_single_argv(iso):
    # The BODY injection defense is unchanged: a metachar payload to a VALID name
    # travels shlex-quoted as ONE token, never shell-split / evaluated (RMT-09).
    payload = "$(touch /tmp/PWNED_RMT); rm -rf x"
    import contextlib

    with contextlib.suppress(FileNotFoundError):
        os.unlink("/tmp/PWNED_RMT")  # branchless cleanup of any stale canary
    iso.run("send", "somehost:agent", payload, env=rec_env(iso))
    argvs = iso.ssh_argv_lines()
    assert argvs
    remote_cmd = argvs[-1][-1]  # last argv = remote cmd line
    assert "cct send" in remote_cmd
    import shlex

    assert shlex.quote(payload) in remote_cmd  # body quoted verbatim
    assert not os.path.exists("/tmp/PWNED_RMT")  # nothing shell-evaluated locally


def test_rmt_c8_send_surface_has_no_option_terminator(iso):
    # C8 fix-revert: the remote cmdline must emit the C8-FROZEN surface
    # `send [--high] <name> <msg>` with NO `--`. A stub that REJECTS a `--` token
    # (exit 1) lets the send succeed ONLY when the terminator is absent — restore
    # the `--` and this send fails (fix-revert proof).
    rej = rec_env(iso, per_arg={"--version": (0, "cct 1.0\n"), " -- ": (1, "no '--'\n")})
    r = iso.run("send", "somehost:agent", "hello", env=rej)
    assert r.returncode == 0  # C8 surface accepted (no `--`)
    remote_cmd = iso.ssh_argv_lines()[-1][-1]
    assert " -- " not in remote_cmd  # terminator provably gone
    assert "cct send agent hello" in remote_cmd  # flag-before-positionals, C8 shape


def test_rmt_05_no_cct_on_remote(iso):
    r = iso.run(
        "send",
        "somehost:agent",
        "x",
        env=rec_env(iso, per_arg={"cct send": (127, "cct: command not found\n")}),
    )
    assert r.returncode == 2  # BLOCKED: permanent until the remote PATH is fixed, never rc 3 (#88)
    assert "no 'cct'" in r.stderr or "PATH" in r.stderr


def test_rmt_06_version_handshake_warns(iso):
    # RMT-06 + VER-05: an older SAME-CONTRACT remote (banner-only => baseline v1 == local v1)
    # is NOT refused — it draws a non-fatal skew NOTE and the send still runs.
    r = iso.run(
        "send", "somehost:agent", "x", env=rec_env(iso, per_arg={"--version": (0, "cct 0.8\n")})
    )
    assert "runs cct" in r.stderr and "0.8" in r.stderr
    assert r.returncode == 0  # non-fatal (same contract)


# ── VER-05 — contract handshake: HARD-refuse cross-contract, bridge stays up ──
def _v2_json(contract="v2"):
    import json

    return (
        json.dumps(
            {
                "name": "cct",
                "version": "2.0.0",
                "commit": "x",
                "python": "3.11",
                "contract": contract,
            }
        )
        + "\n"
    )


def test_ver_05_contract_mismatch_hard_refuses(iso):
    # A peer on a DIFFERENT contract (v2) is HARD-REFUSED: exit != 0, upgrade message, no confirm
    # path, and the operation aborts BEFORE the send line ships. FIX-REVERT: turn the raise into a
    # warn-and-proceed and this flips RED (returncode 0 + the send line reaches ssh).
    r = iso.run(
        "send",
        "somehost:agent",
        "x",
        env=rec_env(iso, per_arg={"--version --json": (0, _v2_json())}),
    )
    assert r.returncode != 0
    assert "contract" in r.stderr and "upgrade" in r.stderr.lower()
    assert not any("cct send agent" in a[-1] for a in iso.ssh_argv_lines())  # hard stop pre-send


def test_ver_05_old_cct_bridge_matches_and_proceeds(iso):
    # The live bridge: a banner-only OLD cct (no --json contract) == BASELINE v1 (missing==
    # baseline) -> SAME contract as local v1 -> NOT refused; the send ships, only a skew note.
    r = iso.run(
        "send", "somehost:agent", "hi", env=rec_env(iso, per_arg={"--version": (0, "cct 0.9\n")})
    )
    assert r.returncode == 0  # bridge stays UP
    assert any("cct send agent hi" in a[-1] for a in iso.ssh_argv_lines())  # send shipped
    assert "runs cct" in r.stderr and "0.9" in r.stderr  # skew note surfaced


def test_ver_05_json_probe_nonzero_falls_back_to_banner(iso):
    # A peer whose `--version --json` errors (old cct that rejects the flag) but whose plain
    # `--version` banners -> still bridges via the banner (baseline v1), never refused.
    env = rec_env(iso, per_arg={"--version --json": (2, ""), "--version": (0, "cct 0.9\n")})
    r = iso.run("send", "somehost:agent", "hi", env=env)
    assert r.returncode == 0
    assert any("cct send agent hi" in a[-1] for a in iso.ssh_argv_lines())


def test_ver_05_json_without_contract_is_baseline(iso):
    # A cct that answers --version --json but omits `contract` -> baseline v1 (missing==baseline),
    # matches local v1, proceeds.
    import json

    j = json.dumps({"name": "cct", "version": "1.0.0"}) + "\n"
    r = iso.run(
        "send", "somehost:agent", "hi", env=rec_env(iso, per_arg={"--version --json": (0, j)})
    )
    assert r.returncode == 0
    assert any("cct send agent hi" in a[-1] for a in iso.ssh_argv_lines())


def test_ver_05_same_version_is_silent(iso):
    from cct import __version__

    r = iso.run(
        "send",
        "somehost:agent",
        "x",
        env=rec_env(iso, per_arg={"--version": (0, f"cct {__version__}\n")}),
    )
    assert r.returncode == 0
    assert "runs cct" not in r.stderr  # same contract + same version -> no skew note


def test_ver_05_skew_note_once_per_host_per_day(iso):
    # The skew note is throttled to once per host per day (a marker under CCT_DIR).
    env = rec_env(iso, per_arg={"--version": (0, "cct 0.9\n")})
    r1 = iso.run("send", "somehost:agent", "a", env=env)
    r2 = iso.run("send", "somehost:agent", "b", env=env)
    assert "runs cct" in r1.stderr  # first same-day send warns
    assert "runs cct" not in r2.stderr  # second stays silent


def test_rmt_06_is_cct_banner_contract():
    """RMT-06 unit (architect refinement): banner gate = 'cct' + SEMVER SHAPE
    (^cct [0-9]+\\.[0-9]+), not any version-looking string."""
    from cct.remote import is_cct_banner

    assert is_cct_banner("cct 1.0-dev")
    assert is_cct_banner("cct 0.8")
    assert is_cct_banner("cct 1.2.3\ntrailing")  # first line only
    assert not is_cct_banner("cct: Rel. 8.2.1, January 1st, 2022")  # PROJ coord-tool impostor
    assert not is_cct_banner("")
    assert not is_cct_banner("some other tool v2")
    assert not is_cct_banner("cct version 1")  # not a semver shape
    assert not is_cct_banner("cct 8")  # bare int, no minor -> rejected


def test_rmt_06_impostor_banner_reported_no_cct(iso):
    """RMT-06 (live Mac-bridge incident): a remote binary NAMED cct that exits 0
    with a non-cct banner (PROJ's Coordinate Conversion Tool) must be flagged
    no-cct and its banner quoted — NEVER accepted as a working remote.

    Fix-revert: the pre-fix probe accepted any exit-0 stdout as a working cct, so
    this host would have printed 'ok' and the assertions below would fail."""
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "hosts"), "w") as fh:
        fh.write("impostor\n")
    impostor = "cct: Rel. 8.2.1, January 1st, 2022\n"
    r = iso.run("hosts", "check", env=rec_env(iso, stdout=impostor), check=None)
    assert "no-cct" in r.stdout  # flagged, not ok
    assert "impostor banner" in r.stdout and "Rel. 8.2.1" in r.stdout  # quoted
    assert "  ok " not in r.stdout  # never reported working
    assert r.returncode != 0


def test_rmt_04_unknown_host_clean_error_fast(iso):
    # "fast" is COUNTED, not timed (was `elapsed < 5`, which fired at load 28): every ssh
    # call carries the injected BatchMode + ConnectTimeout=2 that bound it, no call is
    # repeated after the 255, and a hang would trip iso.run's own timeout=15.
    r = iso.run(
        "send", "deadhost:agent", "x", env=rec_env(iso, exit_code=255, stdout=""), timeout=15
    )
    assert r.returncode == 9  # cct-15: an unreachable host QUEUES the send, it no longer loses it
    assert "QUEUED locally" in r.stderr
    argvs = iso.ssh_argv_lines()
    assert argvs, "ssh was invoked"
    assert all("BatchMode=yes" in a and "ConnectTimeout=2" in a for a in argvs)
    assert len(argvs) == len({tuple(a) for a in argvs})  # no retry of an identical call


def test_rmt_10_hosts_check(iso):
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "hosts"), "w") as fh:
        fh.write("okhost\ndeadhost\n")
    # okhost answers with a valid semver banner -> ok; deadhost unreachable (RMT-06:
    # a bare exit-0 with no banner would now read as no-cct, so give okhost a real one).
    r = iso.run(
        "hosts",
        "check",
        env=rec_env(iso, per_arg={"okhost": (0, "cct 1.0-dev\n"), "deadhost": (255, "")}),
        check=None,
    )
    assert "ok" in r.stdout and "okhost" in r.stdout
    assert "unreachable" in r.stdout and "deadhost" in r.stdout
    assert r.returncode != 0  # worst = deadhost unreachable


# ── Layer B — real sshd round-trips ─────────────────────────────────────────
def _have_sshd():
    return shutil.which("sshd") or os.path.exists("/usr/sbin/sshd")


sshd_required = pytest.mark.skipif(not _have_sshd(), reason="no sshd binary (Layer-B RMT skipped)")


@sshd_required
def test_rmt_01_send_roundtrips_to_remote_bus(iso, rmt):
    # spawn a dummy session remote-side, then local `send rmt-ok:name`
    name = iso.name("remote-dev")
    rmt.remote_spawn(name)
    r = iso.run(
        "send",
        f"rmt-ok:{name}",
        "hello remote",
        env={
            "CCT_SSH": rmt.cct_ssh,
            # generous: the far side confirms the turn through ssh + a dummy engine, and under a
            # loaded full gate 10/15 s ran out (rc 5 delivered-unconfirmed in 6 gates, 2026-12-08)
            "CCT_SEND_SETTLE_TIMEOUT": "40",
            "CCT_SEND_TOTAL_TIMEOUT": "60",
        },
        timeout=120,
    )
    assert r.returncode == 0, (r.returncode, r.stderr)
    # the send record landed in the REMOTE bus, not the local one
    assert rmt.remote_bus_has("hello remote")
    assert iso.bus_lines() == []


# ── RMT-11 — cross-host attribution ('[from <session>@<host>]' at origin) ─────
def test_rmt_11_from_supported_gate():
    # --from is a v1.1+ flag; only a semver-1.1.0+ peer gets it (the old-cct bridge must not).
    from cct.remote import _from_supported

    assert _from_supported("1.1.0") and _from_supported("1.2.0-dev")  # new peers
    assert not _from_supported("0.9")  # old cct banner (not MAJOR.MINOR.PATCH)
    assert not _from_supported("1.0.0")  # pre-1.1
    assert not _from_supported("")  # non-peer / unknown version


def _peer_json(version, **more):
    return json.dumps({"name": "cct", "version": version, "contract": "v1", **more})


@pytest.mark.parametrize(
    ("version", "more", "takes_flags"),
    [
        ("0.0.1", {"features": ["relay-send"]}, True),  # the public release line
        ("1.1.0-dev", {"features": ["relay-send"]}, True),
        ("1.1.0-dev", {"features": ["batch-recv"]}, True),  # a 1.x from before the feature
        ("1.1.0", {}, True),
        ("0.0.1", {"features": ["batch-recv"]}, False),
        ("0.0.1", {}, False),
        ("0.0.1", {"features": "relay-send"}, False),  # not a list: nothing advertised
        ("0.9.0", {"features": []}, False),
    ],
)
@pytest.mark.parametrize("local", ["0.0.1", "1.1.0-dev"])
def test_rmt_11_the_peer_feature_decides_not_the_release_number(
    iso, monkeypatch, local, version, more, takes_flags
):
    # both ways: a 0.0.1 and a 1.x cct each reach the other; probed AND from the probe cache
    import cct
    from cct import remote

    hops = []

    def _run(cfg, host, args, **k):
        hops.append(args)
        return subprocess.CompletedProcess(args, 0, _peer_json(version, **more), "")

    monkeypatch.setattr(cct, "__version__", local)
    monkeypatch.setattr(remote, "run", _run)
    cfg = iso.cfg
    cfg = dataclasses.replace(cfg, env={**cfg.env, "CCT_REMOTE_PROBE_TTL": "600"})
    row = {"id": "a" * 32, "name": "agent", "msg": "hi", "origin": "me@host-a"}
    for _ in ("probed", "cached"):
        peer = remote.version_handshake(cfg, "host-b", out=io.StringIO())
        assert peer == version
        args, _env = remote._send_call(cfg, row, peer)
        assert (args[:3] == ["send", "--from", "me@host-a"]) is takes_flags
        if takes_flags:
            assert "--file" in remote._send_cmd_stdin(cfg, row, peer)
        else:
            with pytest.raises(CctError, match="too old"):
                remote._send_cmd_stdin(cfg, row, peer)
    assert hops == [["--version", "--json"]]  # the second answer came from the cache


def _answers(monkeypatch, *bodies):
    from cct import remote

    left = list(bodies)
    monkeypatch.setattr(
        remote, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, left.pop(0), "")
    )


def test_rmt_06_what_a_peer_sends_is_printed_without_terminal_codes(iso, monkeypatch):
    from cct import remote

    bad = "9.9.9\x1b]0;x\x07\x1b[31m\r" + "y" * 99
    peer = json.dumps({"name": "cct", "version": bad, "contract": "v1"})
    _answers(monkeypatch, peer)
    out = io.StringIO()
    version = remote.version_handshake(iso.cfg, "host-b", out=out)
    note = out.getvalue()
    assert "runs cct 9.9.9]0;x[31my" in note and "y" * 41 not in note
    assert note.rstrip("\n").isprintable()
    row = {"id": "a" * 32, "name": "agent", "msg": "hi"}
    with pytest.raises(CctError, match="too old") as e:
        remote._send_cmd_stdin(iso.cfg, row, version)
    assert str(e.value).isprintable()
    _answers(monkeypatch, json.dumps({"name": "cct", "version": "1.1.0", "contract": "v2\x1b[2J"}))
    with pytest.raises(CctError, match="speaks integration contract v2") as e:
        remote.version_handshake(iso.cfg, "host-b", out=out)
    assert "\x1b" not in str(e.value)


def test_rmt_11_an_answer_without_features_clears_the_old_list(iso, monkeypatch):
    from cct import remote

    quiet = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_REMOTE_PROBE_TTL": "0"})
    caching = dataclasses.replace(iso.cfg, env={**iso.cfg.env, "CCT_REMOTE_PROBE_TTL": "600"})
    _answers(monkeypatch, _peer_json("1.1.0", features=["batch-recv"]), _peer_json("1.1.0"))
    remote._probe(quiet, "host-b")  # not cached: the list stays in this process
    remote._probe(caching, "host-b")
    assert not remote.cached_peer_has(caching, "host-b", "batch-recv")


def test_rmt_11_cross_host_send_attaches_origin_for_new_peer(iso):
    # a new-cct remote -> remote.send attaches `--from <session>@<host>` (origin at the sending
    # host; the remote would otherwise re-tag it '[from human-cli]'). CCT_HOST = a readable label.
    env = {**rec_env(iso, per_arg={"--version": (0, "cct 1.1.0\n")}), "CCT_HOST": "mac"}
    # SND-ORIGIN: "outside a session" no longer makes you the human — a controlling terminal
    # and no agent-runtime marker are required too, because a detached agent helper also has
    # no session. run_as_human supplies the shape these assertions are actually about.
    iso.run_as_human("send", "somehost:agent", "hi", env=env, check=0, human="")
    remote_cmd = iso.ssh_argv_lines()[-1][-1]
    assert "--from human-cli@mac" in remote_cmd  # origin attached (outside a session -> human-cli)
    assert "cct send" in remote_cmd and remote_cmd.endswith("hi")


def test_rmt_11_old_peer_no_from_keeps_bridge(iso):
    # an OLD cct (0.9) doesn't know --from -> NOT attached, so the C8-frozen send surface is kept
    # and the shadow bridge is never severed; attribution just degrades to the remote's local tag.
    env = {**rec_env(iso, per_arg={"--version": (0, "cct 0.9\n")}), "CCT_HOST": "mac"}
    iso.run("send", "somehost:agent", "hi", env=env)
    remote_cmd = iso.ssh_argv_lines()[-1][-1]
    assert "--from" not in remote_cmd  # old peer -> no --from
    assert "cct send agent hi" in remote_cmd  # C8-frozen surface intact


def test_rmt_11_from_flag_without_value_is_usage(iso):
    # `--from` with no following value is a usage error (before any ssh).
    r = iso.run("send", "agent", "--from", env=rec_env(iso), check=None)
    assert r.returncode != 0 and "--from" in r.stderr
    assert iso.ssh_argv_lines() == []  # nothing shipped


def test_rmt_461_producer_injects_resolved_origin(iso):
    # #46.1: the PRODUCER side routes through THE resolved_sender ladder, so a
    # relay-hop origin (CCT_SEND_ORIGIN) reaches the constructed ssh command —
    # the local mini-ladder that dropped it is gone. SANDBOX SCOPE: this proves
    # injection-CONSTRUCTION only; the real two-host hop is the architect's
    # probe (ssh mac 'CCT_SEND_ORIGIN=x@mac cct send host-a:<n> ...' -> bus from
    # == x@mac) per the standing cross-host rule.
    env = {
        **rec_env(iso, per_arg={"--version": (0, "cct 1.1.0\n")}),
        "CCT_HOST": "mac",
        "CCT_HUMAN": "alex",
        "CCT_SEND_ORIGIN": "attr-probe@mac",
    }
    iso.run("send", "somehost:agent", "hi", env=env, check=0)
    remote_cmd = iso.ssh_argv_lines()[-1][-1]
    # origin verbatim (already @host-tagged -> NOT double-suffixed), beats CCT_HUMAN
    assert "--from attr-probe@mac" in remote_cmd
    assert "attr-probe@mac@" not in remote_cmd
    # human hand-typed hop (no origin, no tmux): CCT_HUMAN + host label — the
    # far bus now sees 'alex@mac', not 'human-cli@mac' (#28 intent, corrected)
    env2 = {
        **rec_env(iso, per_arg={"--version": (0, "cct 1.1.0\n")}),
        "CCT_HOST": "mac",
    }
    # SND-ORIGIN: "outside a session" no longer makes you the human — a controlling terminal
    # and no agent-runtime marker are required too, because a detached agent helper also has
    # no session. run_as_human supplies the shape these assertions are actually about.
    iso.run_as_human("send", "somehost:agent", "hi again", env=env2, check=0, human="alex")
    assert "--from alex@mac" in iso.ssh_argv_lines()[-1][-1]
    # ownership guard fires PRE-SSH: malformed origin -> refusal, zero ssh calls
    env3 = {
        **rec_env(iso, per_arg={"--version": (0, "cct 1.1.0\n")}),
        "CCT_SEND_ORIGIN": "Evil;$(x)",
    }
    before = len(iso.ssh_argv_lines())
    r = iso.run("send", "somehost:agent", "spoof", env=env3)
    assert r.returncode != 0 and "invalid send origin" in r.stderr
    assert len(iso.ssh_argv_lines()) == before  # nothing shipped


# ── BF — BUSY-FAST: fast mode across the hop, and a sender-side deadline ─────
def test_bf_01_fast_crosses_the_hop_as_an_env_prefix(iso):
    """`--fast` must reach the REMOTE cct, and it cannot travel as a flag.

    MEASURED, not assumed: `semver_tuple("1.1.0-dev")` is (1, 1, 0) — the same tuple every build
    in this series reports, and both hosts report 1.1.0-dev — so a `_from_supported`-style gate on
    a `--fast` flag has only two possible behaviours and both are wrong. Gate at >= 1.1.0 and an
    unknown flag ships to a peer that reads it as a SESSION NAME (the C8 hazard); gate at >= 1.2.0
    and it never fires at all, a silent no-op dressed as a guard. The ENV PREFIX needs no gate: ssh
    runs the remote command through a shell, so every peer that reads CCT_SEND_FAST honours it, and
    the C8-frozen surface `send [--high] <name> <msg>` is untouched. Architect-ruled 2026-10-12.
    FIX-REVERT: drop the env from remote.send -> the prefix is gone -> RED.
    """
    r = iso.run("send", "--fast", "somehost:agent", "hello", env=rec_env(iso))
    assert r.returncode == 0
    cmd = iso.ssh_argv_lines()[-1][-1]
    assert cmd.startswith(
        "CCT_ROUTED=1 CCT_SEND_FAST=1 CCT_SEND_ID="
    )  # prefix (cct-15 adds the id)
    assert " cct send agent hello" in cmd  # then the frozen surface
    assert "--fast" not in cmd  # the FLAG never crosses: an old peer would read it as a name
    assert " -- " not in cmd  # C8: still no option terminator


def test_bf_01b_a_plain_send_carries_no_fast_prefix(iso):
    """The two-sided half: without the flag the hop is byte-for-byte what it was before this
    unit, so fast mode cannot leak into every remote send."""
    r = iso.run("send", "somehost:agent", "hello", env=rec_env(iso))
    assert r.returncode == 0
    cmd = iso.ssh_argv_lines()[-1][-1]
    assert " cct send agent hello" in cmd and "CCT_SEND_FAST" not in cmd


def test_bf_03_a_wedged_remote_hop_returns_a_loud_rc_not_a_hang(iso):
    """A WEDGED remote must cost the sender a bounded wait and a cct rc, never a hang.

    Measured complaint: a send to a busy remote target blocked the caller past 100 s, and their
    outer `timeout 100` turned it into exit 124 — which is neither delivered, queued nor refused,
    so every rc-gated script downstream loses the one thing cct's rc contract gives it.

    THE ELAPSED TIME IS THE SUBJECT HERE, so a clock assertion is the right instrument rather
    than a smell (direction-of-assertion): the claim IS "the sender returns inside the deadline".
    The bound is relative to the configured deadline, not an absolute second count.
    FIX-REVERT: drop the timeout from remote.run -> the stub's sleep runs to completion and the
    send returns ~10 s later with the stub's own rc -> RED on both the rc and the elapsed bound.
    """
    import time

    env = rec_env(iso, hang_on={"cct send": 10})
    env["CCT_REMOTE_DEADLINE"] = "2"
    t0 = time.monotonic()
    r = iso.run("send", "somehost:agent", "hello", env=env, check=9, timeout=40)
    elapsed = time.monotonic() - t0

    # W3: a deadline is not a refusal. The row is still queued locally and replayed with the
    # same id, so the answer is the QUEUED one (rc 9, "do not re-send"), never rc 3
    assert r.returncode == 9, r.stderr
    assert "deadline" in r.stderr and "QUEUED" in r.stderr
    assert "Do NOT re-send" in r.stderr  # not even after a peek: that would queue a second copy
    assert elapsed < 8, f"the sender waited {elapsed:.1f}s against a 2s deadline"


def test_rmt_09b_a_dash_host_is_refused_before_ssh_in_every_spelling(iso):
    """THE HOST HALF OF RMT-09. The name is validated (test_rmt_09) but the host was not, and
    it is the FIRST bare argument ssh sees with no `--` ahead of it (C8): a host spelled
    `-oProxyCommand=<cmd>` makes ssh run <cmd> LOCALLY before any connection. Every spelling
    the CLI accepts for a host must refuse the shape at usage (rc 1) with ssh never exec'd."""
    from cct.errors import CctError
    from cct.remote import ssh_argv

    hostile = "-oProxyCommand=touch /tmp/PWNED_RMT_HOST"
    for bad in (hostile, "-", "--", "ho st", "host\n"):
        with pytest.raises(CctError) as e:
            ssh_argv(iso.cfg, bad, ["who"])
        assert e.value.exit_code == 1 and "bad remote host" in str(e.value), bad
    assert ssh_argv(iso.cfg, "ok-host.example", ["who"])[-2] == "ok-host.example"  # control
    # the CLI spellings: <host>:<name>, <host>@<name> is data-resolved (hosts file), --host
    for args in (
        ("send", f"{hostile}:agent", "hi"),
        ("who", "--host", hostile),
        ("peek", f"{hostile}:agent"),
        ("kill", f"{hostile}:agent"),
    ):
        r = iso.run(*args, env=rec_env(iso))
        assert r.returncode == 1, (args, r.stderr)
        assert "bad remote host" in r.stderr, (args, r.stderr)
    assert iso.ssh_argv_lines() == []  # ssh was never exec'd with the hostile host
    assert not os.path.exists("/tmp/PWNED_RMT_HOST")


# ── RMT-12 every NON-send hop is bounded; keepalives on every call ──────────
def test_rmt_12_a_stalled_host_bounds_every_probe_hop_and_keeps_the_sweep_going(iso):
    """ConnectTimeout bounds the connect and nothing after it: a host that ACCEPTS and then
    stalls used to hang `cct who --host`, `hosts check` and `top --json` for good (review
    B12). The probe deadline (CCT_REMOTE_PROBE_DEADLINE) caps every hop that is not a send,
    keepalives ride every ssh argv, a sweep reports the wedged host and continues, and `top`
    folds it into an 'unreachable' row instead of crashing."""
    import time

    env = rec_env(iso, hang_on={"--version": 10, "cct who": 10, "cct top": 10})
    env["CCT_REMOTE_PROBE_DEADLINE"] = "1.5"
    # keepalives on EVERY ssh argv (RMT-04's discipline, extended)
    t0 = time.monotonic()
    r = iso.run("who", "--host", "stalled", env=env, timeout=40)
    assert r.returncode == 3, r.stderr
    assert "no answer" in r.stderr and "CCT_REMOTE_PROBE_DEADLINE" in r.stderr
    assert "nothing was sent" in r.stderr  # a probe, so a refusal -- never UNCONFIRMED
    assert time.monotonic() - t0 < 8
    for argv in iso.ssh_argv_lines():
        assert "ServerAliveInterval=5" in argv and "ServerAliveCountMax=2" in argv
    # hosts check: the wedged host is reported and the sweep reaches the next host
    hosts = os.path.join(iso.cct_dir, "hosts")
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(hosts, "w") as fh:
        fh.write("stalled\nanswers\n")
    env2 = rec_env(iso, hang_on={"stalled": 10}, stdout="cct 1.0\n")
    env2["CCT_REMOTE_PROBE_DEADLINE"] = "1.5"
    t0 = time.monotonic()
    r = iso.run("hosts", "check", env=env2, timeout=40)
    assert r.returncode == 3
    assert "wedged     stalled" in r.stdout and "ok         answers" in r.stdout, r.stdout
    assert time.monotonic() - t0 < 8
    # top --json over a stalled host: one unreachable row, no traceback, bounded
    from cct import top
    from cct.config import Config

    cfg = Config.from_env({**iso.env, **env})
    t0 = time.monotonic()
    rows = top._remote_rows(cfg, ["stalled"])
    assert rows == [
        {**top._BLANK_ROW, "name": "(stalled)", "state": "unreachable", "host": "stalled"}
    ]
    assert time.monotonic() - t0 < 8
    # 0 is still "unbounded", explicitly, for a caller that wants it
    assert Config.from_env({**iso.env, "CCT_REMOTE_PROBE_DEADLINE": "0"}).remote_probe_deadline == 0


# ── a host prefix that names THIS machine is local (error hunt 2026-12-08, group Q) ──
def test_rmt_self_host_prefix_is_local_never_ssh(iso):
    """`<this-host>:name` must not ssh to itself.

    On one host, a send to `<its hostname>:agent` and one to `<its alias>:agent` took the ssh hop
    to the machine itself, ssh ended rc 255 (its own key is not authorised there), the send was
    read as "host unreachable", queued, and failed 24 h later: 7 messages lost that way.
    """
    env = {**rec_env(iso), "CCT_HOST": "boxa", "CCT_HOST_ALIASES": "boxb, boxc"}
    for host in ("boxa", "boxb", "boxc"):
        r = iso.run("send", f"{host}:nobody-here", "hello", env=env)
        assert iso.ssh_argv_lines() == [], f"{host}: ssh was invoked for this machine's own name"
        assert f"'{host}' is this host" in r.stderr
        assert "queued" not in (r.stdout + r.stderr).lower()  # the local answer, not the outbox
    # a real other host still takes the hop
    iso.run("send", "somehost:agent", "hello", env=env)
    assert iso.ssh_argv_lines(), "a foreign host must still be reached over ssh"


def test_rmt_self_labels_and_strip(iso):
    import dataclasses

    from cct.remote import self_labels, strip_self

    base = iso.cfg
    cfg = dataclasses.replace(
        base, host_label="boxa.lan", env={**base.env, "CCT_HOST_ALIASES": "boxb"}
    )
    assert {"boxa.lan", "boxa", "boxb"} <= self_labels(cfg)
    assert strip_self(cfg, "boxb:dev") == "dev"
    assert strip_self(cfg, "other:dev") == "other:dev"
    assert strip_self(cfg, "dev") == "dev"


def _ssh_says(iso, stderr, code=255):
    path = os.path.join(iso.state_dir, "ssh-says")
    with open(path, "w") as fh:
        fh.write(f"#!/bin/sh\necho {stderr!r} >&2\nexit {code}\n")
    os.chmod(path, 0o755)
    return {"CCT_SSH": path, "CCT_OUTBOX_RETRY": "0"}


def test_rmt_91_an_ssh_auth_failure_is_refused_loudly_not_queued_as_unreachable(iso):
    """H1: `Permission denied` (rc 255) was 'unreachable, QUEUED rc 9' and died after 24 h."""
    r = iso.run(
        "send", "somehost:agent", "hello", env=_ssh_says(iso, "Permission denied (publickey).")
    )
    assert r.returncode == 3, r.stderr
    assert "REFUSED" in r.stderr and "Permission denied" in r.stderr
    assert "QUEUED" not in r.stderr
    out = iso.run("outbox", env=_ssh_says(iso, "x")).stdout
    assert "somehost" not in out  # nothing pending: it is closed, not waiting 24 h


def test_rmt_92_a_plain_unreachable_host_is_still_queued_rc_9(iso):
    r = iso.run("send", "somehost:agent", "hello", env=_ssh_says(iso, "Connection timed out"))
    assert r.returncode == 9, r.stderr


def test_rmt_93_a_refusal_alert_is_sent_once_an_hour_and_a_background_row_prints_nothing(iso):
    import dataclasses

    from cct import remote

    repo = iso.repo("refusal-alert")
    uuid, _ = iso.seed_transcript(repo)
    target = iso.name("alertee")
    iso.write_mapping(target, uuid=uuid, cwd=repo)  # dormant: the alert is PARKED, nobody wakes
    cfg = dataclasses.replace(iso.cfg, alert_target=target)
    rc, detail = remote._refused(cfg, "badhost", "Permission denied (publickey).", False)
    assert rc == 3 and detail.startswith("ssh-refused:")
    parked = lambda: [  # noqa: E731
        f for _d, _s, fs in os.walk(cfg.cct_dir) for f in fs if "ssh-refused-badhost" in f
    ]
    assert parked()  # the hourly marker exists
    mark = parked()[0]
    before = os.path.getmtime(
        next(os.path.join(d, mark) for d, _s, fs in os.walk(cfg.cct_dir) if mark in fs)
    )
    remote._alert_refused(cfg, "badhost", "again")
    after = os.path.getmtime(
        next(os.path.join(d, mark) for d, _s, fs in os.walk(cfg.cct_dir) if mark in fs)
    )
    assert before == after


def test_rmt_94_the_sender_is_told_in_process_and_an_unroutable_alert_target_is_harmless(
    iso, capsys
):
    from cct import remote

    rc, _ = remote._refused(iso.cfg, "nohost", "Host key verification failed.", True)
    assert rc == 3
    err = capsys.readouterr().err
    assert "REFUSED" in err and "NOT queued" in err  # own row: the sender reads it
    # the default alert target has no agent here: route is "", nothing is delivered, nothing raises


# ── dual-boot hosts: an ordered fallback alias (CCT_HOST_FALLBACK) ──────────
def test_rmt_11_fallback_alias_parses_in_order_and_ignores_junk():
    from types import SimpleNamespace

    from cct.remote import fallbacks

    cfg = SimpleNamespace(
        env={"CCT_HOST_FALLBACK": "dual1:dual1-windows=windows,dual1-b other:x junk dual1:-oBad"}
    )
    assert fallbacks(cfg, "dual1") == [("dual1-windows", "windows"), ("dual1-b", "dual1-b")]
    assert fallbacks(cfg, "other") == [("x", "x")] and fallbacks(cfg, "nope") == []
    assert fallbacks(SimpleNamespace(env={}), "dual1") == []


def _fallback_hosts(iso, per_arg, fb="lin1:win1=windows"):
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "hosts"), "w") as fh:
        fh.write("lin1\n")
    env = rec_env(iso, per_arg=per_arg)
    env["CCT_HOST_FALLBACK"] = fb
    return iso.run("hosts", "check", env=env, check=None)


def test_rmt_12_hosts_check_reports_a_booted_into_windows_host_as_up_not_unreachable(iso):
    r = _fallback_hosts(iso, {"lin1": (255, ""), "win1": (1, "")})
    assert "up" in r.stdout and "lin1" in r.stdout and "(windows, no agents)" in r.stdout
    assert "unreachable" not in r.stdout and r.returncode == 0


def test_rmt_13_a_fallback_that_also_fails_stays_unreachable_and_no_fallback_is_unchanged(iso):
    r = _fallback_hosts(iso, {"lin1": (255, ""), "win1": (255, "")})
    assert "unreachable" in r.stdout and r.returncode != 0
    r = _fallback_hosts(iso, {"lin1": (255, ""), "win1": (1, "")}, fb="")
    assert "unreachable" in r.stdout and r.returncode != 0


def test_rmt_14_a_fallback_that_runs_cct_is_up_with_agents_and_the_primary_wins_when_up(iso):
    r = _fallback_hosts(iso, {"lin1": (255, ""), "win1": (0, "cct 1.0-dev\n")})
    assert "(windows)" in r.stdout and "no agents" not in r.stdout and r.returncode == 0
    r = _fallback_hosts(iso, {"lin1": (0, "cct 1.0-dev\n"), "win1": (1, "")})
    assert "ok" in r.stdout and "windows" not in r.stdout


def test_rmt_15_a_refused_answer_or_model_names_the_real_state_of_a_dual_boot_host(iso):
    from types import SimpleNamespace

    from cct import remote

    cfg = SimpleNamespace(env={"CCT_HOST_FALLBACK": "dual1:dual1-windows=windows"})
    real = remote.run
    remote.run = lambda c, h, a, **k: SimpleNamespace(
        returncode=1 if h == "dual1-windows" else 255, stdout=""
    )
    try:
        assert "is up as windows, no agents (via dual1-windows)" in remote.unreachable_text(
            cfg, "dual1"
        )
        remote.run = lambda c, h, a, **k: SimpleNamespace(returncode=255, stdout="")
        assert remote.unreachable_text(cfg, "dual1") == "'dual1' is unreachable"
        assert remote.unreachable_text(SimpleNamespace(env={}), "dual1") == "'dual1' is unreachable"
    finally:
        remote.run = real


def test_rmt_16_a_fallback_alias_that_times_out_is_skipped_for_the_next_one():
    from types import SimpleNamespace

    from cct import remote
    from cct.errors import CctError

    cfg = SimpleNamespace(env={"CCT_HOST_FALLBACK": "dual1:slow=a,fast=windows"})
    seen = []

    def fake(c, host, args, **kw):
        seen.append(host)
        if host == "slow":
            raise CctError("probe deadline")
        return SimpleNamespace(returncode=1, stdout="")

    real = remote.run
    remote.run = fake
    try:
        assert remote.reached_by_fallback(cfg, "dual1") == ("fast", "windows", False)
        assert seen == ["slow", "fast"]
    finally:
        remote.run = real
