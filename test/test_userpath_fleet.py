"""scripts/userpath_fleet.py: fake bwrap runner, fake cct. No box, no engine, no real home."""

import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import userpath_core as core  # noqa: E402
import userpath_fleet as fl  # noqa: E402

SHA = "cde797bcf058802385a9740c4a3e762fae95c452"
GOOD = {"result": "PASS", "failed": "", "why": "", "sent": 1, "ms": 52000}
BAD = {"result": "FAIL", "failed": "peek", "why": "peek does not show the text", "sent": 1, "ms": 5}


def cp(out="", rc=0, err=""):
    return subprocess.CompletedProcess([], rc, out, err)


def version_runner(sha=SHA[:9]):
    return lambda argv: cp(f"cct 1.1.0-dev ({sha})\n")


def fake_home(monkeypatch, home):
    monkeypatch.setattr(fl.pwd, "getpwuid", lambda uid: type("P", (), {"pw_dir": str(home)})())


def test_the_script_runs_as_a_program(monkeypatch, capsys):
    """`python3 scripts/userpath_fleet.py --help`: the main guard hands over to main(), no box."""
    import runpy

    monkeypatch.setattr(sys, "argv", ["userpath_fleet.py", "--help"])
    with pytest.raises(SystemExit) as e:
        runpy.run_path(str(REPO / "scripts" / "userpath_fleet.py"), run_name="__main__")
    assert e.value.code == 0 and "--inside" not in capsys.readouterr().out


def test_box_argv_hides_the_real_home(tmp_path, monkeypatch):
    home = tmp_path / "realhome"
    (home / ".cct").mkdir(parents=True)
    tree = tmp_path / "tree"
    tree.mkdir()
    fake_home(monkeypatch, home)
    argv = fl.box_argv(
        "/usr/bin/bwrap", str(tree), "/usr/bin/python3", str(tmp_path / "w"), SHA[:9]
    )
    for flag in ("--unshare-all", "--die-with-parent", "--new-session", "--clearenv"):
        assert flag in argv
    pairs = list(zip(argv, argv[1:], strict=False))
    assert ("--tmpfs", "/home") in pairs and ("--tmpfs", "/tmp") in pairs
    ro = [b for a, b in pairs if a == "--ro-bind"]
    assert str(tree) in ro and "/usr" in ro
    assert not any(str(home) in b for b in ro if b != str(tree) and not b.startswith(sys.prefix))
    assert ("--bind", str(tmp_path / "w")) in pairs and ("/out", "--chdir") in pairs
    assert argv[-6:-4] == [str(tree / "scripts" / "userpath_fleet.py"), "--inside"]
    assert argv[-1] == SHA[:9]
    env = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--setenv"}
    assert env["HOME"] == str(home) and set(env) == {
        "HOME",
        "PATH",
        "LANG",
        "TERM",
        "PYTHONDONTWRITEBYTECODE",
    }


def test_a_bind_may_not_bring_the_home_back(tmp_path, monkeypatch):
    fake_home(monkeypatch, "/home/someone")
    assert fl.brings_back(["/mnt/x/tree", "/usr"], "/home/someone") == ""
    assert (
        fl.brings_back(["/home/someone/Agent/tree"], "/home/someone") == ""
    )  # below it: only that path
    assert fl.brings_back(["/"], "/home/someone") == "/home/someone"
    assert fl.brings_back(["/home/someone"], "/home/someone") == "/home/someone"
    assert fl.brings_back(["/home"], "/home/someone") == "/home/someone"
    assert fl.brings_back(["/run"], "/home/x") == "/run"
    assert fl.brings_back(["/tmp"], "/home/x") == "/tmp"
    assert fl.brings_back(["/etc"], "/home/x") == "/etc"


@pytest.mark.parametrize("tree", ["/", "/home", "/home/someone"])
def test_outer_refuses_a_tree_that_brings_the_home_back(tmp_path, monkeypatch, capsys, tree):
    fake_home(monkeypatch, "/home/someone")
    runs = []
    rc = fl.outer(
        tree,
        [],
        str(tmp_path / "up"),
        "",
        lambda n: "/b",
        lambda *a, **k: runs.append(a),
        version_runner(),
    )
    assert rc == 2 and "would bring" in capsys.readouterr().out and not runs
    assert not (tmp_path / "up").exists()


@pytest.mark.parametrize("row", [GOOD, {**BAD, "sent": 2, "why": "the text arrived 2 times"}])
def test_parse_result_accepts(row):
    assert fl.parse_result("noise\n" + json.dumps(row)) == row


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[1]",
        json.dumps({**GOOD, "extra": 1}),
        json.dumps({**GOOD, "result": "MAYBE"}),
        json.dumps({**GOOD, "sent": "1"}),
        json.dumps({**GOOD, "sent": True}),
        json.dumps({**GOOD, "ms": True}),
        json.dumps({**GOOD, "ms": -1}),
        json.dumps({**GOOD, "ms": fl.BOX_S * 1000 + 1}),
        json.dumps({**GOOD, "sent": 0}),  # a PASS needs exactly one send
        json.dumps({**GOOD, "sent": 2}),
        json.dumps({**GOOD, "why": "a PASS has no reason"}),
        json.dumps({**GOOD, "failed": "send"}),
        json.dumps({**GOOD, "result": "FAIL"}),
        json.dumps({**BAD, "failed": "nowhere"}),
        json.dumps({**BAD, "why": 1}),
        json.dumps({**BAD, "why": "line\nbreak"}),
        json.dumps({**BAD, "why": "x" * 201}),
    ],
)
def test_parse_result_refuses(text):
    assert fl.parse_result(text) is None


@pytest.fixture
def box(tmp_path, monkeypatch):
    made = []

    def mk(prefix):
        d = tmp_path / f"{prefix}{len(made)}"
        d.mkdir()
        made.append(d)
        return str(d)

    monkeypatch.setattr(fl.tempfile, "mkdtemp", mk)
    monkeypatch.setattr(fl, "box_argv", lambda *a: ["bwrap-fake", a[3]])
    fake_home(monkeypatch, "/home/someone")
    return made


def run_outer(
    tmp_path, out, owners=("cct-lanes",), prev="", which="/usr/bin/bwrap", trial=False, err=""
):
    sent, kw = [], {}

    def send(argv):
        sent.append(argv[-1])
        return cp()

    def run(argv, **k):
        kw.update(k)
        if isinstance(out, Exception):
            raise out
        return cp(out, 0, err)

    rc = fl.outer(
        "/t",
        owners,
        str(tmp_path / "up"),
        prev,
        lambda n: which,
        run,
        version_runner(),
        trial=trial,
        send=send,
    )
    return rc, sent, kw


def test_not_run_without_bwrap_or_sha(tmp_path, capsys, box):
    rc, sent, _ = run_outer(tmp_path, "", which=None)
    assert rc == 2 and "NOT-RUN cde797bc: no bwrap" in capsys.readouterr().out
    assert not (tmp_path / "up").exists() and not box and sent == []
    rc = fl.outer("/t", [], str(tmp_path / "up"), "", lambda n: "/b", None, lambda argv: cp("junk"))
    assert rc == 2 and "the tree has no sha" in capsys.readouterr().out


def test_pass_removes_its_folder_and_stamps(tmp_path, capsys, box):
    rc, sent, kw = run_outer(tmp_path, json.dumps(GOOD))
    out = capsys.readouterr().out
    assert rc == 0 and sent == [] and not box[0].exists()
    assert kw["stdin"] is subprocess.DEVNULL and kw["timeout"] == fl.BOX_S
    assert out.startswith(
        "USERPATH fleet PASS cde797bc steps=7/7 total=52s sent=1 page=skipped run=fleet-"
    )
    ok, line = core.verify(str(tmp_path / "up"), "fleet", "/t", runner=version_runner())
    assert ok and line == out.strip()


def test_fail_keeps_the_folder_with_stderr_and_tells_the_owner(tmp_path, capsys, box):
    err = "x" * 5000 + "TAIL"
    rc, sent, _ = run_outer(tmp_path, json.dumps(BAD), ("cct-gate", "cct-lanes"), SHA, err=err)
    out = capsys.readouterr().out
    assert rc == 1 and box[0].exists() and sent == ["cct-gate", "cct-lanes"]
    kept = (box[0] / "stderr.txt").read_text()
    assert (
        len(kept) == 4000
        and kept.endswith("TAIL")
        and oct((box[0] / "stderr.txt").stat().st_mode & 0o777) == "0o600"
    )
    assert f"the box folder is kept: {box[0]}" in out and f"DEPLOY_SHA={SHA} bash deploy.sh" in out
    assert "FAIL cde797bc at peek: peek does not show the text run=fleet-" in out
    assert not core.verify(str(tmp_path / "up"), "fleet", "/t", runner=version_runner())[0]


def test_garbage_and_timeout_are_fails(tmp_path, capsys, box):
    rc, _, _ = run_outer(tmp_path, "the box printed a story")
    assert rc == 1 and "at fence: the box gave no result" in capsys.readouterr().out
    rc, _, _ = run_outer(tmp_path, subprocess.TimeoutExpired("x", 1), prev="short")
    out = capsys.readouterr().out
    assert (
        rc == 1
        and "took over" in out
        and "proposed" not in out
        and (box[1] / "stderr.txt").read_text() == ""
    )


def test_try_run_writes_try_and_sends_nothing(tmp_path, capsys, box):
    rc, sent, _ = run_outer(tmp_path, json.dumps(GOOD), trial=True)
    out = capsys.readouterr().out
    assert rc == 0 and " TRY cde797bc " in out and " PASS " not in out and not box[0].exists()
    stamp = json.loads((tmp_path / "up" / "last-fleet.json").read_text())
    assert stamp["result"] == "TRY"
    ok, why = core.verify(str(tmp_path / "up"), "fleet", "/t", runner=version_runner())
    assert not ok and "did not pass" in why
    rc, sent, _ = run_outer(tmp_path, json.dumps(BAD), trial=True, prev=SHA)
    assert rc == 1 and sent == [] and "proposed" not in capsys.readouterr().out


def test_deploy_line_keeps_the_exit_code():
    line = f"false {core.DEPLOY_FAIL}; echo not reached"
    done = subprocess.run(["bash", "-c", line], capture_output=True, text=True, check=False)
    assert done.returncode == 1 and "not reached" not in done.stdout


def test_main(monkeypatch, tmp_path, capsys):
    seen = []
    monkeypatch.setattr(fl, "outer", lambda *a, **k: seen.append((a, k)) or 7)
    args = ["--tree", "x", "--owner", "cct-gate", "--dir", str(tmp_path), "--prev", "p"]
    assert fl.main(args) == 7
    assert seen == [(("x", ["cct-gate"], str(tmp_path), "p"), {"trial": False})]
    assert fl.main([*args, "--try"]) == 7 and seen[-1][1] == {"trial": True}
    monkeypatch.setenv("CCT_USERPATH_DIR", str(tmp_path / "d"))
    assert fl.main(["--tree", "x"]) == 7 and seen[-1][0][2] == str(tmp_path / "d")
    with pytest.raises(SystemExit):
        fl.main(["--tree", "x", "--try"])  # no --dir: a try never writes the real stamp folder
    assert "--try needs --dir" in capsys.readouterr().err
    with pytest.raises(ValueError):
        fl.main(["--tree", "x", "--owner", "some-dev"])
    seen.clear()
    monkeypatch.setattr(fl, "box_main", lambda *a: seen.append(a) or 0)
    fake_home(monkeypatch, "/h")
    assert fl.main(["--tree", "T", "--inside", "--expect", "abc"]) == 0 and seen == [
        ("T", "abc", "/h")
    ]


class Fake:
    """A cct that keeps its state in lists; `broken` names what goes wrong."""

    def __init__(self, broken="", tick=None):
        self.live, self.got, self.broken, self.tick, self.t = [], [], broken, tick or {}, [0.0]

    def clock(self):
        return self.t[0]

    def sleep(self, s):
        self.t[0] += s
        if self.broken == "latebrief" and fl.NAME in self.live and fl.BRIEF not in self.got:
            self.got.append(fl.BRIEF)  # the brief lands a second after the agent is listed

    def cct(self, argv):  # noqa: PLR0911
        self.t[0] += self.tick.get(argv[0], 0)
        b = self.broken
        if b == "timeout" and argv[0] in ("--version", "peek"):
            raise subprocess.TimeoutExpired(argv, 60)
        if b == "oserror" and argv[0] == "kill":
            raise OSError("gone")
        if argv[0] == "--version":
            return cp("cct 1.1.0-dev (cde797bc)\n", 1 if b == "version" else 0)
        if argv[0] == fl.NAME:
            if b not in ("spawn", "nolive"):
                self.live.append(fl.NAME)
                if b not in ("nobrief", "latebrief"):
                    self.got.append(fl.BRIEF)
            return cp("", 1 if b == "spawn" else 0)
        if argv[0] == "ls":
            return cp(
                json.dumps({"live": [{"name": n} for n in self.live]}) if b != "lsjunk" else "junk"
            )
        if argv[:2] == ["send", fl.NAME]:
            if fl.BRIEF not in self.got:  # as cct: text in the input box it cannot prove = parked
                return cp("", 5)
            if b != "lost":
                self.got += [argv[2]] * (2 if b == "twice" else 1)
            return cp("", 1 if b == "sendrc" else 0)
        if argv[0] == "send":
            if b == "changed":
                self.live.append("other")
            return cp(
                "", 0 if b == "norefuse" else 1, "" if b == "noname" else f"no agent {argv[1]}"
            )
        if argv[0] == "peek":  # as cct does since #1773: prose by default, the pane with --full
            pane = "--full" in argv and b != "nopeek"
            return cp(f"> {self.got[-1]}" if pane else "")
        if b != "alive":
            self.live.remove(fl.NAME)
        return cp("", 1 if b == "killrc" else 0)


def run_inside(broken="", tick=None, expect="cde797bc"):
    f = Fake(broken, tick)
    return fl.inside(f.cct, expect, "n0nce", lambda: list(f.got), f.clock, f.sleep), f


def test_inside_pass():
    out, f = run_inside()
    assert (
        out["result"] == "PASS"
        and out["sent"] == 1
        and out["failed"] == ""
        and fl.parse_result(json.dumps(out))
    )
    assert f.live == []


@pytest.mark.parametrize(
    ("broken", "step", "why"),
    [
        ("version", "version", "does not say"),
        ("timeout", "version", "did not answer"),
        ("oserror", "kill", "did not answer"),
        ("spawn", "spawn", "refused"),
        ("nolive", "spawn", "not in cct ls"),
        ("nobrief", "spawn", "brief did not reach"),
        ("sendrc", "send", "not verified"),
        ("lost", "send", "did not reach"),
        ("twice", "send", "arrived 2 times"),
        ("nopeek", "peek", "does not show"),
        ("norefuse", "refuse", "not refused"),
        ("noname", "refuse", "not refused"),
        ("changed", "refuse", "changed the agents"),
        ("alive", "kill", "still live"),
        ("killrc", "kill", "still live"),
    ],
)
def test_inside_fails(broken, step, why):
    out, _ = run_inside(broken)
    assert out["result"] == "FAIL" and out["failed"] == step and why in out["why"], out
    assert fl.parse_result(json.dumps(out)) == out


@pytest.mark.parametrize("step", ["--version", "send", "peek", "kill"])
def test_inside_each_step_has_its_own_limit(step):
    out, _ = run_inside(tick={step: 999})
    want = {"--version": "version", "send": "send", "peek": "peek", "kill": "kill"}[step]
    assert out["failed"] == want and "took over" in out["why"]


def test_a_send_before_the_brief_is_parked_and_the_run_waits_for_it():
    early = Fake("latebrief")
    early.cct([fl.NAME, "--engine", "dummy"])
    assert early.cct(["send", fl.NAME, "hello"]).returncode == 5  # the old order: parked
    out, f = run_inside("latebrief")
    assert out["result"] == "PASS" and out["sent"] == 1, out
    assert f.got[0] == fl.BRIEF and f.t[0] >= 1  # it waited for the brief, then sent once


def test_inside_slow_spawn_refuse_and_a_peek_that_hangs():
    out, _ = run_inside(tick={fl.NAME: 99})
    assert out["failed"] == "spawn" and "took over" in out["why"]
    out, _ = run_inside("timeout")  # the version call hangs first
    assert out["failed"] == "version"


def test_inside_version_edge_cases():
    assert run_inside(expect="")[0]["failed"] == "version"
    assert run_inside(expect="deadbeef")[0]["failed"] == "version"


def test_live_survives_junk_and_hangs():
    assert fl._live(lambda argv: cp("junk")) == []
    assert fl._live(lambda argv: cp(json.dumps({"live": [{"x": 1}]}))) == []

    def hang(argv):
        raise subprocess.TimeoutExpired(argv, 1)

    assert fl._live(hang) == []


def make_engine_free_path(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    return str(bin_)


def test_fence(tmp_path):
    home, out, homes, run_user = (
        tmp_path / "h" / "me",
        tmp_path / "out",
        tmp_path / "homes",
        tmp_path / "ru",
    )
    out.mkdir()
    homes.mkdir()
    path = make_engine_free_path(tmp_path)

    def ask(pids=("1",), p=path):
        return fl.fence(str(home), pids, p, str(out), str(homes), str(run_user))

    assert ask() == ""
    (homes / "me").mkdir()  # our own home may be there: the binds make its parents
    assert ask() == ""
    (homes / "other").mkdir()
    assert "another home" in ask()
    (homes / "other").rmdir()
    run_user.mkdir()
    assert "runtime folder" in ask()
    run_user.rmdir()
    assert "other processes" in ask(pids=tuple(str(i) for i in range(fl.MAX_PIDS + 1)))
    claude = tmp_path / "bin" / "claude"
    claude.write_text("#!/bin/sh\n")
    os.chmod(claude, 0o755)
    assert "real engine" in ask()
    claude.unlink()
    out.rmdir()
    assert "no /out" in ask()
    out.mkdir()
    (home / ".cct").mkdir(parents=True)
    assert "real home" in ask()
    assert (
        fl.fence(str(home), ["1"], path, str(out), str(tmp_path / "nohomes"), str(run_user)) != ""
    )


def test_fence_without_a_homes_folder(tmp_path):
    (tmp_path / "out").mkdir()
    assert (
        fl.fence(
            str(tmp_path / "me"),
            ["1"],
            str(tmp_path),
            str(tmp_path / "out"),
            str(tmp_path / "none"),
            "/nonexistent-ru",
        )
        == ""
    )


def box_dirs(tmp_path, monkeypatch):
    home, out = tmp_path / "homes" / "me", tmp_path / "out"
    out.mkdir()
    (tmp_path / "homes").mkdir()
    monkeypatch.setenv("PATH", make_engine_free_path(tmp_path))
    return home, out


def test_box_main_outside_the_box_writes_nothing(tmp_path, monkeypatch, capsys):
    """Run by hand in a shell: the real config stays as it is, no cct is called."""
    home, out = box_dirs(tmp_path, monkeypatch)
    (home / ".cct").mkdir(parents=True)
    cfg = home / ".cct" / "config"
    cfg.write_text('CCT_HUMAN="real"\nKEEP=1\n')
    calls = []
    rc = fl.box_main(
        "/t",
        "abc",
        str(home),
        str(out),
        str(tmp_path / "homes"),
        "/nonexistent-ru",
        ["1"],
        lambda *a, **k: calls.append(a),
    )
    row = json.loads(capsys.readouterr().out)
    assert (
        rc == 0
        and row["failed"] == "fence"
        and "real home" in row["why"]
        and fl.parse_result(json.dumps(row))
    )
    assert (
        cfg.read_text() == 'CCT_HUMAN="real"\nKEEP=1\n'
        and calls == []
        and list(out.iterdir()) == []
    )
    # and with the real /proc of this test host there are many processes: the fence says so
    (home / ".cct" / "config").unlink()
    (home / ".cct").rmdir()
    assert (
        fl.box_main(
            "/t",
            "abc",
            str(home),
            str(out),
            str(tmp_path / "homes"),
            "/nonexistent-ru",
            None,
            lambda *a, **k: calls.append(a),
        )
        == 0
    )
    assert (
        "other processes" in json.loads(capsys.readouterr().out)["why"]
        and calls == []
        and not (home / ".cct").exists()
    )


def test_box_main_in_the_box(tmp_path, monkeypatch, capsys):
    home, out = box_dirs(tmp_path, monkeypatch)
    f, envs, cwds = Fake(), [], []

    def run(argv, **kw):
        envs.append(kw["env"])
        cwds.append(kw["cwd"])
        assert argv[0] == "/t/bin/cct" and kw["timeout"] == fl.CCT_S and kw["errors"] == "replace"
        d = pathlib.Path(kw["env"]["DUMMY_STATE_DIR"])
        said = {fl.NAME: fl.BRIEF, "send": argv[-1]}.get(argv[1]) if argv[-1:] != ["x"] else None
        if said and (argv[1] == fl.NAME or argv[2] == fl.NAME):  # the brief at spawn, then the send
            with open(d / "received-x.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"text": said}) + "\n\n")
        if argv[1] == "kill" and not f.live:
            raise subprocess.TimeoutExpired(
                argv, 60
            )  # the clean-up kill after a kill: noted, not fatal
        return f.cct(argv[1:])

    rc = fl.box_main(
        "/t",
        "cde797bc",
        str(home),
        str(out),
        str(tmp_path / "homes"),
        "/nonexistent-ru",
        ["1"],
        run,
    )
    row = json.loads(capsys.readouterr().out)
    assert rc == 0 and row["result"] == "PASS" and fl.parse_result(json.dumps(row))
    cfg = home / ".cct" / "config"
    assert cfg.read_text() == 'CCT_HUMAN="sam"\n' and oct(cfg.stat().st_mode & 0o777) == "0o600"
    env = envs[0]
    assert all(
        v.startswith(str(out))
        for k, v in env.items()
        if k in ("CCT_DIR", "CCT_ROOT", "DUMMY_STATE_DIR", "TMUX_TMPDIR")
    )
    dummy = "/t/test/dummy-engine/dummy-engine"
    assert {env[f"CCT_ENGINE_CMD_{e}"] for e in ("CLAUDE", "CODEX", "OPENCODE", "DUMMY")} == {dummy}
    assert set(cwds) == {"/tmp"} and not any(
        k.startswith(("ANTHROPIC", "OPENAI", "GH_")) for k in env
    )
    # a second run in the same box would find the config: the fence says so first
    assert (
        fl.box_main(
            "/t", "x", str(home), str(out), str(tmp_path / "homes"), "/nonexistent-ru", ["1"], run
        )
        == 0
    )
    assert "real home" in json.loads(capsys.readouterr().out)["why"]


def test_stray_bytes_in_the_box_output_are_a_fail_and_a_fail_stamp(
    tmp_path, capsys, box, monkeypatch
):
    up = tmp_path / "up"
    core.write_run(
        str(up), "fleet", "smoke", SHA, "PASS", core.pass_line("fleet", SHA, "", "@"), now=1.0
    )
    code = (
        "import sys;sys.stdout.buffer.write(b'\\xff\\xfe junk\\n');"
        "sys.stderr.buffer.write(b'bad \\xff byte')"
    )
    monkeypatch.setattr(fl, "box_argv", lambda *a: [sys.executable, "-I", "-c", code])
    rc = fl.outer(
        "/t",
        ["cct-lanes"],
        str(up),
        "",
        lambda n: "/b",
        runner=version_runner(),
        send=lambda argv: cp(),
    )
    assert rc == 1 and "at fence: the box gave no result" in capsys.readouterr().out
    assert json.loads((up / "last-fleet.json").read_text())["result"] == "FAIL"
    assert not core.verify(str(up), "fleet", "/t", runner=version_runner(), now=time_now())[0]
    assert "bad \ufffd byte" in (box[0] / "stderr.txt").read_text()


def time_now():
    return core.time.time()


@pytest.mark.parametrize(
    ("raw", "want"), [(b"hang \xff here", "hang \ufffd here"), (None, ""), ("text", "text")]
)
def test_a_hang_keeps_its_stderr(tmp_path, capsys, box, raw, want):
    exc = subprocess.TimeoutExpired("x", 1, stderr=raw)
    rc, _, _ = run_outer(tmp_path, exc)
    assert rc == 1 and (box[0] / "stderr.txt").read_text() == want


def test_engine_masks(tmp_path):
    usr, outside = tmp_path / "usr", tmp_path / "elsewhere"
    (usr / "bin").mkdir(parents=True)
    (usr / "lib").mkdir()
    outside.mkdir()
    (usr / "lib" / "claude.exe").write_text("x")
    (outside / "codex").write_text("x")
    (usr / "bin" / "opencode").write_text("x")
    os.symlink(
        "../lib/claude.exe", usr / "bin" / "claude"
    )  # a link into /usr: the real file is masked
    os.symlink(outside / "codex", usr / "bin" / "codex")  # a link out of /usr: nothing to mask
    got = fl.engine_masks(fl.ENGINES, str(usr / "bin"), str(usr))
    assert got == [str(usr / "lib" / "claude.exe"), str(usr / "bin" / "opencode")]
    assert fl.engine_masks(("claude", "claude"), str(usr / "bin"), str(usr)) == got[:1]  # once
    assert fl.engine_masks(("nothing",), str(usr / "bin"), str(usr)) == []
    assert fl.engine_masks(fl.ENGINES, str(tmp_path / "nobin"), str(usr)) == []


def test_masks_stand_last_and_no_usr_bind_follows(tmp_path, monkeypatch):
    fake_home(monkeypatch, tmp_path / "h")
    monkeypatch.setattr(fl, "engine_masks", lambda: ["/usr/lib/x/claude.exe"])
    monkeypatch.setattr(fl.sys, "base_prefix", "/usr")
    argv = fl.box_argv(
        "/usr/bin/bwrap", str(tmp_path / "t"), "/usr/bin/python3.10", str(tmp_path), "abc"
    )
    binds = [(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == "--ro-bind"]
    mask = binds.index(("/dev/null", "/usr/lib/x/claude.exe"))
    assert binds[mask] == binds[-1]  # the last ro-bind of all
    assert [b for b in binds if b[1] in ("/usr", "/usr/lib", "/usr/lib/x")] == [("/usr", "/usr")]
    assert not any(b[1].startswith("/usr/bin/python") for b in binds)
    assert argv.index("--bind") > argv.index("/dev/null")


def test_bind_paths_leave_usr_to_its_own_bind(tmp_path, monkeypatch):
    monkeypatch.setattr(fl.sys, "base_prefix", "/usr")
    monkeypatch.setattr(fl.sys, "prefix", str(tmp_path / "venv"))
    got = fl.bind_paths(str(tmp_path / "tree"), "/usr/bin/python3.10")
    assert got == sorted(os.path.realpath(p) for p in (tmp_path / "tree", tmp_path / "venv"))


def test_the_peek_it_runs_asks_the_real_cct_for_the_pane(tmp_path, monkeypatch):
    """The words go through cct's own peek parser: since #1773 a bare peek is the prose view."""
    from cct import callview, cli, peek
    from cct.config import Config

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_DIR": str(tmp_path / "cct")})
    seen = {}
    monkeypatch.setattr(callview, "on_call", lambda _cfg: False)
    monkeypatch.setattr(cli, "_relay", lambda _cfg, name, *_a: (None, name))
    monkeypatch.setattr(peek, "peek", lambda _cfg, _w, name, **kw: seen.update(kw, name=name) or 0)
    assert cli._dispatch(cfg, list(fl.PEEK)) == 0
    assert seen["name"] == fl.NAME and seen["full"] is True
