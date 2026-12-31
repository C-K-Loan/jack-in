"""State dirs cct creates are 0700; existing ones and everything outside keep their mode."""

from __future__ import annotations

import ast
import base64
import collections
import json
import os
import pathlib
import shutil
import stat
import threading
import time
import types

import pytest

from cct import (
    codexstart,
    exitguard,
    heartbeat,
    isolation,
    opencodeid,
    paste,
    privdirs,
    runner,
    sendledger,
    spawnlock,
    status,
)
from cct.channels import base as channel_base
from cct.config import Config

pytest.importorskip("plugins.sbie")  # a public export leaves the plugin out

from plugins.sbie import boxproxy


@pytest.fixture
def umask_002(monkeypatch):
    monkeypatch.setattr(privdirs, "_ROOTS", set())
    old = os.umask(0o002)
    yield
    os.umask(old)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_new_state_dirs_are_private_and_parents_outside_are_not(umask_002, tmp_path):
    root = tmp_path / "above" / "state"
    privdirs.add_root(str(root))
    privdirs.add_root("")
    privdirs.makedirs(str(root / "a" / "b"))
    assert [_mode(p) for p in (root, root / "a", root / "a" / "b")] == [0o700] * 3
    assert _mode(tmp_path / "above") == 0o775
    privdirs.makedirs(str(root / "a" / "b"))  # already there


def test_an_existing_dir_is_never_changed(umask_002, tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    os.chmod(root, 0o775)
    privdirs.add_root(str(root))
    privdirs.makedirs(str(root))
    privdirs.makedirs(str(root / "new"))
    assert (_mode(root), _mode(root / "new")) == (0o775, 0o700)


def test_outside_the_roots_nothing_changes(umask_002, tmp_path):
    privdirs.add_root(str(tmp_path / "state"))
    privdirs.makedirs(str(tmp_path / "statement" / "x"))
    privdirs.makedirs(str(tmp_path / "private"), 0o700)
    assert _mode(tmp_path / "statement" / "x") == 0o775
    assert _mode(tmp_path / "private") == 0o700
    with pytest.raises(FileNotFoundError):
        privdirs.makedirs("")


def test_a_dir_another_writer_made_first_is_fine(umask_002, tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    privdirs.add_root(str(root))
    monkeypatch.setattr(os.path, "lexists", lambda _p: False)
    privdirs.makedirs(str(root))
    assert os.path.isdir(root)


def test_config_registers_cct_dir_and_moved_state_dirs(iso, umask_002, tmp_path):
    moved = tmp_path / "elsewhere" / "inbox"
    cfg = Config.from_env(
        {**iso.env, "CCT_DIR": str(tmp_path / "fresh"), "CCT_INBOX_DIR": str(moved)}
    )
    cfg.ensure_dirs()
    privdirs.makedirs(cfg.inbox_dir)
    assert _mode(cfg.cct_dir) == _mode(cfg.hb_dir) == _mode(moved) == 0o700


def _orphan(cfg, monkeypatch):
    # a live pid whose identity cannot be decided (no .tok): recorded as an orphan, never signalled
    privdirs.makedirs(cfg.hb_dir)
    pathlib.Path(cfg.hb_dir, "a.json").write_text(
        json.dumps({"pid": os.getpid(), "hb_token": "t"}), encoding="utf-8"
    )
    heartbeat._kill_existing(cfg, "a")
    return os.path.join(cfg.hb_dir, "orphans")


def _hb_start(cfg, monkeypatch):
    monkeypatch.setattr(heartbeat, "self_session_name", lambda *_a, **_k: "a")
    monkeypatch.setattr(
        heartbeat, "_spawn_detached", lambda *_a: types.SimpleNamespace(pid=os.getpid())
    )
    monkeypatch.setattr(heartbeat, "_await_arm", lambda *_a: True)
    assert heartbeat.start(cfg, None, "kick", "60s", "120s") == 0
    return cfg.hb_dir


def _hb_token(cfg, monkeypatch):
    monkeypatch.setenv("CCT_HB_TOKEN", "t")
    heartbeat._register_hb_token(cfg).close()
    return cfg.hb_dir


def _status(cfg, monkeypatch):
    monkeypatch.setattr(status.db, "enabled", lambda *_a: False)
    monkeypatch.setattr(status.hooks, "emit", lambda *_a, **_k: None)
    status._write(cfg, "a", {})
    return cfg.status_dir


def _spawnlock(cfg, monkeypatch):
    with spawnlock.spawn_lock(cfg, "a"):
        return os.path.dirname(spawnlock.lock_path(cfg, "a"))


def _sendledger(cfg, monkeypatch):
    sendledger._save(cfg, "m1", {})
    return os.path.dirname(sendledger.path(cfg, "m1"))


def _channel(cfg, monkeypatch):
    directory = os.path.join(cfg.cct_dir, "channel", "a")
    channel_base.publish_state(directory, "idle", "test", 1)
    return directory


def _opencode(cfg, monkeypatch):
    monkeypatch.setattr(opencodeid, "readable_row", lambda *_a: True)
    monkeypatch.setattr(opencodeid, "_candidates", lambda *_a: [("db", ())])
    monkeypatch.setattr(opencodeid, "_rows", lambda *_a: [("1000",)])
    return os.path.dirname(opencodeid.session_handle(cfg, {"uuid": "ses_abcd1234"}))


def _isolation(cfg, monkeypatch):
    isolation._audit(cfg, {"what": "test"})
    return cfg.cct_dir


def _exitguard(cfg, monkeypatch):
    path = exitguard.state_path(cfg, "acme")
    exitguard.ExitGuard(cfg, path)._publish()
    return os.path.dirname(path)


def _runner(cfg, monkeypatch):
    # only a yes is written down, so the fake systemd-run is a program that succeeds
    assert runner.probe(cfg, shutil.which("true")) is True
    return os.path.join(cfg.cct_dir, "cache")


def _codex(cfg, monkeypatch):
    monkeypatch.setattr("cct.bus.log_message", lambda *_a, **_k: None)
    codexstart.report(cfg, "a", "boom")
    return os.path.dirname(codexstart._verdict_path(cfg, "a"))


def _paste(cfg, monkeypatch):
    return os.path.dirname(paste._save(cfg, "a", b"x", "png", time.time()))


@pytest.mark.parametrize(
    "create",
    [
        _orphan,
        _hb_start,
        _hb_token,
        _status,
        _spawnlock,
        _sendledger,
        _channel,
        _opencode,
        _isolation,
        _exitguard,
        _runner,
        _codex,
        _paste,
    ],
)
def test_every_state_dir_creator_makes_it_private(create, iso, umask_002, tmp_path, monkeypatch):
    root = tmp_path / "fresh"
    cfg = Config.from_env({**iso.env, "CCT_DIR": str(root)})
    made = pathlib.Path(create(cfg, monkeypatch))
    chain = [made, *made.parents]
    assert {_mode(p) for p in chain[: chain.index(root) + 1]} == {0o700}


def _box_key(proxy):
    proxy.ssh_bin, proxy.key_alias = "true", "box"
    proxy.user, proxy.host, proxy.port = "u", "192.0.2.1", "22"
    boxproxy.Proxy.run_ssh(proxy, "known_hosts", "key", "{}", 10)
    return ""


def _box_shot(proxy):
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
    assert boxproxy.Proxy.archive_shot(proxy, png)
    return next(pathlib.Path(proxy.cfg.cct_dir, "boxproxy", "archive").iterdir())


def _box_audit(proxy):
    boxproxy.Proxy.audit(proxy, "ALLOW", {}, 200)
    return ""


@pytest.mark.parametrize("write", [_box_key, _box_shot, _box_audit])
def test_the_box_proxy_makes_its_dirs_private(write, iso, umask_002, tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    cfg = Config.from_env({**iso.env, "CCT_DIR": str(tmp_path / "fresh")})
    proxy = types.SimpleNamespace(cfg=cfg, log_lock=threading.Lock())
    made = write(proxy) or os.path.join(cfg.cct_dir, "boxproxy")
    chain = [pathlib.Path(made), *pathlib.Path(made).parents]
    assert {_mode(p) for p in chain[: chain.index(tmp_path / "fresh") + 1]} == {0o700}


# Raw directory creation allowed in cct/, as (file, function): how many calls, and why. Anything
# new that creates a folder at or under CCT_DIR uses privdirs.makedirs instead.
RAW_MKDIR = {
    ("privdirs.py", "makedirs"): (3, "the helper itself"),
    ("backup.py", "backup"): (1, "a snapshot under the backup target"),
    ("containerrunner.py", "seccomp_profile_path"): (1, "the cell user must read the profile"),
    ("dbcompact.py", "_backup"): (1, "a backup target, already 0700"),
    ("egressbroker.py", "_prepare_path"): (1, "the cell user must reach the socket"),
    ("errlog.py", "record"): (1, "loaded by path without the cct package, already 0700"),
    ("historykeep.py", "ensure"): (1, "runs alone in a cell (`python3 -I`), no cct package; 0700"),
    ("handoff.py", "_claim_local"): (1, "an atomic claim in the handoff tree, already 0700"),
    ("killguard.py", "_fail_log"): (1, "loaded by path without the cct package, already 0700"),
    ("relocate.py", "_move"): (1, "a relocate target"),
    ("rollback.py", "clone_prefix"): (1, "the engine's own transcript folder"),
}


def _is_private_call(call: ast.Call) -> bool:
    modes = [kw.value for kw in call.keywords if kw.arg == "mode"] + call.args[1:2]
    return any(isinstance(m, ast.Constant) and m.value == 0o700 for m in modes)


def _raw_mkdirs(source: str, private_mode: bool = False) -> list[str]:
    """The enclosing function of every `makedirs`/`mkdir` that does not go through privdirs."""
    found: list[str] = []

    def walk(node, func):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Call):
                target = ast.unparse(child.func)
                if target.split(".")[-1] in {"makedirs", "mkdir"} and not (
                    target == "privdirs.makedirs" or (private_mode and _is_private_call(child))
                ):
                    found.append(func)
            is_func = isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef)
            walk(child, child.name if is_func else func)

    walk(ast.parse(source), "<module>")
    return found


def test_no_new_raw_mkdir_in_cct():
    package = pathlib.Path(privdirs.__file__).parent
    found = collections.Counter(
        (path.relative_to(package).as_posix(), func)
        for path in package.rglob("*.py")
        for func in _raw_mkdirs(path.read_text(encoding="utf-8"))
    )
    assert dict(found) == {key: count for key, (count, _why) in RAW_MKDIR.items()}


# The same for dash/ and plugins/, keys relative to the repo root. The dash does not import cct,
# so there `mode=0o700` on the call is the private spelling and is not listed.
_SBIE_BOX = "Windows side: the box or Windows Sandbox user must reach it"
RAW_MKDIR_OUTSIDE = {
    ("dash/fixture.py", "build_home"): (4, "the fixture's throwaway fake home"),
    ("dash/tools/gen_pwa_icons.py", "<module>"): (1, "icons written into the source tree"),
    ("dash/voice/stt_bench.py", "<module>"): (1, "a benchmark's scratch folder"),
    ("plugins/diffreview/dash.py", "_shadow"): (1, "inside its own 0700 TemporaryDirectory"),
    ("plugins/sbie/boxproxy.py", "install_unit"): (1, "the systemd user unit folder"),
    ("plugins/sbie/sbiearch.py", "_run"): (1, _SBIE_BOX),
    ("plugins/sbie/sbieetc.py", "main"): (1, "rendered scripts for the admin, no private data"),
    ("plugins/sbie/sbieflow.py", "_make_log_dir"): (1, _SBIE_BOX),
    ("plugins/sbie/sbieflow.py", "wsb_boot"): (2, _SBIE_BOX),
    ("plugins/sbie/sbieflow.py", "write_review"): (1, "a human reads it and adds the OK"),
    ("plugins/sbie/sbieitems.py", "stage"): (2, "0700; boxd runs without cct, so no privdirs"),
    ("plugins/sbie/sbieitems.py", "_copy"): (1, _SBIE_BOX),
    ("plugins/sbie/sbiewin.py", "run"): (1, _SBIE_BOX),
}


def test_no_new_raw_mkdir_in_dash_and_plugins():
    repo = pathlib.Path(privdirs.__file__).parent.parent
    found = collections.Counter(
        (name, func)
        for top in ("dash", "plugins")
        for path in (repo / top).rglob("*.py")
        if "tests" not in (name := path.relative_to(repo).as_posix()).split("/")
        for func in _raw_mkdirs(path.read_text(encoding="utf-8"), private_mode=top == "dash")
    )
    assert dict(found) == {key: count for key, (count, _why) in RAW_MKDIR_OUTSIDE.items()}


def test_the_mkdir_guard_accepts_a_private_mode_only_when_asked():
    source = "os.makedirs(a, mode=0o700)\nos.mkdir(b, 0o700)\nos.makedirs(c, mode=0o755)\n"
    assert _raw_mkdirs(source) == ["<module>"] * 3
    assert _raw_mkdirs(source, private_mode=True) == ["<module>"]


def test_the_mkdir_guard_sees_every_spelling():
    source = "os.mkdir(a)\ndef f():\n    makedirs(b)\n    p.mkdir()\n    privdirs.makedirs(c)\n"
    assert _raw_mkdirs(source) == ["<module>", "f", "f"]
