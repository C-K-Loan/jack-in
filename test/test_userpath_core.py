"""scripts/userpath_core.py: the PASS line, the stamp, verify, the owner message.

Fakes only: no call, no ticket."""

import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import userpath_core as up  # noqa: E402

SHA = "cde797bcf058802385a9740c4a3e762fae95c452"


def fake(out="", rc=0, calls=None):
    def run(argv):
        if calls is not None:
            calls.append(list(argv))
        return subprocess.CompletedProcess(argv, rc, out, "")

    return run


def ver(sha=SHA[:9]):
    return fake(f"cct 1.1.0-dev ({sha})\n")


def stamp(tmp_path, level="send", kind="calls", result="PASS", now=1000.0):
    line = (
        up.pass_line(kind, SHA, level, "x")
        if result == "PASS"
        else up.fail_line(kind, SHA, "send", "none", "x")
    )
    up.write_run(str(tmp_path), kind, level, SHA, result, line, now=now)
    return line


def test_lines():
    assert (
        up.pass_line("calls", SHA, "send", "r1", sent=1)
        == "USERPATH calls PASS cde797bc level=send sent=1 run=r1"
    )
    assert (
        up.pass_line("fleet", SHA, "", "r1", page="skipped")
        == "USERPATH fleet PASS cde797bc page=skipped run=r1"
    )
    assert (
        up.fail_line("fleet", SHA, "send", "why", "r1")
        == "USERPATH fleet FAIL cde797bc at send: why run=r1"
    )


def test_owners_and_message(tmp_path):
    assert up.owner_names([]) == ["cct-lanes"]
    assert up.owner_names(["cct-gate", "cct-gate", "cct-lanes"]) == ["cct-gate", "cct-lanes"]
    for bad in ("sw-dev-1", "alice", "voice-master"):
        with pytest.raises(ValueError):
            up.owner_names([bad])
    calls = []
    f = str(tmp_path / "run.json")
    assert up.notify_owners(["cct-lanes"], "LINE", f, dev="sw-x-1", runner=fake("", 5, calls)) == [
        5
    ]
    assert calls == [["cct", "send", "--file", f + ".msg", "cct-lanes"]]
    assert "dev: sw-x-1" in pathlib.Path(f + ".msg").read_text()
    with pytest.raises(Exception, match="reserved"):
        up.notify_owners(["cct-lanes"], "L", f, dev="bad:name", runner=fake())
    with pytest.raises(ValueError):
        up.notify_owners(["x"], "L", f, runner=fake())


def test_never_reaches_the_human():
    src = (REPO / "scripts" / "userpath_core.py").read_text()
    for word in ("send-human", "inbox_post", "blocker", "fyi", 'cct", "ask', 'review"'):
        assert word not in src


def test_deploy_line_and_redeploy():
    assert up.DEPLOY_FAIL.endswith("exit 1; }") and "|| echo" not in up.DEPLOY_FAIL
    assert up.redeploy_line(SHA) == f"DEPLOY_SHA={SHA} bash deploy.sh"
    for bad in (SHA[:8], SHA + "0", "x" * 40, SHA + "; rm -rf /"):
        assert up.redeploy_line(bad) == ""


def test_stamp_is_private(tmp_path):
    d = tmp_path / "up"
    stamp(d)
    assert oct(os.stat(d).st_mode & 0o777) == "0o700"
    f = next((d / "runs").iterdir())
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"
    assert oct(os.stat(d / "last-calls.json").st_mode & 0o777) == "0o600"
    assert json.loads((d / "last-calls.json").read_text())["sha"] == "cde797bc"


def test_verify_pass_and_reads_sha(tmp_path):
    line = stamp(tmp_path)
    assert up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0) == (True, line)
    assert up.verify(str(tmp_path), "calls", "/t", sha=SHA[:7], runner=ver(), now=1100.0)[0]
    ok, why = up.verify(str(tmp_path), "calls", "/t", sha="deadbeef", runner=ver(), now=1100.0)
    assert not ok and "not the deployed sha" in why
    ok, why = up.verify(str(tmp_path), "calls", "/t", runner=ver("aaaaaaaaa"), now=1100.0)
    assert not ok and "stamp is for cde797bc" in why
    assert (
        "does not say"
        in up.verify(str(tmp_path), "calls", "/t", runner=fake("junk"), now=1100.0)[1]
    )


def test_verify_level_age_result_kind(tmp_path):
    stamp(tmp_path, level="smoke")
    assert up.verify(str(tmp_path), "calls", "/t", need_level="smoke", runner=ver(), now=1100.0)[0]
    ok, why = up.verify(str(tmp_path), "calls", "/t", need_level="send", runner=ver(), now=1100.0)
    assert not ok and "level send is needed" in why
    ok, why = up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1000.0 + up.MAX_AGE_S + 1)
    assert not ok and "older" in why
    assert not up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=900.0)[
        0
    ]  # a stamp from the future
    assert "no stamp" in up.verify(str(tmp_path), "fleet", "/t", runner=ver(), now=1100.0)[1]
    assert "unknown kind" in up.verify(str(tmp_path), "x", "/t", runner=ver())[1]
    stamp(tmp_path, result="FAIL")
    assert "did not pass" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]


def test_verify_run_file_must_agree(tmp_path):
    stamp(tmp_path)
    run = next((tmp_path / "runs").iterdir())
    row = json.loads(run.read_text())
    row["level"] = "smoke"
    run.write_text(json.dumps(row))
    os.chmod(run, 0o600)
    assert "run file" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]
    run.unlink()
    assert "run file" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]


def test_verify_refuses_open_or_odd_stamps(tmp_path):
    stamp(tmp_path)
    s = tmp_path / "last-calls.json"
    os.chmod(s, 0o644)
    assert "not private" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]
    s.write_text("[1]")
    os.chmod(s, 0o600)
    assert "no stamp" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]
    s.write_text("{not json")
    assert "no stamp" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]
    s.write_text(json.dumps({"id": "../x", "result": "PASS"}))
    assert "no run id" in up.verify(str(tmp_path), "calls", "/t", runner=ver(), now=1100.0)[1]


def test_main(tmp_path, monkeypatch, capsys):
    line = stamp(tmp_path, now=up.time.time())
    monkeypatch.setattr(up, "_run", fake(f"cct 1.1.0-dev ({SHA[:9]})\n"))
    monkeypatch.setattr(up, "deployed_sha", lambda tree, runner=None: SHA[:9])
    args = ["verify", "--kind", "calls", "--tree", "/t", "--dir", str(tmp_path)]
    assert up.main(args) == 0
    assert capsys.readouterr().out.strip() == line
    assert up.main([*args, "--need-level", "send", "--sha", "deadbeef"]) == 1
    assert "NOT VERIFIED" in capsys.readouterr().err
    monkeypatch.setenv("CCT_USERPATH_DIR", str(tmp_path))
    assert up.default_dir() == str(tmp_path)
    monkeypatch.delenv("CCT_USERPATH_DIR")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert up.default_dir() == str(tmp_path / ".cct" / "userpath")


def test_the_script_runs_as_a_program(monkeypatch, capsys):
    """`python3 scripts/userpath_core.py --help`: the main guard hands over to main()."""
    import runpy

    monkeypatch.setattr(sys, "argv", ["userpath_core.py", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(REPO / "scripts" / "userpath_core.py"), run_name="__main__")
    assert e.value.code == 0 and "verify" in capsys.readouterr().out


def test_real_runner_and_default_deployed(tmp_path):
    t = tmp_path / "bin"
    t.mkdir()
    (t / "cct").write_text(f"#!/bin/sh\necho 'cct 1.1.0-dev ({SHA[:9]})'\n")
    os.chmod(t / "cct", 0o755)
    assert up.deployed_sha(str(tmp_path)) == SHA[:9]


def test_write_run_puts_the_id_in_the_line(tmp_path):
    run_id = up.write_run(
        str(tmp_path), "fleet", "smoke", SHA, "PASS", up.pass_line("fleet", SHA, "", "@"), now=5.0
    )
    assert json.loads((tmp_path / "last-fleet.json").read_text())["line"].endswith(f"run={run_id}")


def test_notify_timeout_is_noted_not_retried(tmp_path):
    seen = []

    def runner(argv):
        seen.append(argv)
        raise subprocess.TimeoutExpired(argv, 200)

    assert up.notify_owners(["cct-lanes"], "L", str(tmp_path / "r.json"), runner=runner) == [124]
    assert len(seen) == 1


def test_notify_default_runner_waits_long(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(up, "run_cmd", lambda argv, timeout=30: got.append(timeout) or fake()(argv))
    assert up.notify_owners(["cct-gate"], "L", str(tmp_path / "r.json")) == [0]
    assert got == [up.SEND_S] and up.SEND_S >= 200
