"""Unit tests for the helpers `prepare_session`, `_launch_prepared` and `kill` split into (#26 B).

Pure units: every collaborator is a fake, nothing spawns. The refactor is behaviour-identical, so
each test pins the rung order the inlined code had.
"""

from __future__ import annotations

import json
import os
import types

import pytest

from cct import lifecycle
from cct.errors import CctError
from cct.resolve import SpawnArgs

NS = types.SimpleNamespace


def _res(mode="fresh", name="a", uuid="", cwd="/w", explicit_project=""):
    return NS(mode=mode, name=name, uuid=uuid, cwd=cwd, explicit_project=explicit_project)


def _cfg(**kw):
    base = {"account_default": "", "mcp_default": False, "pty_default": False, "cct_dir": "/x"}
    return NS(**{**base, **kw})


# ── bus-row helpers ────────────────────────────────────────────────────────
def test_log_resume_fallback_writes_one_high_row(monkeypatch):
    rows = []
    monkeypatch.setattr(lifecycle, "log_message", lambda *a, **k: rows.append(a))
    monkeypatch.setattr(lifecycle.orgs, "project_of_cwd", lambda cfg, cwd: "proj:" + cwd)
    lifecycle._log_resume_fallback("CFG", "n", _res(cwd="/c"), "why")
    assert rows == [("CFG", "cct", "n", "proj:/c", "high", "resume_fallback", "why")]


@pytest.mark.parametrize(
    ("m", "project"),
    [({"project": "p", "cwd": "/c"}, "p"), ({"cwd": "/c"}, "from-cwd")],
)
def test_log_killed_prefers_the_recorded_project(monkeypatch, m, project):
    rows = []
    monkeypatch.setattr(lifecycle, "log_message", lambda *a, **k: rows.append(a))
    monkeypatch.setattr(lifecycle.orgs, "project_of_cwd", lambda cfg, cwd: "from-cwd")
    lifecycle._log_killed("CFG", "n", m)
    assert rows == [
        ("CFG", "cct", "n", project, "normal", "kill", "session killed (mapping kept, resumable)")
    ]


# ── fleet / account ────────────────────────────────────────────────────────
def _fleet_fakes(monkeypatch, *, enabled=False):
    monkeypatch.setattr(lifecycle, "_spawner_fleet", lambda cfg, world: "spawner")
    monkeypatch.setattr(lifecycle, "_proven_fleet", lambda cfg: "proven")
    monkeypatch.setattr(lifecycle, "_apply_role", lambda *a: None)
    monkeypatch.setattr(lifecycle.fleetreq, "enabled", lambda cfg: enabled)
    monkeypatch.setattr(lifecycle.fleetreq, "bench_fleet", lambda cfg, f: "bench-of-" + f)
    monkeypatch.setattr(lifecycle.fleetreq, "settle", lambda cfg, n, f, cwd: "settled-" + f)
    # the membership check needs a real config; these rung tests fake everything else, so they
    # record what it was asked instead (a missing config stays an error in the code itself)
    from cct import membership

    checks: list[tuple[str, str]] = []

    def check_agent(cfg, cmd, name, old, new):
        checks.append((old, new))

    monkeypatch.setattr(membership, "check_agent", check_agent)
    return checks


def test_resolve_fleet_ladder_flag_then_history_then_spawner(monkeypatch):
    checks = _fleet_fakes(monkeypatch)
    f = lifecycle._resolve_fleet
    assert f(None, None, _res(), SpawnArgs(fleet="flag"), {"fleet": "old"}, "/w") == "flag"
    assert f(None, None, _res(), SpawnArgs(), {"fleet": "old"}, "/w") == "old"
    assert f(None, None, _res(), SpawnArgs(), {}, "/w") == "spawner"
    # a resume that never had a fleet does not acquire one
    assert f(None, None, _res("resume"), SpawnArgs(), {}, "/w") == ""
    # judged as a move from the name's own history; a new name comes from the PROVEN
    # caller's fleet first, and must be free to leave the ladder's as well
    assert f(None, None, _res(), SpawnArgs(fleet="flag"), {}, "/w") == "flag"
    # ... and a record without a fleet is still a record: the spawner's fleet is not its past
    assert f(None, None, _res("resume"), SpawnArgs(fleet="flag"), {"uuid": "u"}, "/w") == "flag"
    assert checks == [
        ("old", "flag"),
        ("proven", "flag"),  # a fresh start: the record does not speak for it
        ("spawner", "flag"),
        ("old", "old"),
        ("proven", "old"),
        ("spawner", "old"),
        ("proven", "spawner"),
        ("spawner", "spawner"),
        ("proven", ""),
        ("spawner", ""),
        ("proven", "flag"),
        ("spawner", "flag"),
        ("", "flag"),
    ]


def test_resolve_fleet_bench_and_settle(monkeypatch):
    checks = _fleet_fakes(monkeypatch, enabled=True)
    f = lifecycle._resolve_fleet
    assert f(None, None, _res(), SpawnArgs(bench=True, fleet="x"), {}, "/w") == "settled-bench-of-x"
    # bench off the spawner's fleet when no flag was given
    assert f(None, None, _res("resume"), SpawnArgs(bench=True), {}, "/w") == "bench-of-spawner"
    # the fleet judged is the settled one, never the one before it
    assert checks == [
        (was, to)
        for to in ("settled-bench-of-x", "bench-of-spawner")
        for was in ("proven", "spawner")
    ]


def test_resolve_account_rungs(monkeypatch):
    monkeypatch.setattr(lifecycle, "_fleet_account", lambda cfg, fleet: "fa" if fleet else "")
    acct = lifecycle._resolve_account
    cfg = _cfg(account_default="dflt")
    assert acct(cfg, _res(), SpawnArgs(account="flag"), {"account": "p"}, "f") == "flag"
    assert acct(cfg, _res("resume"), SpawnArgs(), {"account": "p"}, "f") == "p"
    assert acct(cfg, _res(), SpawnArgs(), {"account": "p"}, "f") == "fa"  # fresh ignores prev
    assert acct(cfg, _res(), SpawnArgs(), {}, "") == "dflt"
    assert acct(_cfg(account_default=None), _res(), SpawnArgs(), {}, "") == ""


# ── mcp / pty ──────────────────────────────────────────────────────────────
def test_resolve_mcp(monkeypatch):
    from cct import mcp as mcp_mod

    monkeypatch.setattr(mcp_mod, "ensure_config", lambda cfg: "/cfg.json")
    mcp = lifecycle._resolve_mcp
    claude, oc = NS(name="claude"), NS(name="opencode")
    assert mcp(_cfg(), _res(), SpawnArgs(mcp=True), {}, claude) == (True, "/cfg.json")
    assert mcp(_cfg(), _res("resume"), SpawnArgs(), {"mcp": 1}, claude) == (True, "/cfg.json")
    assert mcp(_cfg(), _res("resume"), SpawnArgs(), {}, claude) == (False, "")
    # fresh: the host default, only for engines that take the tools by default
    assert mcp(_cfg(mcp_default=True), _res(), SpawnArgs(), {}, claude) == (True, "/cfg.json")
    assert mcp(_cfg(mcp_default=False), _res(), SpawnArgs(), {}, claude) == (False, "")
    # opencode has no flag: it gets no config path here (its config rides an env var)
    assert mcp(_cfg(), _res(), SpawnArgs(mcp=True), {}, oc) == (True, "")
    # a codex that cannot carry it launches plain, and the mapping is told so
    monkeypatch.setattr(mcp_mod, "launch_config", lambda cfg, eng: "")
    assert mcp(_cfg(), _res(), SpawnArgs(mcp=True), {}, NS(name="codex")) == (False, "")


def test_resolve_pty_then_container_gate(monkeypatch):
    seen = []
    monkeypatch.setattr(
        lifecycle, "_container_gate", lambda cfg, eng, fleet, pty, cwd: seen.append(pty) or pty
    )
    pty = lifecycle._resolve_pty
    eng = NS(name="claude")
    assert pty(_cfg(), _res(), SpawnArgs(pty=True), {}, eng, "f", "/w") is True
    assert pty(_cfg(pty_default=True), _res(), SpawnArgs(pty=False), {}, eng, "f", "/w") is False
    assert pty(_cfg(), _res("resume"), SpawnArgs(), {"pty": True}, eng, "f", "/w") is True
    assert pty(_cfg(pty_default=True), _res("resume"), SpawnArgs(), {}, eng, "f", "/w") is True
    assert pty(_cfg(pty_default=True), _res(), SpawnArgs(), {"pty": False}, eng, "f", "/w") is True
    assert seen == [True, False, True, True, True]  # the gate sees the settled value, every time


# ── argv ───────────────────────────────────────────────────────────────────
class _Eng:
    def __init__(self, name="claude", resume=True, pin=False, sid=True):
        self.name, self._resume = name, resume
        self.pin_session_id, self.supports_session_id = pin, sid
        self.calls = []

    def resume_argv(self, cfg, **kw):
        self.calls.append(("resume", kw["session_id"]))
        return ["resume", kw["session_id"]] if self._resume else None

    def launch_argv(self, cfg, **kw):
        self.calls.append(("launch", kw["session_id"]))
        return ["launch", kw["session_id"]]


KW = {"model": "m", "yolo": False, "effort": "", "mcp_config": ""}


def test_launch_argv_resume(monkeypatch):
    monkeypatch.setattr(lifecycle, "_never_started", lambda *a: False)
    eng = _Eng()
    out = lifecycle._launch_argv(None, "n", _res("resume", uuid="u1"), eng, "f", "/w", **KW)
    assert out == (["resume", "u1"], "u1", "resumed")


def test_launch_argv_codex_last_override(monkeypatch):
    monkeypatch.setattr(lifecycle, "_never_started", lambda *a: False)
    out = lifecycle._launch_argv(None, "n", _res("resume"), _Eng("codex"), "f", "/w", **KW)
    assert out == (["resume", ""], "", "last-override")


def test_launch_argv_resume_unsupported_starts_fresh_with_a_new_pin(monkeypatch, capsys):
    monkeypatch.setattr(lifecycle, "_never_started", lambda *a: False)
    monkeypatch.setattr(lifecycle, "_new_pinned_id", lambda eng: "pinned")
    rows = []
    monkeypatch.setattr(lifecycle, "_log_resume_fallback", lambda *a: rows.append(a[-1]))
    out = lifecycle._launch_argv(
        None, "n", _res("resume", uuid="old"), _Eng(resume=False), "f", "/w", **KW
    )
    assert out == (["launch", "pinned"], "pinned", "fresh-fallback")
    assert "cannot reliably resume" in capsys.readouterr().err
    assert rows and "dropped uuid=old" in rows[0]


def test_launch_argv_never_started_keeps_its_uuid_fresh(monkeypatch):
    monkeypatch.setattr(lifecycle, "_never_started", lambda *a: True)
    eng = _Eng()
    out = lifecycle._launch_argv(None, "n", _res("resume", uuid="u1"), eng, "f", "/w", **KW)
    assert out == (["launch", "u1"], "u1", "fresh-fallback")
    assert [c[0] for c in eng.calls] == ["launch"]  # resume_argv never asked


def test_launch_argv_fresh_mints_an_id_only_when_the_engine_pins(monkeypatch):
    monkeypatch.setattr(lifecycle, "_never_started", lambda *a: False)
    argv, sid, status = lifecycle._launch_argv(None, "n", _res(), _Eng(), "f", "/w", **KW)
    assert len(sid) == 36 and argv == ["launch", sid] and status == "none"
    out = lifecycle._launch_argv(None, "n", _res(), _Eng(sid=False), "f", "/w", **KW)
    assert out == (["launch", ""], "", "none")
    out = lifecycle._launch_argv(
        None, "n", _res(uuid="pre"), _Eng(), "f", "/w", **KW
    )  # a pre-set id stays
    assert out == (["launch", "pre"], "pre", "none")


# ── opencode isolation ─────────────────────────────────────────────────────
def test_opencode_isolation_passes_other_engines_through():
    env = {"A": "1"}
    out = lifecycle._opencode_isolation(
        _cfg(), "n", _res(), SpawnArgs(), NS(name="claude"), "m", "f", env
    )
    assert out == (env, "f")


def test_opencode_isolation_container_key_is_left_alone(monkeypatch):
    monkeypatch.setattr(lifecycle, "_key_comes_from_the_container", lambda *a: True)
    env = {"A": "1"}
    out = lifecycle._opencode_isolation(
        _cfg(), "n", _res(), SpawnArgs(), NS(name="opencode"), "m", "f", env
    )
    assert out == (env, "f")


def test_opencode_isolation_writes_a_private_auth_file(monkeypatch, tmp_path):
    key = tmp_path / "key"
    key.write_text("sekret\n")
    monkeypatch.setattr(lifecycle, "_key_comes_from_the_container", lambda *a: False)
    monkeypatch.setattr(lifecycle, "_opencode_key", lambda *a: ("prov", str(key), "fleet2"))
    cfg = _cfg(cct_dir=str(tmp_path / "cct"))
    env = {"A": "1"}
    out_env, fleet = lifecycle._opencode_isolation(
        cfg, "n", _res(), SpawnArgs(), NS(name="opencode"), "m", "f", env
    )
    xdg = str(tmp_path / "cct" / "opencode-xdg" / "n")
    assert fleet == "fleet2" and out_env == {"A": "1", "XDG_DATA_HOME": xdg} and env == {"A": "1"}
    auth = os.path.join(xdg, "opencode", "auth.json")
    assert json.load(open(auth)) == {"prov": {"type": "api", "key": "sekret"}}
    assert os.stat(auth).st_mode & 0o777 == 0o600


# ── launch tail ────────────────────────────────────────────────────────────
def test_preregister_only_a_fresh_spawn_with_a_fleet_or_project(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(lifecycle.registry, "upsert", lambda *a, **k: calls.append((a, k)))
    eng = NS(name="claude")
    lifecycle._preregister("C", _res("resume"), SpawnArgs(fleet="f"), eng, "m", "/w", "f", "u")
    lifecycle._preregister("C", _res(), SpawnArgs(), eng, "m", "/w", "f", "u")
    assert calls == []
    lifecycle._preregister("C", _res(), SpawnArgs(project="p"), eng, "m", "/w", "", "u")
    ((a, k),) = calls
    assert a == ("C", "p", "a") and k["fleet"] == "p" and k["session_id"] == "u"
    assert "pre-registered 'a' into fleet 'p'" in capsys.readouterr().err


def test_write_brief(monkeypatch, tmp_path):
    p = tmp_path / "d" / "brief"
    monkeypatch.setattr(lifecycle, "brief_write_ident", lambda cfg, m, name: "id")
    monkeypatch.setattr(lifecycle, "brief_path_for", lambda cfg, ident: str(p))
    lifecycle._write_brief("C", SpawnArgs(), {}, "a")
    assert not p.exists()
    lifecycle._write_brief("C", SpawnArgs(brief="do it"), {}, "a")
    assert p.read_text() == "do it"


@pytest.mark.parametrize(
    ("status", "force", "title", "brief", "trust", "mail", "rows", "spawns"),
    [
        ("none", False, "/rename", "", False, False, False, True),  # fresh claude: title it
        ("resumed", False, "/rename", "", False, False, False, False),  # plain resume: nothing
        ("resumed", True, "/rename", "", False, False, False, True),  # --force title
        ("none", False, "", "", False, False, False, False),  # codex-shaped: no title line
        ("resumed", False, "", "go", False, False, False, True),  # a brief
        ("resumed", False, "", "", True, False, False, True),  # trust prompt
        ("resumed", False, "", "", False, True, False, True),  # parked mail
        ("resumed", False, "", "", False, False, True, True),  # stranded outbox rows
    ],
)
def test_spawn_titler_conditions(
    monkeypatch, status, force, title, brief, trust, mail, rows, spawns
):
    got = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: got.append(argv))
    monkeypatch.setattr(lifecycle.inbox, "has_mail", lambda cfg, name: mail)
    monkeypatch.setattr(lifecycle, "_outbox", lambda: NS(has_rows=lambda cfg, name: rows))
    monkeypatch.setattr(lifecycle.mapping, "load", lambda cfg, name: None)  # no claim
    cfg = NS(cct_dir="/cd", child_env=dict)
    eng = NS(set_title_line=title, trust_prompt=trust)
    lifecycle._spawn_titler(cfg, "a", force, status, eng, SpawnArgs(brief=brief))
    assert bool(got) is spawns
    if spawns:
        tail = ["_rename-when-ready", "--cct-dir", "/cd", "a", *(["--force"] * force)]
        assert got[0][-len(tail) :] == tail


# ── never-started resume + kill call sites ─────────────────────────────────
def test_never_started_logs_the_fallback_row(monkeypatch, capsys):
    from cct import transcripts

    monkeypatch.setattr(transcripts, "has_store", lambda engine: True)
    monkeypatch.setattr(transcripts, "locate", lambda cfg, m: None)
    rows = []
    monkeypatch.setattr(lifecycle, "_log_resume_fallback", lambda *a: rows.append(a[-1]))
    eng = NS(name="claude", supports_session_id=True)
    assert lifecycle._never_started("C", "n", _res("resume", uuid="u1", cwd="/c"), eng) is True
    assert "never started" in capsys.readouterr().err
    assert rows == ["never-started: no transcript for uuid=u1; started fresh in /c"]


class _Tmux:
    def __init__(self):
        self.killed = []

    def kill_session(self, name):
        self.killed.append(name)
        return True


def _kill_world(m):
    return NS(has_live=lambda n: True, mapping=lambda n: m, tmux=_Tmux())


def test_kill_and_kill_exec_log_through_the_shared_helper(monkeypatch):
    from cct import codexid, status

    logged, dropped = [], []
    monkeypatch.setattr(lifecycle, "_log_killed", lambda cfg, name, m: logged.append(name))
    monkeypatch.setattr(status, "drop", lambda cfg, name, uuid: dropped.append((name, uuid)))
    monkeypatch.setattr(codexid, "backstop", lambda *a: None)
    monkeypatch.setattr(lifecycle, "self_session_id", lambda cfg, world: ("other", "verified"))
    monkeypatch.setattr(lifecycle.time, "sleep", lambda s: None)
    w = _kill_world({"uuid": "u"})
    assert lifecycle.kill(_cfg(), w, "a") == 0
    assert lifecycle.kill_exec(_cfg(), w, "b") == 0
    assert logged == ["a", "b"] and dropped == [("a", "u"), ("b", "u")]
    assert w.tmux.killed == ["a", "b"]


# ── the glue itself, through one in-process spawn ─────────────────────────
@pytest.mark.integration
def test_create_session_runs_the_split_launch_path(iso, monkeypatch):
    from cct.config import Config
    from cct.resolve import Resolution, World

    titlers = []
    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: titlers.append(argv))
    name = iso.name("glue")
    cfg = Config.from_env(iso.env)
    res = Resolution(name=name, mode="fresh", cwd=iso.agent_root)
    m = lifecycle.create_session(cfg, World(cfg), res, SpawnArgs(detach=True, brief="hello"))
    assert m["uuid"] and iso.read_mapping(name)["uuid"] == m["uuid"]
    assert titlers and "_rename-when-ready" in titlers[0]  # the brief makes the titler run


@pytest.mark.integration
def test_create_session_engine_cmd_replay_and_opencode_mcp(iso, monkeypatch):
    from conftest import DUMMY

    from cct.config import Config
    from cct.resolve import Resolution, World

    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda argv, env: None)
    cfg = Config.from_env(iso.env)
    # a revive replays the command the agent was started with
    res = Resolution(name=iso.name("replay"), mode="fresh", cwd=iso.agent_root)
    lifecycle.create_session(cfg, World(cfg), res, SpawnArgs(detach=True, engine_cmd=DUMMY))
    # opencode + --mcp: its config rides OPENCODE_CONFIG in the child env
    os.makedirs(cfg.key_dir, exist_ok=True)
    with open(os.path.join(cfg.key_dir, iso.name("oc") + ".key"), "w") as fh:
        fh.write("sk-or-v1-OCKEY")
    ocres = Resolution(
        name=iso.name("ocmcp"), mode="fresh", cwd=iso.repo("oc"), explicit_project=iso.name("oc")
    )
    cfg2 = Config.from_env({**iso.env, "CCT_ENGINE_CMD_OPENCODE": DUMMY})
    lifecycle.create_session(
        cfg2,
        World(cfg2),
        ocres,
        SpawnArgs(detach=True, engine="opencode", mcp=True, fleet=iso.name("oc")),
    )


def test_launch_argv_resumes_by_the_id_the_engine_store_names(monkeypatch):
    monkeypatch.setattr(lifecycle, "_never_started", lambda *a: False)
    seen = []
    monkeypatch.setattr(
        lifecycle, "_opencode_revive_id", lambda *a: seen.append(a[3:]) or "ses_found"
    )
    out = lifecycle._launch_argv(None, "n", _res("resume"), _Eng("opencode"), "fl", "/c", **KW)
    assert out == (["resume", "ses_found"], "ses_found", "resumed")
    assert seen == [("fl", "/c", "")]


# ── a free zen model needs no fleet key ────────────────────────────────────
def test_a_free_zen_model_spawns_without_a_fleet_key(monkeypatch, tmp_path):
    monkeypatch.setattr(lifecycle, "_key_comes_from_the_container", lambda *a: False)
    cfg = _cfg(cct_dir=str(tmp_path / "cct"), key_dir=str(tmp_path / "keys"), env={})
    env, fleet = lifecycle._opencode_isolation(
        cfg, "n", _res(), SpawnArgs(), NS(name="opencode"), "opencode/big-pickle", "f", {}
    )
    auth = os.path.join(env["XDG_DATA_HOME"], "opencode", "auth.json")
    with open(auth) as fh:
        assert json.load(fh) == {}  # isolated: never the user's own logins
    assert fleet == "f"
    for model in ("opencode/beam-free", "opencode/big-pickle"):
        assert lifecycle._opencode_key(cfg, "n", model, "", "") == ("", "", "")


@pytest.mark.parametrize("model", ["", "opencode/gpt-5", "openrouter/x/y-free"])
def test_every_other_model_still_needs_the_fleet_key(monkeypatch, tmp_path, model):
    monkeypatch.setattr(lifecycle, "_key_comes_from_the_container", lambda *a: False)
    cfg = _cfg(cct_dir=str(tmp_path / "cct"), key_dir=str(tmp_path / "keys"), env={})
    with pytest.raises(CctError, match="has no resolvable fleet key"):
        lifecycle._opencode_key(cfg, "n", model, "", "")
