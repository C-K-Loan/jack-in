"""codex spawn: the update dialog is skipped by label, an unsupported model fails the spawn.

Fakes only: the dialog is the real capture, the error row is synthetic (test/fixtures).
"""

import json
import os
import pathlib
import re
import sys
import types

import pytest
from conftest import wait_for

from cct import codexstart, enginecheck, engines, lifecycle, mapping, monitor, peek
from cct.resolve import World

ROOT = pathlib.Path(__file__).parents[1]
UP = "\u203a"


def _fx(*parts):
    body = ROOT.joinpath(*parts).read_text()
    return "".join(ln for ln in body.splitlines(keepends=True) if not ln.startswith("# "))


DIALOG = _fx("dash", "tests", "fixtures", "codex-update-dialog.txt")
ERROR = _fx("test", "fixtures", "codex-unsupported-model.txt")
IDLE = f"{UP} Ask Codex to do anything\n  gpt-5.5 medium \u00b7 ~/p\n  ? for shortcuts\n"
LABELS = ["Update now (runs `npm install -g @openai/codex`)", "Skip", "Skip until next version"]


def dialog(sel=0, labels=LABELS):
    rows = [f"{UP if i == sel else ' '} {i + 1}. {lb}" for i, lb in enumerate(labels)]
    return "\n".join(["  \u2728 Update available! 1 -> 2", *rows, "  Press enter to continue"])


class Tmux:
    """A scripted codex pane: arrows move the highlight, Enter leaves the dialog."""

    def __init__(self, sel=0, labels=LABELS, *, moves=True, leaves=True, keys_ok=True):
        self.sel, self.labels, self.keys = sel, list(labels), []
        self.moves, self.leaves, self.keys_ok = moves, leaves, keys_ok
        self.pane = None
        self.human = False
        self.alive = True

    def capture_pane(self, name, scrollback=None):
        return self.pane if self.pane is not None else dialog(self.sel, self.labels)

    def send_key(self, name, key):
        self.keys.append(key)
        if self.moves:
            self.sel += 1 if key == "Down" else -1
        return self.keys_ok

    def send_enter(self, name):
        self.keys.append("Enter")
        if self.leaves:
            self.pane = IDLE
        return True

    def has_session(self, name):
        return self.alive

    def has_human_client(self, name):
        return self.human


def _world(tmux, m=None):
    return types.SimpleNamespace(tmux=tmux, mapping=lambda name: dict(m or {"cct_uuid": "I"}))


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(codexstart.time, "monotonic", lambda: clock[0])

    def sleep(s):
        clock[0] += s

    monkeypatch.setattr(codexstart.time, "sleep", sleep)


def _skip(t, ours=lambda: True):
    return codexstart.skip_update_dialog(_world(t), "a", ours)


@pytest.mark.parametrize(
    ("sel", "labels", "keys"),
    [
        (0, LABELS, ["Down", "Enter"]),
        (2, LABELS, ["Up", "Enter"]),
        (0, [LABELS[0], LABELS[2], LABELS[1]], ["Down", "Down", "Enter"]),  # by label
    ],
)
def test_skip_is_chosen_by_label(sel, labels, keys):
    t = Tmux(sel, labels)
    assert _skip(t) == ""
    assert t.keys == keys


def test_the_real_capture_parses():
    d = codexstart.parse_update_dialog(DIALOG)
    assert (d.selected, d.skip) == (0, 1)


@pytest.mark.parametrize(
    "pane",
    [
        "",
        IDLE,
        DIALOG + IDLE,  # quoted above the composer: history, not the live dialog
        "  Hooks need review\n  Press enter to continue\n",
    ],
)
def test_anything_else_is_not_the_dialog(pane):
    t = Tmux()
    t.pane = pane
    assert _skip(t) is None
    assert t.keys == []


@pytest.mark.parametrize(
    "t",
    [
        Tmux(labels=["Update now", "Later", "Skip until next version"]),
        Tmux(labels=["Update now", "Skip until next version"]),
        Tmux(sel=9),  # nothing highlighted
    ],
)
def test_an_uncertain_skip_presses_nothing_and_names_the_dialog(t):
    why = _skip(t)
    assert "Update available" in why and "nothing was pressed" in why
    assert t.keys == []


def test_a_dialog_that_vanishes_while_being_judged_presses_nothing():
    t = Tmux(sel=9)
    seen = iter([dialog(9)])
    t.capture_pane = lambda name: next(seen, IDLE)
    assert "nothing was pressed" in _skip(t)
    assert t.keys == []


@pytest.mark.parametrize("t", [Tmux(moves=False), Tmux(keys_ok=False)])
def test_a_selection_that_does_not_move_never_gets_enter(t):
    assert "Enter was not pressed" in _skip(t)
    assert "Enter" not in t.keys


def test_a_dialog_that_stays_after_enter_is_a_failure():
    assert "still up" in _skip(Tmux(leaves=False))


@pytest.mark.parametrize(("allowed", "keys"), [(0, []), (1, []), (2, ["Down"])])
def test_every_key_needs_the_pane_to_still_be_ours(allowed, keys):
    t = Tmux()
    answers = iter([True] * allowed)
    assert _skip(t, lambda: next(answers, False)) is None
    assert t.keys == keys


# ── the error row ───────────────────────────────────────────────────────────
def test_the_error_row_is_found_wrapped():
    assert "gpt-example" in codexstart.model_error(ERROR)
    narrow = "\u25a0 The 'x' model is not sup\n  ported here\n" + IDLE
    assert codexstart.model_error(narrow)


@pytest.mark.parametrize(
    "pane",
    [
        IDLE,
        "\u2022 the log says: The 'x' model is not supported\n" + IDLE,
        "  \u25a0 The 'x' model is not supported\n" + IDLE,
        "\u25a0 stream disconnected\n" + IDLE,
        f"\u25a0 The 'x' model is not supported\n\u2022 Model changed\n{IDLE}",
        f"\u25a0 The 'x' model is not supported\n{UP} again\n{IDLE}",
    ],
)
def test_prose_history_and_other_errors_do_not_match(pane):
    assert codexstart.model_error(pane) == ""


def test_classifier_reads_the_error_as_blocked():
    tail = "\n".join([ln for ln in ERROR.splitlines() if ln.strip()][-6:])
    assert engines.classify("codex", tail) == "blocked"
    assert engines.classify("claude", tail) != "blocked"
    assert peek.pane_state("codex", ERROR) == "blocked"
    tall = "\u25a0 The 'x' model is not supported\n" + "  more\n" * 8 + IDLE
    assert peek.pane_state("codex", tall) == "blocked"


@pytest.mark.parametrize(
    ("pane", "want"),
    [
        (ERROR, True),
        (f"{UP} hi\n\u2022 Hello\n{IDLE}", False),
        (f"{UP} hi\n\u2022 Working (1s \u2022 esc to interrupt)\n{IDLE}", False),  # times out
        (IDLE, False),
    ],
)
def test_watch_first_turn(iso, pane, want):
    t = Tmux()
    t.pane = pane
    assert bool(codexstart.watch_first_turn(iso.cfg, _world(t), "a")) is want


def test_watch_stops_when_the_session_is_gone(iso):
    t = Tmux()
    t.alive = False
    assert codexstart.watch_first_turn(iso.cfg, _world(t), "a") == ""


def test_the_message_names_model_source_and_fix():
    own = codexstart.describe("a", codexstart.model_error(ERROR), "")
    assert "'gpt-example'" in own and "config default" in own and "-m <a supported" in own
    given = codexstart.describe("a", "no quoted name", "gpt-x")
    assert "'gpt-x'" in given and "cct -m" in given
    assert "(not named)" in codexstart.describe("a", "no quoted name", "")


class Titler:
    def __init__(self, polls):
        self.polls = list(polls)

    def poll(self):
        return self.polls.pop(0) if self.polls else None


def test_verdict_round_trip(iso, capsys):
    assert codexstart.await_verdict(iso.cfg, "a", None) == ""
    assert codexstart.await_verdict(iso.cfg, "a", Titler([None, 0])) == ""
    codexstart.report_model_error(iso.cfg, "a", codexstart.model_error(ERROR), "")
    assert "gpt-example" in codexstart.await_verdict(iso.cfg, "a", Titler([]))
    codexstart.clear_verdict(iso.cfg, "a")
    codexstart.clear_verdict(iso.cfg, "a")
    assert codexstart.await_verdict(iso.cfg, "a", Titler([0])) == ""
    assert codexstart.await_verdict(iso.cfg, "a", Titler([])) == ""  # the bound
    assert "not judged in time" in capsys.readouterr().err


def test_a_reader_never_sees_a_partial_verdict(iso, monkeypatch):
    """The waiter stops as soon as the path exists, so it may only ever appear complete."""
    path = pathlib.Path(codexstart._verdict_path(iso.cfg, "a"))
    real, seen = os.replace, []

    def replace(src, dst):
        # everything is written under another name; the reader's path is still absent
        seen.append((str(dst), path.exists(), json.loads(pathlib.Path(src).read_text())))
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    codexstart.report(iso.cfg, "a", "boom")
    assert seen == [(str(path), False, {"error": "boom"})]
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_ls_errors_only_codex_and_survives_an_unreadable_pane():
    t = Tmux()
    t.pane = ERROR
    live = [("a", {"engine": "codex"}, 0.0), ("b", {"engine": "claude"}, 0.0)]
    assert list(codexstart.ls_errors(_world(t), live)) == ["a"]
    t.pane = IDLE
    assert codexstart.ls_errors(_world(t), live) == {}
    assert codexstart.ls_errors(types.SimpleNamespace(tmux=object()), live) == {}


# ── the titler ──────────────────────────────────────────────────────────────
M = {"engine": "codex", "cct_uuid": "I", "model": "", "cwd": "/tmp"}


def _titler(iso, monkeypatch, tmux, brief="do the thing", **kw):
    sent = []
    monkeypatch.setattr(lifecycle, "_capture_codex_id", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_drain_inbox", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_replay_outbox", lambda *a: None)
    monkeypatch.setattr(lifecycle, "_deliver_brief", lambda *a, **_k: sent.append(a[4]) or 0)
    monkeypatch.setattr(lifecycle.time, "sleep", codexstart.time.sleep)
    monkeypatch.setattr(lifecycle.time, "monotonic", codexstart.time.monotonic)
    monkeypatch.setattr(
        "cct.rename._pane_takes_keys", lambda w, e, n: w.tmux.capture_pane(n) != dialog(w.tmux.sel)
    )
    if brief:
        path = pathlib.Path(lifecycle.brief_path_for(iso.cfg, "I"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(brief)
    assert lifecycle.rename_when_ready(iso.cfg, _world(tmux, M), "a", **kw) == 0
    return sent


def _verdict(iso):
    path = pathlib.Path(codexstart._verdict_path(iso.cfg, "a"))
    return json.loads(path.read_text())["error"] if path.exists() else ""


def test_titler_skips_then_types_the_brief(iso, monkeypatch):
    t = Tmux()
    assert _titler(iso, monkeypatch, t, new_engine=True) == ["do the thing"]
    assert t.keys == ["Down", "Enter"] and _verdict(iso) == ""


def test_titler_never_touches_a_running_agent(iso, monkeypatch):
    t = Tmux()
    assert _titler(iso, monkeypatch, t) == []
    assert t.keys == []


def test_titler_leaves_the_dialog_to_an_attached_human(iso, monkeypatch, capsys):
    t = Tmux()
    t.human = True
    assert _titler(iso, monkeypatch, t, new_engine=True) == []
    assert t.keys == [] and "human is attached" in capsys.readouterr().err


def test_titler_fails_loudly_on_an_unknown_dialog(iso, monkeypatch):
    t = Tmux(labels=["Update now", "Later", "Never"])
    assert _titler(iso, monkeypatch, t, brief="", new_engine=True) == []
    assert t.keys == [] and "did not start" in _verdict(iso)


def test_titler_keeps_the_brief_when_the_name_changed_hands(iso, monkeypatch):
    t = Tmux()
    t.pane = IDLE
    ids = iter(["I"])
    world = types.SimpleNamespace(tmux=t, mapping=lambda n: {**M, "cct_uuid": next(ids, "J")})
    monkeypatch.setattr(sys.modules[__name__], "_world", lambda *a: world)
    assert _titler(iso, monkeypatch, t) == []
    assert pathlib.Path(lifecycle.brief_path_for(iso.cfg, "I")).exists()


def test_a_healthy_pane_and_another_engine_keep_their_state(iso, monkeypatch):
    assert peek.pane_state("codex", IDLE) == "idle"
    assert peek.pane_state("claude", ERROR) != "blocked"
    monkeypatch.setattr(mapping, "load_listing", lambda c, n: {"engine": "codex"})
    t = types.SimpleNamespace(
        frame=None,
        pane_dead=lambda n: False,
        capture_pane=lambda n, scrollback=None: IDLE,
        capture_pane_esc=lambda n: IDLE,
        cursor=lambda n: None,
        display=lambda n, f: "",
    )
    assert monitor.classify(iso.cfg, types.SimpleNamespace(tmux=t), "a") == "idle"


def test_dialog_only_titler_leaves_any_brief_alone(iso, monkeypatch):
    t = Tmux()
    assert _titler(iso, monkeypatch, t, dialog_only=True) == []
    assert t.keys == ["Down", "Enter"]
    assert pathlib.Path(lifecycle.brief_path_for(iso.cfg, "I")).exists()


def test_titler_reports_the_first_turn_error(iso, monkeypatch):
    t = Tmux()
    t.pane = IDLE
    monkeypatch.setattr(codexstart, "watch_first_turn", lambda *a: codexstart.model_error(ERROR))
    assert _titler(iso, monkeypatch, t) == ["do the thing"]
    assert "gpt-example" in _verdict(iso)


@pytest.mark.parametrize(
    ("eng", "kwargs", "flag"),
    [
        ("codex", {"new_engine": True}, "--dialog-only"),
        ("codex", {"new_engine": True, "brief": "x"}, "--new-engine"),
        ("codex", {"new_engine": False}, None),
        ("claude", {"new_engine": True, "brief": "x"}, ""),
    ],
)
def test_the_spawn_tells_the_titler_what_it_may_do(iso, monkeypatch, eng, kwargs, flag):
    seen = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: seen.append(argv) or "P")
    sa = types.SimpleNamespace(brief=kwargs.get("brief", ""))
    lifecycle._spawn_titler(
        iso.cfg, "a", False, "none", engines.ENGINES[eng], sa, new_engine=kwargs["new_engine"]
    )
    assert lifecycle.titler_of("a") == (None if flag is None else "P")
    if flag is not None:
        flags = [a for a in seen[0] if a in ("--dialog-only", "--new-engine")]
        assert flags == ([flag] if flag else [])


# ── the commands ────────────────────────────────────────────────────────────
def test_a_detached_spawn_of_another_engine_says_up_at_once(iso, monkeypatch, capsys):
    from cct import cli

    monkeypatch.setattr(lifecycle, "_TITLERS", {})
    sa = types.SimpleNamespace(brief="x")
    world = types.SimpleNamespace(mapping=lambda n: {"engine": "claude"})
    assert cli._spawned_detached(iso.cfg, world, sa, "a") == 0
    world = types.SimpleNamespace(mapping=lambda n: {"engine": "codex"})
    assert cli._spawned_detached(iso.cfg, world, sa, "a") == 0  # no titler, no verdict
    assert capsys.readouterr().err.count("up (detached)") == 2


def test_a_detached_codex_spawn_fails_and_ls_and_peek_say_why(iso, tmp_path):
    """The stub paints an idle composer, takes the brief, then shows codex's error."""
    name = iso.name("cxm")
    idle, shown = tmp_path / "idle.txt", tmp_path / "error.txt"
    idle.write_text(IDLE)
    shown.write_text(ERROR.replace("fix the parser", "say hi"))
    stub = tmp_path / "codex-stub"
    stub.write_text(
        f"#!/bin/sh\nstty -echo\ncat {idle}\nread x\nclear\ncat {shown}\nexec sleep 600\n"
    )
    stub.chmod(0o755)
    env = {"CCT_ENGINE_CMD_CODEX": str(stub), "CCT_SEND_VERIFY_TIMEOUT": "3"}
    args = (name, "--new", "--detach", "--engine", "codex", "--brief", "say hi")
    r = iso.run(*args, env=env, check=None, timeout=90)
    assert r.returncode == 3, r.stderr
    assert re.search(r"spawn FAILED .*'gpt-example'.*config default", r.stderr)
    assert f"# error {name}:" in iso.run("ls", env=env, check=0).stdout
    assert "engine_error" in iso.run("ls", "--json", env=env, check=0).stdout
    assert "model not supported" in iso.run("peek", name, env=env, check=0).stdout
    assert "engine_error" in iso.run("peek", name, "--json", env=env, check=0).stdout
    assert monitor.classify(iso.cfg, World(iso.cfg), name) == "blocked"
    healthy = iso.name("cxh")
    iso.run(healthy, "--new", "--detach", check=0)
    assert "model not supported" not in iso.run("peek", healthy, check=0).stdout


# ── --effort without the deprecated `-c` (codex 0.179) ─────────────────────
EFF = ["codex", "-c", "model_reasoning_effort=high", "resume", "sid"]


def _home_cfg(tmp_path):
    (tmp_path / ".codex").mkdir()
    return types.SimpleNamespace(home=str(tmp_path))


def _version(monkeypatch, line):
    monkeypatch.setattr(enginecheck, "version_line", lambda argv0: line)


def test_effort_becomes_a_profile_file_in_the_engine_home(monkeypatch, tmp_path):
    _version(monkeypatch, "codex-cli 0.179.0")
    cfg = _home_cfg(tmp_path)
    want = ["codex", "--no-daemon", "-p", "cct-effort-high", "resume", "sid"]
    assert codexstart.effort_profile(cfg, EFF, {}) == want
    profile = tmp_path / ".codex" / "cct-effort-high.config.toml"
    assert 'model_reasoning_effort = "high"' in profile.read_text()
    before = profile.stat().st_mtime_ns
    assert codexstart.effort_profile(cfg, EFF, {}) == want  # same content: not rewritten
    assert profile.stat().st_mtime_ns == before
    profile.write_text("stale\n")
    codexstart.effort_profile(cfg, EFF, {})
    assert 'model_reasoning_effort = "high"' in profile.read_text()


def test_the_profile_goes_to_the_account_home_and_one_no_daemon_is_enough(monkeypatch, tmp_path):
    _version(monkeypatch, "codex-cli 1.0.0")
    other = tmp_path / "codex-b"
    other.mkdir()
    argv = ["codex", "--no-daemon", "-c", "model_reasoning_effort=low"]
    got = codexstart.effort_profile(
        types.SimpleNamespace(home=str(tmp_path)), argv, {"CODEX_HOME": str(other)}
    )
    assert got == ["codex", "--no-daemon", "-p", "cct-effort-low"]
    assert (other / "cct-effort-low.config.toml").is_file()


@pytest.mark.parametrize(
    ("argv", "version"),
    [
        (["codex", "-m", "x"], "codex-cli 0.179.0"),  # no effort asked
        (["env", "codex", "-c", "model_reasoning_effort=high"], "codex-cli 0.179.0"),  # own command
        (EFF, "codex-cli 0.163.0"),  # older codex: no warning there, `-c` stays
        (EFF, ""),  # version unreadable
    ],
)
def test_effort_keeps_the_override_flag(monkeypatch, tmp_path, argv, version):
    _version(monkeypatch, version)
    cfg = _home_cfg(tmp_path)
    assert codexstart.effort_profile(cfg, argv, {}) is argv
    assert codexstart.effort_profile(cfg, EFF, {}, contained=True) is EFF  # a box's own home
    assert not list((tmp_path / ".codex").iterdir())


def test_a_home_that_cannot_take_the_profile_keeps_the_override_flag(monkeypatch, tmp_path):
    # codex ignores a missing profile without a word: the effort would be silently lost
    _version(monkeypatch, "codex-cli 0.179.0")
    assert codexstart.effort_profile(types.SimpleNamespace(home=str(tmp_path)), EFF, {}) is EFF


# ── a sandboxed spawn with a fake `codex` first on PATH ────────────────────
def _fake_codex(iso, tmp_path, body):
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir()
    fake.write_text(
        '#!/bin/sh\n[ "$1" = --version ] && { echo codex-cli 0.179.0; exit 0; }\n' + body
    )
    fake.chmod(0o755)
    os.makedirs(os.path.join(iso.env["HOME"], ".codex"), exist_ok=True)
    return {"PATH": f"{fake.parent}:{iso.env['PATH']}"}


def test_a_codex_spawn_with_effort_launches_the_profile(iso, tmp_path):
    out = tmp_path / "argv"
    env = _fake_codex(iso, tmp_path, f'echo "$@" > {out}\nexec sleep 30\n')
    name = iso.name("eff")
    iso.run(name, "--engine", "codex", "--effort", "high", "--detach", env=env, check=0)
    argv = wait_for(lambda: out.exists() and out.read_text(), desc="the fake codex's argv")
    assert "-p cct-effort-high" in argv and "model_reasoning_effort" not in argv


@pytest.mark.parametrize("engine_bound", ["0", "8"])
def test_a_launch_that_dies_says_why_in_the_terminal(iso, tmp_path, engine_bound):
    said = 'Error: approval_policy = "untrusted" is no longer supported; remove this setting'
    token = "sk-" + "x" * 24  # token-shaped, built here so the privacy gate sees no token
    env = _fake_codex(
        iso,
        tmp_path,
        f"echo '{said}'\necho 'key {token}'\nsleep 1\nexit 3\n",
    )
    env |= {"CCT_TEST_REVIVE_CONFIRM_S": "4", "CCT_TEST_REVIVE_ENGINE_CONFIRM_S": engine_bound}
    name = iso.name(f"why{engine_bound}")
    r = iso.run(name, "--engine", "codex", "--pty", "--detach", env=env, timeout=90)
    assert r.returncode != 0, r.stdout + r.stderr
    assert said in r.stderr and "exited code=3" in r.stderr, r.stderr
    assert "[redacted]" in r.stderr and token not in r.stderr


def test_a_pty_dir_too_deep_for_a_socket_is_refused_before_anything_starts(iso, tmp_path):
    name = iso.name("deep")
    deep = str(tmp_path / ("d" * 120))
    r = iso.run(name, "--engine", "codex", "--pty", "--detach", env={"CCT_PTY_DIR": deep})
    assert r.returncode != 0
    assert "socket path too long" in r.stderr and "CCT_PTY_DIR" in r.stderr, r.stderr
    assert not os.path.exists(iso.mapping_path(name)) and name not in iso.live_sessions()
