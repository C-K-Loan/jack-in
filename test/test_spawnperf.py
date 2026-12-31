"""SPAWN-SPEED: the costs a spawn paid for nothing, and the pins that keep them gone.

Each fix here is behaviour-identical: the desktop-display scan answers what it always did
(after a cheap byte-level pre-filter), the sandbox-model helper imports its http stack where it
speaks http, and one spawn derives WHO the spawner is once instead of twice.
"""

import os
import subprocess
import sys
import types

from conftest import REPO

from cct import clip, lifecycle, messaging, provenance, sandboxmodel
from cct.errors import CctError


# ── the desktop scan skips processes that never name a session type ─────────────
def _child(env):
    child = subprocess.Popen(
        ["/bin/sh", "-c", "echo up; read _"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    child.stdout.readline()  # parked in `read`: no exec race
    return child


def _reap(child):
    child.kill()
    child.wait()
    child.stdout.close()
    child.stdin.close()


def test_sp_01_needle_prefilter_parses_only_matching_environments():
    child = _child({"PATH": "/usr/bin:/bin", "XDG_SESSION_TYPE": "x11", "DISPLAY": ":5"})
    try:
        full = clip._read_environ(child.pid)
        assert clip._read_environ(child.pid, b"XDG_SESSION_TYPE=") == full
        assert clip._read_desktop_environ(child.pid) == {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":5"}
        assert clip._read_environ(child.pid, b"NO_SUCH_VAR=") == {}
    finally:
        _reap(child)
    assert full["DISPLAY"] == ":5"
    assert clip._read_desktop_environ(2**31 - 1) == {}  # unreadable stays {}


def test_sp_02_the_default_scan_takes_the_fast_reader_with_the_same_answer():
    desktop = _child({"PATH": "/bin", "XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "w-0"})
    ssh = _child({"PATH": "/bin", "XDG_SESSION_TYPE": "tty", "DISPLAY": "localhost:10.0"})
    bare = _child({"PATH": "/bin"})
    try:
        pids = [desktop.pid, ssh.pid, bare.pid]
        asked = []

        def spy(pid):  # an injected reader is used as is: the pre-filter never replaces it
            asked.append(pid)
            return clip._read_environ(pid)

        assert clip.desktop_display_env(pids, spy) == {"WAYLAND_DISPLAY": "w-0"}
        assert asked == pids
        assert clip.desktop_display_env(pids) == {"WAYLAND_DISPLAY": "w-0"}
        assert clip.desktop_display_env(pids, clip._read_environ) == {"WAYLAND_DISPLAY": "w-0"}
    finally:
        for c in (desktop, ssh, bare):
            _reap(c)


def _parsed(raw):  # what `_read_environ` makes of the same bytes
    out = {}
    for item in raw.split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep:
            out[k.decode(errors="replace")] = v.decode(errors="replace")
    return out


_ENVIRONS = (
    b"",
    b"PATH=/bin\0",
    b"XDG_SESSION_TYPE=x11\0DISPLAY=:0\0XAUTHORITY=/run/a=b\0",  # a key first, '=' in a value
    b"PATH=/bin\0DISPLAY=:1\0XDG_SESSION_TYPE=wayland\0WAYLAND_DISPLAY=w-1",  # no final NUL
    b"DISPLAY=:1\0XDG_SESSION_TYPE=tty\0DISPLAY=:2\0XDG_SESSION_TYPE=x11\0",  # the last one wins
    b"MY_XDG_SESSION_TYPE=x11\0MY_DISPLAY=:7\0",  # a longer name is another variable
    b"XDG_SESSION_TYPE=mir\0DISPLAY=\0XDG_RUNTIME_DIR=/run/\xff\0junk\0",  # empty, non-UTF-8
)


def test_sp_06_the_desktop_reader_cuts_out_what_a_full_parse_would_give(monkeypatch):
    keys = ("XDG_SESSION_TYPE", *clip._GUI_VARS)
    for raw in _ENVIRONS:
        monkeypatch.setattr(clip, "_environ_bytes", lambda pid, raw=raw: raw)
        full = _parsed(raw)
        assert clip._read_desktop_environ(1) == {k: full[k] for k in keys if k in full}, raw


def test_sp_07_the_raw_reader_gives_the_file_or_nothing(monkeypatch):
    big = {f"CCT_SP_BIG_{i}": "x" * 100_000 for i in range(15)}  # 1.5 MB: more than one read
    child = _child({"PATH": "/bin", **big})
    try:
        with open(f"/proc/{child.pid}/environ", "rb") as fh:
            assert clip._environ_bytes(child.pid) == fh.read() != b""
        fds = sorted(os.listdir("/proc/self/fd"))

        def gone(fd, n):  # the process exited between the open and the read
            raise ProcessLookupError(fd)

        monkeypatch.setattr(os, "read", gone)
        assert clip._environ_bytes(child.pid) == b""
        monkeypatch.undo()
        assert sorted(os.listdir("/proc/self/fd")) == fds  # and no descriptor is left open
    finally:
        _reap(child)
    assert clip._environ_bytes(2**31 - 1) == b""


# ── the sandbox-model helper keeps its http stack off the launch path ───────────
def test_sp_04_a_launch_import_loads_no_http_stack():
    mods = ("urllib.request", "http.server")
    code = (
        "import sys; sys.path.insert(0, %r); "
        "import cct.cli, cct.containerrunner, cct.sandboxmodel; "
        "print(' '.join(m for m in %r if m in sys.modules))" % (REPO, mods)
    )
    env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_START"}
    r = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    )
    assert r.stdout.split() == [], f"eagerly imported again: {r.stdout.split()}"


def test_sp_05_the_lazy_imports_still_work(monkeypatch, iso):
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, *a):
            return b'{"data": {"usage": 1}}'

    monkeypatch.setattr(sandboxmodel.secretprov, "read", lambda *a, **k: "k")  # fake provider
    seen = []

    def opener(req, timeout):
        seen.append(req.full_url)
        return _Resp()

    assert sandboxmodel.usage(iso.cfg, opener=opener)["usage"] == 1
    assert seen == ["https://openrouter.ai/api/v1/key"]


# ── one spawn derives its spawner once ──────────────────────────────────────────
def _count_resolver(monkeypatch, name, prov):
    calls = []

    def fake(cfg, world, origin=""):
        calls.append(1)
        return name, prov

    monkeypatch.setattr(messaging, "resolved_sender_prov", fake)
    return calls


def test_sp_06_inside_a_spawn_scope_the_spawner_is_derived_once(monkeypatch, iso):
    cfg, world = iso.cfg, types.SimpleNamespace()
    calls = _count_resolver(monkeypatch, "boss", provenance.ESTABLISHED)
    with lifecycle._spawner_scope():
        assert lifecycle._spawner_name(cfg, world) == "boss"
        assert lifecycle._spawner_name(cfg, world) == "boss"
        assert len(calls) == 1
        other = types.SimpleNamespace()  # another world is another question
        assert lifecycle._spawner_name(cfg, other) == "boss"
        assert len(calls) == 2
    assert lifecycle._SPAWNER_MEMO is None
    assert lifecycle._spawner_name(cfg, world) == "boss"  # outside: nothing remembered
    assert lifecycle._spawner_name(cfg, world) == "boss"
    assert len(calls) == 4


def test_sp_07_an_unproven_or_refused_spawner_is_not_cached_as_a_name(monkeypatch, iso):
    cfg, world = iso.cfg, types.SimpleNamespace()
    _count_resolver(monkeypatch, "boss", provenance.CLAIMED)
    with lifecycle._spawner_scope():
        assert lifecycle._spawner_name(cfg, world) == ""
        assert lifecycle._spawner_name(cfg, world) == ""

    def refuse(cfg, w, origin=""):
        raise CctError("bad origin", 2)

    monkeypatch.setattr(messaging, "resolved_sender_prov", refuse)
    with lifecycle._spawner_scope():
        assert lifecycle._spawner_name(cfg, world) == ""


def test_sp_08_scopes_nest_and_restore(monkeypatch, iso):
    cfg, world = iso.cfg, types.SimpleNamespace()
    calls = _count_resolver(monkeypatch, "boss", provenance.ESTABLISHED)
    with lifecycle._spawner_scope():
        lifecycle._spawner_name(cfg, world)
        with lifecycle._spawner_scope():
            lifecycle._spawner_name(cfg, world)  # a fresh scope asks again
        assert len(calls) == 2
        lifecycle._spawner_name(cfg, world)  # the outer memo survived the inner scope
        assert len(calls) == 2
    assert lifecycle._SPAWNER_MEMO is None


def test_sp_09_create_session_runs_the_whole_spawn_inside_one_scope(monkeypatch, iso):
    """The scope is opened by `create_session` itself (not only by a direct caller) and closed
    again afterwards, also when the spawn raises."""
    from cct.resolve import Resolution, SpawnArgs

    seen = []

    class _W:
        def __init__(self):
            self.live = set()

        def has_live(self, name):
            return name in self.live

    def prepare(cfg, world, res, sa, force_title=False):
        def launch():
            seen.append(lifecycle._SPAWNER_MEMO)
            world.live.add(res.name)  # the launch happened: the confirm reads a live session
            return {"name": res.name}

        return launch

    monkeypatch.setattr(lifecycle, "prepare_session", prepare)
    res = Resolution(name=iso.name("sp09"), mode="fresh", cwd=iso.agent_root)
    assert lifecycle.create_session(iso.cfg, _W(), res, SpawnArgs()) == {"name": res.name}
    assert seen == [{}] and lifecycle._SPAWNER_MEMO is None

    def boom(*a, **k):
        raise CctError("refused", 2)

    monkeypatch.setattr(lifecycle, "prepare_session", boom)
    try:
        lifecycle.create_session(iso.cfg, _W(), res, SpawnArgs())
    except CctError:
        pass
    assert lifecycle._SPAWNER_MEMO is None
