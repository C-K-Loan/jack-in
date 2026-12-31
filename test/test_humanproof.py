"""The human-only gate needs a proof an agent cannot mint (cct/humanproof.py): fakes only."""

import contextlib
import json
import os
import pwd
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import humanproof, isolation, modelswitch, privacy
from cct.config import Config
from cct.errors import CctError
from cct.procutil import proc_start

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import cct_human_proof as helper

ARGV = ["org", "set-isolation", "acme", "--fleet", "f1", "root=on"]


def _cfg(tmp_path, **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return Config.from_env(
        {"HOME": str(home), "PATH": "/usr/bin:/bin", "CCT_TEST_MODE": "1", **env}
    )


def _fake_root(st):  # the tmp tree is "root" for the tests: owned by this uid, not g/o writable
    return st.st_uid == os.getuid() and not st.st_mode & 0o022


class _Marker(type(Path())):
    def write_text(self, text, *a, **k):  # umask-proof: root's marker is 0644
        super().write_text(text, *a, **k)
        self.chmod(0o644)


@pytest.fixture
def world(tmp_path, monkeypatch):
    proofs = tmp_path / "run" / "cct-human"
    proofs.mkdir(parents=True)
    proofs.chmod(0o755)  # umask-proof
    marker = _Marker(tmp_path / "etc-marker")
    monkeypatch.setattr(humanproof, "PROOF_DIR", str(proofs))
    monkeypatch.setattr(humanproof, "MARKER", str(marker))
    monkeypatch.setattr(humanproof, "_argv", lambda: list(ARGV))
    monkeypatch.setattr(humanproof, "_root_owned", _fake_root)
    # the OLD heuristic says "human" for every scenario: the proof must not care
    monkeypatch.setattr(modelswitch, "_not_human", lambda cfg, w: "")
    return _cfg(tmp_path), proofs, marker


def _proof(proofs, argv=ARGV, uid=None, expires=None, name="p1.json", mode=0o644, **who):
    row = {
        "uid": os.getuid() if uid is None else uid,
        "argv_sha256": humanproof.argv_hash(argv),
        "expires": time.time() + 60 if expires is None else expires,
        "pid": os.getpid(),
        "start": proc_start(os.getpid()),
        **who,
    }
    path = proofs / name
    path.write_text(json.dumps(row))
    path.chmod(mode)
    return path


def test_hp_01_legacy_until_root_installs_the_marker(world):
    cfg, _, marker = world
    assert not humanproof.strict()
    assert isolation._not_human(cfg) == ""  # the old heuristic (faked human) still applies
    assert isolation._proof_kind() == "legacy"
    marker.write_text("")
    assert humanproof.strict() and isolation._proof_kind() == "root"
    marker.chmod(0o666)  # a marker anyone can write is not root's
    assert not humanproof.strict()
    marker.unlink()
    marker.mkdir()  # not a regular file
    assert not humanproof.strict()


@pytest.mark.parametrize(
    ("scenario", "env"),
    [
        ("setsid -f env -i", {}),
        ("systemd-run --user --pipe (faked)", {"INVOCATION_ID": "x", "JOURNAL_STREAM": "8:1"}),
        ("nohup / double fork", {"HOME": "/home/x"}),
        ("a pane agent's env", {"TMUX_PANE": "%3", "CCT_AGENT": "dev", "CLAUDECODE": "1"}),
    ],
)
def test_hp_02_every_agent_route_is_refused_without_a_proof(world, tmp_path, scenario, env):
    _, _, marker = world
    marker.write_text("")
    cfg = _cfg(tmp_path, **env)
    why = isolation._not_human(cfg)
    assert "cct-human-proof" in why, scenario


def test_hp_03_a_fresh_proof_for_this_argv_is_accepted(world):
    cfg, proofs, marker = world
    marker.write_text("")
    _proof(proofs)
    assert isolation._not_human(cfg) == ""


@pytest.mark.parametrize(
    "kw",
    [
        {"argv": ["org", "set-isolation", "acme", "--fleet", "f1", "root=off"]},  # other command
        {"argv": ["org set-isolation acme --fleet f1 root=on"]},  # same words, one arg
        {"uid": os.getuid() + 1},  # another uid's proof
        {"expires": time.time() - 1},  # expired
        {"mode": 0o666},  # writable by anyone: not root's
        {"pid": os.getpid() + 1},  # another process
        {"start": "1"},  # an earlier process that had this pid
        {"pid": None, "start": None},  # an older helper that names no process
    ],
)
def test_hp_04_a_proof_for_something_else_is_refused(world, kw):
    cfg, proofs, marker = world
    marker.write_text("")
    _proof(proofs, **kw)
    assert isolation._not_human(cfg)


def test_hp_05_junk_in_the_proof_dir_is_ignored(world, tmp_path):
    cfg, proofs, marker = world
    marker.write_text("")
    (proofs / "bad.json").write_text("{not json")
    (proofs / "short.json").write_text(json.dumps({"uid": os.getuid()}))
    for n in ("bad.json", "short.json"):
        (proofs / n).chmod(0o644)
    (proofs / "dir.json").mkdir()
    (proofs / "link.json").symlink_to(_proof(proofs, name="real.json", expires=1))
    assert isolation._not_human(cfg)
    humanproof.PROOF_DIR = str(tmp_path / "missing")  # no dir at all
    assert isolation._not_human(cfg)


def test_hp_06_a_dir_that_is_not_roots_is_refused(world, monkeypatch):
    cfg, proofs, marker = world
    marker.write_text("")
    _proof(proofs)
    proofs.chmod(0o777)
    assert isolation._not_human(cfg)
    proofs.chmod(0o755)


@pytest.mark.skipif(os.getuid() == 0, reason="root may own the files")
def test_hp_07_a_file_this_uid_owns_is_never_root_owned(tmp_path):
    f = tmp_path / "forged.json"
    f.write_text("{}")
    assert not humanproof._root_owned(os.lstat(f))  # the REAL check: an agent cannot mint root
    st = os.lstat("/etc/passwd")  # in a user namespace the host's root reads as nobody
    assert humanproof._root_owned(st) == (st.st_uid == 0)


def test_hp_08_gate_audits_every_attempt_with_the_proof_kind(world):
    cfg, proofs, marker = world
    marker.write_text("")
    log = Path(cfg.cct_dir) / "isolation-audit.jsonl"
    with pytest.raises(CctError, match="this turns root on for acme/f1"):
        isolation.gate(cfg, "acme/f1", "set-isolation", {}, ["turns root on"])
    _proof(proofs)
    isolation.gate(cfg, "acme/f1", "set-isolation", {}, ["turns root on"])
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [(r["by"], r["verdict"], r["proof"]) for r in rows] == [
        ("agent", "refused", "root"),
        ("human", "ok", "root"),
    ]


def test_hp_09_set_private_audits_the_proof_kind(world, monkeypatch):
    cfg, _, _ = world
    from cct import orgs

    orgs.add_org_file(cfg, "acme")
    monkeypatch.setattr(orgs, "org_of_fleet", lambda c, f: "acme")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "agent pane")
    with pytest.raises(CctError, match="only the human may turn a fleet's privacy"):
        privacy.command(cfg, ["acme", "on"], "f1")
    row = json.loads((Path(cfg.cct_dir) / "isolation-audit.jsonl").read_text().splitlines()[-1])
    assert (row["verb"], row["by"], row["verdict"], row["proof"]) == (
        "set-private",
        "agent",
        "refused",
        "legacy",
    )


def _gate_code(proofs, marker):
    """A program that prints what the gate says to a process of its own ('' = human)."""
    return (
        "import sys; sys.path.insert(0, %r)\n"
        "from cct import humanproof, isolation, modelswitch\n"
        "from cct.config import Config\n"
        "humanproof.PROOF_DIR, humanproof.MARKER = %r, %r\n"
        "humanproof._argv = lambda: %r\n"
        "humanproof._root_owned = lambda st: st.st_uid == %d and not st.st_mode & 0o022\n"
        "modelswitch._not_human = lambda c, w: ''\n"
        "print(isolation._not_human(Config.from_env({'HOME': '/nonexistent'})))\n"
    ) % (str(Path(__file__).resolve().parent.parent), str(proofs), str(marker), ARGV, os.getuid())


@pytest.mark.skipif(not shutil.which("setsid"), reason="needs util-linux setsid")
def test_hp_10_real_setsid_env_i_process_is_refused(world, tmp_path):
    """The live bypass, for real: reparented, no ctty, empty env. Strict mode still says no."""
    cfg, proofs, marker = world
    marker.write_text("")
    code = _gate_code(proofs, marker)
    out = subprocess.run(
        ["setsid", "-w", "env", "-i", sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout
    assert "cct-human-proof" in out


# ---- the root-side helper (scripts/cct_human_proof.py), faked: no sudo, no setuid -------------
@pytest.fixture
def root(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(helper, "PROOF_DIR", str(tmp_path / "proofs"))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "initgroups", lambda n, g: calls.append(("groups", n, g)))
    monkeypatch.setattr(os, "setgid", lambda g: calls.append(("gid", g)))
    monkeypatch.setattr(os, "setuid", lambda u: calls.append(("uid", u)))
    monkeypatch.setattr(os, "execve", lambda f, a, e: calls.append(("exec", f, a, e)))
    human = tmp_path / "human"
    cct = human / ".local" / "bin" / "cct"
    cct.parent.mkdir(parents=True)
    cct.write_text("#!/bin/sh\n")
    cct.chmod(0o755)
    pw = pwd.struct_passwd(("alice", "x", 1000, 1001, "", str(human), "/bin/sh"))
    monkeypatch.setattr(pwd, "getpwuid", {1000: pw}.__getitem__)
    monkeypatch.setenv("SUDO_UID", "1000")
    for key, val in (("HOME", "/root"), ("USER", "root"), ("LOGNAME", "root")):
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("PATH", "/nonexistent/sbin")  # sudo's secure_path: no cct in it
    return calls


def test_hp_11_helper_writes_the_proof_and_drops_to_the_human(root, tmp_path, monkeypatch):
    monkeypatch.setenv("CCT_DIR", "/tmp/planted")  # what an agent typed into the terminal before
    monkeypatch.setenv("HOME", "/root")  # what sudo leaves
    monkeypatch.setenv("TERM", "xterm")
    old = tmp_path / "proofs"
    old.mkdir()
    (old / "stale.json").write_text(json.dumps({"expires": 1}))
    (old / "junk.json").write_text("nope")
    assert helper.main(["cct", *ARGV]) == 0
    *drop, (_, exe, argv, env) = root
    assert drop == [("groups", "alice", 1001), ("gid", 1001), ("uid", 1000)]
    human = tmp_path / "human"
    assert exe == str(human / ".local/bin/cct") and argv == ["cct", *ARGV]
    assert [k for k in env if k.startswith("CCT_")] == [] and env["TERM"] == "xterm"
    assert (env["HOME"], env["USER"], env["LOGNAME"]) == (str(human), "alice", "alice")
    assert env["PATH"] == f"/nonexistent/sbin:{human}/.local/bin" and env["SUDO_UID"] == "1000"
    files = sorted(os.listdir(old))
    assert "stale.json" not in files and "junk.json" in files
    new = [f for f in files if f.startswith("1000-")]
    assert len(new) == 1
    row = json.loads((old / new[0]).read_text())
    assert row["uid"] == 1000 and row["argv_sha256"] == humanproof.argv_hash(ARGV)
    assert (row["pid"], row["start"]) == (os.getpid(), proc_start(os.getpid()))
    assert 0 < row["expires"] - time.time() <= helper.TTL
    assert oct((old / new[0]).stat().st_mode & 0o777) == "0o644"


def test_hp_12_helper_refuses_misuse(root, monkeypatch, capsys):
    assert helper.main(["cct"]) == 2  # nothing to run
    assert helper.main(["bash", "-c", "x"]) == 2  # only cct
    monkeypatch.setenv("SUDO_UID", "0")
    assert helper.main(["cct", "x"]) == 2  # from root itself
    monkeypatch.delenv("SUDO_UID")
    assert helper.main(["cct", "x"]) == 2  # not under sudo
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("SUDO_UID", "1000")
    assert helper.main(["cct", "x"]) == 2  # not root
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(helper.pwd, "getpwuid", {}.__getitem__)  # KeyError, as for a missing row
    assert helper.main(["cct", "x"]) == 2  # a uid without an account
    assert root == []
    assert "cct-human-proof" in capsys.readouterr().err


def test_hp_13_helper_refuses_before_the_proof_when_nothing_can_run(
    root, tmp_path, monkeypatch, capsys
):
    (tmp_path / "human/.local/bin/cct").unlink()
    assert helper.main(["cct", "x"]) == 2
    assert "no cct to run" in capsys.readouterr().err
    monkeypatch.setenv("SUDO_UID", "4242")
    assert helper.main(["cct", "x"]) == 2
    assert "no account has uid 4242" in capsys.readouterr().err
    assert root == [] and not (tmp_path / "proofs").exists()


def test_hp_40_helper_takes_cct_from_sudos_path_before_the_accounts(root, tmp_path, monkeypatch):
    """~/.local/bin is writable by the account's agents: it is the last place looked at."""
    system = tmp_path / "system" / "cct"
    system.parent.mkdir()
    system.write_text("#!/bin/sh\n")
    system.chmod(0o755)
    monkeypatch.setenv("PATH", str(system.parent))
    assert helper.main(["cct", "x"]) == 0
    assert root[-1][1] == str(system)


def test_hp_41_helper_runs_isolated_from_the_callers_python_settings():
    with open(helper.__file__, encoding="utf-8") as f:
        assert f.readline() == "#!/usr/bin/python3 -I\n"


def test_hp_42_the_refusal_says_sudo_forgets_the_password(tmp_path, monkeypatch):
    monkeypatch.setattr(humanproof, "PROOF_DIR", str(tmp_path / "none"))
    assert "`sudo -k cct-human-proof cct" in humanproof.check(None)


def test_hp_14_the_real_argv_seam_is_what_cct_was_started_with(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["cct", *ARGV])
    assert humanproof._argv() == ARGV


def test_hp_15_the_audit_row_records_the_real_proof_the_gate_used(tmp_path, monkeypatch):
    """P1 2026-12-21: a legacy ALLOW is `legacy-bare` (the tightened bare shape: a /proc
    parent chain with no tmux server, the caller's own controlling terminal, and the
    login/terminal ancestor that allocated it) — never the bare `legacy` a forged pass used
    to launder itself with; a legacy refusal keeps `legacy`; a seam patched with a plain
    string (no evidence to name) falls back to the gate MODE exactly as before."""
    from cct import lifecycle

    term = (1 << 22) + 8001  # above any pid_max: never a pid of ours
    monkeypatch.setattr(
        lifecycle, "_ancestor_parents", lambda pid: {os.getpid(): (term, "pts/9"), term: (1, "?")}
    )
    monkeypatch.setattr(
        lifecycle, "_proc_comm", lambda pid: "gnome-terminal-server" if pid == term else "sh"
    )
    who = isolation._not_human(_cfg(tmp_path))
    assert who == "" and isolation._proof_used(who) == "legacy-bare"  # the real evidence
    assert isolation._evidence_used(who)["verdict"] == "bare"
    # a tmux server as the caller's direct parent: the in-pane refusal
    monkeypatch.setattr(
        lifecycle, "_ancestor_parents", lambda pid: {os.getpid(): (999999, "?"), 999999: (1, "?")}
    )
    monkeypatch.setattr(
        lifecycle, "_proc_comm", lambda pid: "tmux: server" if pid == 999999 else "sh"
    )
    monkeypatch.setattr(lifecycle, "tmux_server_socket", lambda pid: "")
    who = isolation._not_human(_cfg(tmp_path))
    assert who and isolation._proof_used(who) == "legacy"
    assert isolation._evidence_used(who)["verdict"] == "agent-pane"
    assert isolation._proof_used("under an agent pane") == "legacy"  # a patched seam: the mode
    assert isolation._evidence_used("under an agent pane") is None


def test_hp_16_the_dash_proof_store_is_one_time_ttl_bounded_and_fail_closed(tmp_path, monkeypatch):
    """cct/dashproof (the NARROW dash exception's mint/verify): a token verifies exactly once
    (the consume removes it), an expired token is invalid, mint fails to '' when the store
    cannot be written, and verify fails closed when the consume cannot be saved."""
    from cct import dashproof
    from cct.config import Config

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "c")})
    token = dashproof.mint(cfg)
    assert token and dashproof.verify_and_consume(cfg, token) is True
    assert dashproof.verify_and_consume(cfg, token) is False, "a replayed token is invalid"
    assert dashproof.verify_and_consume(cfg, "") is False
    stale = dashproof.mint(cfg, ttl_s=-1.0)
    assert stale and dashproof.verify_and_consume(cfg, stale) is False, "expired is invalid"
    assert dashproof.mint(cfg, ttl_s=0.0), "a zero-TTL mint still records (verify prunes it)"

    def _no_store_writes(*_a, **_kw):
        raise OSError("read-only")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dashproof, "write_json_atomic", _no_store_writes)
        assert dashproof.mint(cfg) == "", "a store that cannot be written fails to ''"
    # verify fails closed when the CONSUME cannot be saved (the token must not stay replayable)
    tok = dashproof.mint(cfg)
    assert tok
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(dashproof, "write_json_atomic", _no_store_writes)
        assert dashproof.verify_and_consume(cfg, tok) is False


def test_hp_18_tokens_minted_and_spent_at_the_same_time_are_all_good(tmp_path):
    """Two dash requests at once: neither may lose the other's token."""
    from concurrent.futures import ThreadPoolExecutor

    from cct import dashproof
    from cct.config import Config

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "c")})
    spend = lambda _i: dashproof.verify_and_consume(cfg, dashproof.mint(cfg))  # noqa: E731
    with ThreadPoolExecutor(8) as ex:
        assert list(ex.map(spend, range(80))) == [True] * 80
    assert os.stat(dashproof.store_path(cfg)).st_mode & 0o777 == 0o600


# ---- without the strict proof an approval is recorded as unverified, and says so --------------
def _rows(cfg):
    log = Path(cfg.cct_dir) / "isolation-audit.jsonl"
    return [json.loads(x) for x in log.read_text().splitlines()]


def test_hp_17_an_unproven_loosening_warns_and_never_reads_as_the_human(world, capsys):
    cfg, proofs, marker = world
    isolation.gate(cfg, "acme/f1", "set-isolation", {}, ["turns root on"])
    isolation.gate(cfg, "acme/f1", "set-isolation", {}, [])  # a tightening: no warning
    err = capsys.readouterr().err
    assert err.count("warning") == 1 and "turns root on for acme/f1" in err
    marker.write_text("")
    _proof(proofs)
    isolation.gate(cfg, "acme/f1", "set-isolation", {}, ["turns root on"])
    assert capsys.readouterr().err == ""
    assert [(r["by"], r["proof"], r["verdict"]) for r in _rows(cfg)] == [
        ("unverified", "legacy-unverified", "ok"),
        ("unverified", "legacy-unverified", "ok"),
        ("human", "root", "ok"),
    ]


def test_hp_18_every_gated_verb_records_and_warns_the_same_way(world, capsys, monkeypatch):
    from cct import archive, backupflag, cellreport, egressunit, headless, orgs, relay

    cfg, _, _ = world
    orgs.add_org_file(cfg, "acme")
    orgs.add_fleet(cfg, "acme", "f1")
    privacy.command(cfg, ["acme", "on"], "f1")  # tightening
    backupflag.command(cfg, ["acme", "off"], "f1")
    assert capsys.readouterr().err == ""
    backupflag.command(cfg, ["acme", "on"], "f1")  # backup ON for a private fleet loosens
    assert "set-backup on" in capsys.readouterr().err
    privacy.command(cfg, ["acme", "off"], "f1")
    assert "set-private off" in capsys.readouterr().err
    privacy.command(cfg, ["acme", "off"], "f1")  # already off: nothing opened
    assert capsys.readouterr().err == ""
    units = ((egressunit, "egress-unit"), (relay, "vpn-relay"), (cellreport, "cell-report"))
    for module, name in units:
        module._human_only(cfg, "rm")
        assert capsys.readouterr().err == ""
        for verb in ("install", "enable"):
            module._human_only(cfg, verb)
            assert f"{name} {verb}" in capsys.readouterr().err
    os.makedirs(os.path.join(cfg.agent_root, "acme"))
    headless.register(cfg, "desk", desc="d", project="acme")
    monkeypatch.setattr(isolation, "_not_human", lambda c: "agent pane")
    with pytest.raises(CctError, match="the human's call"):
        archive.refuse_live(cfg, None, "desk", {"kind": headless.KIND})
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    archive.refuse_live(cfg, None, "desk", {"kind": headless.KIND})
    got = {(r["verb"], r["by"], r["proof"]) for r in _rows(cfg)}
    assert {v for v, by, _ in got if by == "human"} == set()
    for verb in ("set-private", "set-backup", "register-headless", "archive-headless"):
        assert (verb, "unverified", "legacy-unverified") in got
    assert ("archive-headless", "agent", "legacy") in got


# ---- one check for every verb --------------------------------------------------------------------
def test_hp_19_strict_mode_covers_model_and_answer(world, monkeypatch):
    """Both ask the check every other verb asks: once the marker is there only the proof counts."""
    from cct import promptcli
    from cct.errors import EXIT_BLOCKED

    cfg, proofs, marker = world  # the legacy check says "human" throughout
    went = []
    monkeypatch.setattr(promptcli, "answer_local", lambda *a, **k: went.append("answer") or 0)
    live = SimpleNamespace(has_live=lambda n: False, mapping=lambda n: None)
    answer = ["--hash", "a1b2c3d4", "--pick", "1", "--", "agent-x"]
    switch = ["agent-x", modelswitch.MODELS[0]]
    marker.write_text("")
    for run, argv in ((modelswitch.run, switch), (promptcli.run_answer, answer)):
        with pytest.raises(CctError, match="no human proof for this exact command") as e:
            run(cfg, live, list(argv))
        assert e.value.exit_code == EXIT_BLOCKED
    assert went == []
    _proof(proofs)
    assert promptcli.run_answer(cfg, live, list(answer)) == 0 and went == ["answer"]
    with pytest.raises(CctError, match="is not running"):  # past the gate
        modelswitch.run(cfg, live, list(switch))


def test_hp_20_the_relay_marker_picks_the_rule_only_for_the_relayed_verbs(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(humanproof, "strict", lambda: False)
    monkeypatch.setattr(modelswitch, "_not_human", lambda c, w: seen.append(dict(c.env)) or "")
    cfg = _cfg(tmp_path, CCT_ROUTED="1")
    assert isolation._not_human(cfg) == isolation.not_human_typed(cfg) == ""
    assert ["CCT_ROUTED" in env for env in seen] == [False, True]
    assert cfg.env["CCT_ROUTED"] == "1"  # the caller's own config is untouched


def test_hp_21_two_dash_requests_at_once_keep_both_tokens(tmp_path, monkeypatch):
    from cct import dashproof

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "c")})
    real, inside = dashproof._live, threading.Barrier(2)

    def slow(c, now):  # unlocked, both readers would meet here holding the same empty store
        rows = real(c, now)
        with contextlib.suppress(threading.BrokenBarrierError):
            inside.wait(0.3)
        return rows

    monkeypatch.setattr(dashproof, "_live", slow)
    tokens = []
    threads = [threading.Thread(target=lambda: tokens.append(dashproof.mint(cfg))) for _ in "ab"]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    monkeypatch.setattr(dashproof, "_live", real)
    assert len(set(tokens)) == 2 and os.stat(dashproof.store_path(cfg)).st_mode & 0o777 == 0o600
    assert not dashproof.verify_and_consume(cfg, "caf\u00e9")  # not ascii: refused, no crash
    assert [dashproof.verify_and_consume(cfg, t) for t in tokens] == [True, True]


def test_hp_22_a_junk_proof_store_holds_no_token(tmp_path):
    from cct import dashproof

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "c")})
    os.makedirs(cfg.cct_dir)
    Path(dashproof.store_path(cfg)).write_text('["t"]')
    assert dashproof.verify_and_consume(cfg, "t") is False
    assert dashproof.verify_and_consume(cfg, dashproof.mint(cfg)) is True


def test_hp_23_strict_mode_covers_closing_an_inbox_item(world, monkeypatch):
    """No agent route closes the human's item once the marker is there; the root proof does."""
    from cct import dashproof, items, provenance
    from cct.errors import EXIT_BLOCKED

    cfg, proofs, marker = world  # the legacy check says "human" throughout
    monkeypatch.setattr(provenance, "proven_name", lambda *_a: "")
    monkeypatch.setattr(items, "_relayed_without_proc", lambda _c: True)
    rec = {"id": "q-1", "from": "poster"}
    routes = ({}, {"relayed": True}, {"dash_proof": dashproof.mint(cfg)})
    marker.write_text("")
    for how in routes:
        with pytest.raises(CctError, match="no human proof for this exact command") as e:
            items.closer(cfg, None, rec, **how)
        assert e.value.exit_code == EXIT_BLOCKED
    _proof(proofs)
    assert items.closer(cfg, None, rec) == items.HUMAN
    marker.unlink()  # not strict: the token was not spent by the refusal
    assert [items.closer(cfg, None, rec, **how) for how in routes] == [items.HUMAN] * 3


def test_hp_24_an_argument_that_is_not_utf8_hashes_as_its_bytes(world, monkeypatch):
    """It ended in a traceback instead of the refusal (and the helper died as root)."""
    cfg, proofs, _ = world
    argv = [*ARGV, os.fsdecode(b"caf\xe9")]
    monkeypatch.setattr(humanproof, "_argv", lambda: argv)
    assert "no human proof" in humanproof.check(cfg)
    _proof(proofs, argv)
    assert humanproof.check(cfg) == ""


def test_hp_30_the_proof_is_good_for_the_one_process_root_started(world):
    """A second process with the very same words is refused, whatever settings it brings."""
    cfg, proofs, marker = world
    marker.write_text("")
    _proof(proofs)  # for THIS process
    assert isolation._not_human(cfg) == ""
    run = {"capture_output": True, "text": True, "timeout": 60, "check": True}
    again = [sys.executable, "-c", _gate_code(proofs, marker)]
    env = {**os.environ, "CCT_DIR": str(proofs.parent / "planted")}
    assert "cct-human-proof" in subprocess.run(again, env=env, **run).stdout


def test_hp_31_an_exec_keeps_the_proof(world):
    """What the root-side helper relies on: the command it becomes has its pid and start time."""
    _, proofs, marker = world
    marker.write_text("")
    row = json.loads(_proof(proofs, name="mine.json").read_text())
    become = (
        "import json, os, sys; sys.path.insert(0, %r)\n"
        "import cct_human_proof as helper\n"
        "row = {**%r, 'pid': os.getpid(), 'start': helper.own_start()}\n"
        "fd = os.open(%r, os.O_CREAT | os.O_WRONLY, 0o644)\n"
        "os.write(fd, json.dumps(row).encode()); os.close(fd)\n"
        "os.execv(sys.executable, [sys.executable, '-c', %r])\n"
    ) % (str(Path(helper.__file__).parent), row, str(proofs / "x.json"), _gate_code(proofs, marker))
    out = subprocess.run(
        [sys.executable, "-c", become], capture_output=True, text=True, timeout=60, check=True
    )
    assert out.stdout == "\n"


def test_hp_32_without_proc_no_proof_counts(world, monkeypatch):
    cfg, proofs, marker = world
    marker.write_text("")
    monkeypatch.setattr(humanproof, "proc_start", lambda pid: "")
    _proof(proofs, start="")
    assert isolation._not_human(cfg)


def test_hp_14_helper_runs_nothing_the_caller_planted(tmp_path):
    """Started by its own first line, with a PATH and PYTHONPATH a sudoers file might keep: neither
    a planted `python3` nor a planted `json.py` runs (it is the root program)."""
    ran = tmp_path / "ran"
    fake = tmp_path / "python3"
    fake.write_text(f'#!/bin/sh\necho path > "{ran}"\n')
    fake.chmod(0o755)
    (tmp_path / "json.py").write_text(f"open({str(ran)!r}, 'w').write('module')\n")
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "PYTHONPATH": str(tmp_path), "HOME": str(tmp_path)}
    out = subprocess.run([helper.__file__], env=env, capture_output=True, text=True, timeout=60)
    assert not ran.exists()
    assert out.returncode == 2 and "run it as" in out.stderr
