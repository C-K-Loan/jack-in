"""`cct org provision-runner`: the probe and the printed sudo steps (nothing is ever executed)."""

from __future__ import annotations

import io
import os
import re
import shlex
import time

import pytest

from cct import cli, isolation, runnerplan
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


@pytest.fixture(autouse=True)
def _no_host_org_agent_tree(tmp_path, monkeypatch):
    """No test in this file reads the checkout's etc/org-agent (gate bounce 325: host
    litter in the real tree bricked every plan() call): the image key is always built
    from this fixed tmp tree — host state only enters through the Env fakes."""
    d = tmp_path / "etc-fixture" / "org-agent"
    d.mkdir(parents=True)
    (d / "Containerfile").write_text("FROM scratch\n")
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(d.parent))


def make_cfg(tmp_path):
    home = tmp_path / "home"
    (home / ".cct").mkdir(parents=True)
    return Config.from_env({"HOME": str(home), "CCT_DIR": str(home / ".cct")})


def fake_env(*, files=None, have=(), outs=None, exist=(), uids=()):
    files, outs = files or {}, outs or {}
    return runnerplan.Env(
        which=lambda t: f"/usr/bin/{t}" if t in have else None,
        read=files.get,
        exists=lambda p: p in exist,
        out=lambda argv: outs.get(" ".join(argv)),
        uids=lambda: set(uids),
    )


READY = {
    "have": ("podman", "newuidmap", "newgidmap", "crun", "pasta"),
    "files": {
        "/proc/sys/kernel/apparmor_restrict_unprivileged_userns": "0\n",
        "/proc/sys/user/max_user_namespaces": "1000\n",
        # the fixture script carries the version the deployed tree would have installed
        "/usr/local/bin/cct-enter": "#!/bin/sh\n"
        f"# cct-enter {runnerplan.ENTER_VERSION} (root-owned)\n",
        # and so does the devices-lockdown helper cct-enter v16 runs per device bind
        runnerplan.LOCKDOWN_HELPER: f"#!/usr/bin/env python3\n{runnerplan.LOCKDOWN_TAG}\n",
        "/etc/subuid": "other:100000:65536\ncct-org-ghost:200000:65536\njunk\nx:a:b\n",
    },
    "outs": {"podman --version": "podman version 5.2.1\n", "getent passwd cct-org-ghost": "x\n"},
    "exist": (
        "/var/lib/systemd/linger/cct-org-ghost",
        "/etc/systemd/system/user@.service.d/cct-delegate.conf",
        "/usr/local/bin/cct-enter",
        "/etc/sudoers.d/cct-org-ghost",
    ),
}


def status(checks):
    return {c.name: c.status for c in checks}


def test_rpl_01_a_ready_host_has_nothing_to_do():
    checks = runnerplan.probe("ghost", fake_env(**READY))
    assert set(status(checks).values()) == {"ok"}
    steps = runnerplan.plan("ghost", "/o/ghost", checks, "user", 300000)
    assert [t for t, _ in steps if "ACL" in t or "work in its folder" in t]  # the ACL step stays
    assert len(steps) == 5  # ACL, data-root denies, audio mask, secret, image build: always


def test_rpl_01b_plan_skip_mistral_drops_only_that_step():
    checks = runnerplan.probe("ghost", fake_env())
    with_it = runnerplan.plan("ghost", "/o/ghost", checks, "user", 200000)
    without = runnerplan.plan("ghost", "/o/ghost", checks, "user", 200000, skip_mistral=True)
    cmds_with = "\n".join(c for _, c in with_it)
    cmds_without = "\n".join(c for _, c in without)
    create = "podman secret create mistral_key -"
    assert create in cmds_with and create not in cmds_without
    assert len(without) == len(with_it) - 1  # every other step is untouched


def test_rpl_01c_run_script_skips_mistral_for_a_sandbox_org(tmp_path):
    import io

    from cct.config import Config

    cfg = Config.from_env(
        {"HOME": str(tmp_path), "CCT_TEST_MODE": "1", "CCT_SANDBOX_ORGS": "ghost"}
    )
    out = io.StringIO()
    runnerplan.run(cfg, ["ghost", "--script"], out, fake_env(), me="user")
    create = "podman secret create mistral_key -"
    assert create not in out.getvalue()  # cct-enter's generic lookup table stays (same script
    # for every org); only the step that CREATES the secret for this org is gone, so
    # `podman secret exists mistral_key` is false for it at attach time.
    out2 = io.StringIO()
    cfg_plain = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    runnerplan.run(cfg_plain, ["ghost", "--script"], out2, fake_env(), me="user")
    assert create in out2.getvalue()  # a non-sandbox org is unaffected


def test_rpl_02_an_empty_host_lists_every_step_in_order(monkeypatch):
    monkeypatch.delenv("CCT_SECRET_CMD", raising=False)
    monkeypatch.delenv("CCT_RUNNER_KEY", raising=False)
    checks = runnerplan.probe("ghost", fake_env())
    assert status(checks)["podman"] == "todo" and status(checks)["pasta"] == "warn"
    steps = runnerplan.plan("ghost", "/o/ghost", checks, "user", 200000)
    cmds = "\n".join(c for _, c in steps)
    assert cmds.index("apt-get") < cmds.index("useradd") < cmds.index("usermod")
    assert "--add-subuids 200000-265535" in cmds and "enable-linger cct-org-ghost" in cmds
    assert "user ALL=(cct-org-ghost) NOPASSWD: /usr/local/bin/cct-enter" in cmds
    assert "-m cct.secretprov provider_key | sudo -u cct-org-ghost" in cmds
    monkeypatch.setenv("CCT_SECRET_CMD", "cct-secret get")  # USER's profile lines
    monkeypatch.setenv("CCT_RUNNER_KEY", "shared/mistral_key")
    cmds = "\n".join(c for _, c in runnerplan.plan("ghost", "/o/ghost", checks, "user1", 200000))
    assert "cct-secret get shared/mistral_key | sudo -u cct-org-ghost" in cmds
    assert "visudo -cf" in cmds and "Delegate=cpu cpuset io memory pids" in cmds
    assert (
        "cct-org-*) ;; *) exit 77" in cmds
    )  # cct-enter refuses to run as anything but an org user


def test_rpl_02b_an_outdated_cct_enter_is_a_todo_and_the_v2_script_guards_ensure():
    old = dict(READY["files"], **{"/usr/local/bin/cct-enter": "#!/bin/sh\n# v1\n"})
    checks = runnerplan.probe("ghost", fake_env(**dict(READY, files=old)))
    enter = next(c for c in checks if c.name == "cct-enter")
    assert enter.status == "todo" and "outdated" in enter.detail
    steps = runnerplan.plan("ghost", "/o/ghost", checks, "user", 300000)
    cmds = "\n".join(c for _, c in steps)
    assert f"# cct-enter {runnerplan.ENTER_VERSION}" in cmds and "install -o root" in cmds
    sc = runnerplan._ENTER_SCRIPT
    assert '[ "${2:-}" = "--" ] && [ "${3:-}" = podman ] && [ "${4:-}" = run ]' in sc
    assert "-*) exit 65;;" in sc and "--network=none" in sc  # unlisted flags are refused
    assert '[ "$last" = cct-org-agent ]' in sc and "--name=$user" in sc
    assert "podman build" in cmds and "-t cct-org-agent -f $d/Containerfile" in cmds
    assert "u:user:rwX" in cmds


def test_rpl_03_podman_versions_and_userns_notes():
    old = runnerplan.probe(
        "ghost", fake_env(have=("podman",), outs={"podman --version": "podman version 4.3.1"})
    )
    assert next(c for c in old if c.name == "podman") == runnerplan.Check(
        "podman", "todo", "4.3 is older than 4.4"
    )
    odd = runnerplan.probe(
        "ghost", fake_env(have=("podman",), outs={"podman --version": "podman ??"})
    )
    assert next(c for c in odd if c.name == "podman").status == "warn"
    sysctl = "/proc/sys/kernel/apparmor_restrict_unprivileged_userns"
    restricted = fake_env(files={sysctl: "1"})
    c = next(c for c in runnerplan.probe("ghost", restricted) if c.name.startswith("userns"))
    assert c.status == "warn" and "AppArmor profile" in c.detail
    none = next(c for c in runnerplan.probe("ghost", fake_env()) if c.name.startswith("userns"))
    assert none.status == "ok" and none.detail == "no restriction sysctl"
    assert status(runnerplan.probe("ghost", fake_env()))["user namespaces"] == "todo"


def test_rpl_04_the_next_free_subuid_start_follows_existing_ranges():
    env = fake_env(files={"/etc/subuid": "a:200000:65536\nb:300000:65536\n"})
    check, nxt = runnerplan._subid(env, "cct-org-ghost")
    assert check.status == "todo" and nxt == 365536
    assert runnerplan._subid(fake_env(), "u")[1] == runnerplan.SUBID_FLOOR


def test_rpl_05_run_prints_report_and_steps(tmp_path):
    cfg = make_cfg(tmp_path)
    out = io.StringIO()
    assert runnerplan.run(cfg, ["Ghost"], out, fake_env(), me="user") == 0
    text = out.getvalue()
    assert "user cct-org-ghost" in text and "TODO  podman" in text
    assert "# 1. install the container tools" in text and "never runs sudo" in text
    out = io.StringIO()
    assert runnerplan.run(cfg, ["ghost", "--probe"], out, fake_env(**READY), me="user") == 0
    assert "OK    podman: 5.2" in out.getvalue() and "# 1." not in out.getvalue()


def test_rpl_06_bad_arguments_refuse(tmp_path):
    cfg = make_cfg(tmp_path)
    for argv in ([], ["a", "b"]):
        with pytest.raises(CctError, match="usage"):
            runnerplan.run(cfg, argv, io.StringIO(), fake_env())
    with pytest.raises(CctError, match="Linux user name"):
        runnerplan.run(cfg, ["9bad name"], io.StringIO(), fake_env())


def test_rpl_07_the_real_probes_read_only(tmp_path):
    assert runnerplan._read(str(tmp_path / "missing")) is None
    f = tmp_path / "f"
    f.write_text("x")
    assert runnerplan._read(str(f)) == "x"
    assert runnerplan._out(["true"]) == ""
    assert runnerplan._out(["false"]) is None
    assert runnerplan._out(["/nonexistent/binary"]) is None
    checks = runnerplan.probe("zzorg")  # the real host: only reads
    assert {c.name for c in checks} >= {"podman", "org user", "sudoers"}


def test_rpl_08_the_org_verb_dispatches_it(tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    assert cli.cmd_org(cfg, ["provision-runner", "zzorg", "--probe"]) == 0
    assert "container runner for org 'zzorg'" in capsys.readouterr().out


def test_rpl_16_useradd_makes_no_auto_subid_range():
    checks = runnerplan.probe("ghost", fake_env())
    cmds = "\n".join(c for _, c in runnerplan.plan("ghost", "/o/ghost", checks, "user", 200000))
    assert "-K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0 cct-org-ghost" in cmds
    assert "--del-subuids" not in cmds


def test_rpl_17_overlapping_ranges_are_a_todo_and_the_step_drops_them_first():
    # the Ubuntu useradd auto range plus a hand-added one (the host-b failure)
    rows = "cct-org-ghost:165536:65536\ncct-org-ghost:200000:65536\n"
    files = {**READY["files"], "/etc/subuid": rows}
    checks = runnerplan.probe("ghost", fake_env(**{**READY, "files": files}))
    sub = next(c for c in checks if c.name == "subuid range")
    assert sub.status == "todo" and "overlapping" in sub.detail
    cmds = "\n".join(c for _, c in runnerplan.plan("ghost", "/o/ghost", checks, "user", 265536))
    assert cmds.index("--del-subuids") < cmds.index("--add-subuids 265536-331071")


def test_rpl_18_the_next_start_follows_subgid_ranges_too_and_two_users_overlap():
    files = {**READY["files"], "/etc/subuid": "a:100000:65536\n", "/etc/subgid": "a:900000:65536\n"}
    check, nxt = runnerplan._subid(fake_env(files=files), "cct-org-ghost")
    assert nxt == 965536 and check.status == "todo" and "none" in check.detail
    files["/etc/subuid"] = "a:100000:65536\ncct-org-ghost:150000:65536\n"
    check, _ = runnerplan._subid(fake_env(files=files), "cct-org-ghost")
    assert "overlapping" in check.detail


def test_rpl_19_pick_uid_skips_passwd_and_running_process_uids():
    files = {
        "/etc/passwd": "root:x:0:0::/r:/bin/sh\ndocker:x:60000:60000::/x:/bin/f\nbad\nz:x:q:1\n"
    }
    env = fake_env(files=files, uids=[60001, 1001])
    assert runnerplan.pick_uid(env) == 60002
    assert runnerplan.pick_uid(fake_env()) == runnerplan.UID_LO


def test_rpl_20_pick_uid_refuses_when_the_range_is_full(monkeypatch):
    monkeypatch.setattr(runnerplan, "UID_HI", runnerplan.UID_LO)
    with pytest.raises(CctError, match="no free uid"):
        runnerplan.pick_uid(fake_env(uids=[runnerplan.UID_LO]))


def test_rpl_21_useradd_pins_the_chosen_uid():
    checks = runnerplan.probe("ghost", fake_env())
    cmds = "\n".join(
        c for _, c in runnerplan.plan("ghost", "/o/ghost", checks, "user", 200000, 60100)
    )
    assert "-K SUB_GID_COUNT=0 -u 60100 cct-org-ghost" in cmds
    bare = "\n".join(c for _, c in runnerplan.plan("ghost", "/o/ghost", checks, "user", 200000))
    assert "-K SUB_GID_COUNT=0 cct-org-ghost" in bare


def test_rpl_22_an_org_user_sharing_a_uid_with_running_processes_is_a_todo():
    row = {**READY["outs"], "getent passwd cct-org-ghost": "cct-org-ghost:x:1001:1001::/h:/s\n"}
    base = {**READY, "outs": row}
    shared = runnerplan.probe("ghost", fake_env(**base, uids=[1001]))
    c = next(c for c in shared if c.name == "org user uid")
    assert c.status == "todo" and "shared with running processes" in c.detail
    cmds = "\n".join(c for _, c in runnerplan.plan("ghost", "/o/ghost", shared, "user", 1, 60100))
    assert "usermod -u 60100 cct-org-ghost" in cmds
    assert not [t for t, _ in runnerplan.plan("ghost", "/o/ghost", shared, "user", 1) if "uid" in t]
    idle = runnerplan.probe("ghost", fake_env(**base, uids=[5]))  # nobody holds it
    assert next(c for c in idle if c.name == "org user uid").status == "ok"
    ours = {**READY["outs"], "getent passwd cct-org-ghost": "cct-org-ghost:x:60100:60100::/h:/s\n"}
    home = runnerplan.probe("ghost", fake_env(**{**READY, "outs": ours}, uids=[60100]))
    assert next(c for c in home if c.name == "org user uid").status == "ok"  # in range: fine
    assert not [c for c in runnerplan.probe("ghost", fake_env(**READY)) if c.name == "org user uid"]


def test_rpl_23_the_default_env_reads_proc_uids(monkeypatch):
    assert os.getuid() in runnerplan._proc_uids()
    monkeypatch.setattr(os, "listdir", lambda p: (_ for _ in ()).throw(OSError("no proc")))
    assert runnerplan._proc_uids() == set()


def _created(*more, status="running", profile="", project="/srv/cct-cells/x/project"):
    """What `podman container inspect` says of a cell: state, profile label, its command line."""
    argv = (
        "podman", "run", "--detach", "--init", "--name=cct-org-x", "--read-only", "--cap-drop=all",
        "--network=none", "--security-opt=no-new-privileges", "--env=CCT_DEVICES_TRANSMIT=filtered",
        f"--volume={project}:{project}:rw,nosuid,nodev", *more, "cct-org-agent",
    )  # fmt: skip
    return f"{status}/{profile}/" + "\n".join(argv) + "\n"


def _run_enter(
    tmp_path,
    secrets,
    args,
    label=None,
    cells=None,
    owner="0",
    perm="-rwxr-xr-x",
    helper=None,
    helper_rc=0,
    seccomp_owner="0",
    seccomp_perm="-rw-r--r--",
    sudo_user="op",
    status="exited",
    mounts=(),
    exec_rc=0,
    exec_more="",
    secret_rc=1,
    view="",
):
    """Run the REAL cct-enter script with a fake `id` and `podman`; return podman's argv.

    `helper` is the lockdown helper the v16 --device leg runs: None installs a fake that
    records its args and exits `helper_rc` (0 = the host's USBGuard is fine); a path to a
    nonexistent file plays a host where the helper was never installed. `owner`/`perm`
    are what the fake `stat` answers for the helper verification (uid / %A mode).
    `status` and `mounts` are the state and the bind sources of an existing container (`label`).
    `view` is what `container inspect` answers for `--view` (None: no such container).
    """
    import subprocess

    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if helper is None:
        helper = tmp_path / "cct-devices-lockdown"
        helper.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/helper-calls\nexit {helper_rc}\n')
        helper.chmod(0o755)
    script = tmp_path / "cct-enter"
    script.write_text(
        runnerplan._ENTER_SCRIPT
        if cells is None
        else runnerplan._ENTER_TEMPLATE.replace("@CELLS@", str(cells)).replace(
            "@LOCKDOWN@", str(helper)
        )
    )
    (bindir / "id").write_text('#!/bin/sh\n[ "$1" = -un ] && echo cct-org-x || echo 60100\n')
    (bindir / "podman").write_text(
        "#!/bin/sh\n"
        f"[ ! -e /proc/$$/fd/9 ] || echo $1 >> {tmp_path}/lock-leak\n"
        f'case "$1 $2" in "secret exists") case " {" ".join(secrets)} " in '
        '*" $3 "*) exit 0;; esac; '
        f'exit {secret_rc};; "container exists") exit '
        f"{1 if label is None else 0};; "
        f'"container inspect") echo "$@" > {tmp_path}/asked; '
        f'echo "{view or ""}"; exit {1 if view is None else 0};; '
        '"inspect --format") case $3 in '
        f"*State.Status*) echo {status};; "
        f"*Mounts*) printf '%s\\n' {' '.join(map(str, mounts))};; "
        f'*) echo "{label or ""}";; esac; exit 0;; esac\n'
        f'echo "$@" > {tmp_path}/argv\n'
        f'[ "$1" != exec ] || {{ {exec_more or ":"}; exit {exec_rc}; }}\n'
    )
    # the marker's owner uid, and the helper's %A mode (the v17 write-bit leg)
    # a cell's seccomp.json has its own answers; every other path is the lockdown helper/marker
    (bindir / "stat").write_text(
        "#!/bin/sh\n"
        f'case "$2 $3" in "%A "*/seccomp.json) echo "{seccomp_perm}";; '
        f'*/seccomp.json) echo {seccomp_owner};; "%A "*) echo "{perm}";; *) echo {owner};; esac\n'
    )
    # the operator who sudo'd (old cells: their folders are under this home)
    (bindir / "getent").write_text(
        f'#!/bin/sh\n[ "$2" = op ] && echo "op:x:1000:1000::{tmp_path}/ophome:/bin/sh"\n'
    )
    # the real `timeout`, its limits noted and cut to one second for the test
    (bindir / "timeout").write_text(
        f'#!/bin/sh\necho "$1 $2 $3" > {tmp_path}/limits\n'
        'shift 3\nexec /usr/bin/timeout -k 1 1 "$@"\n'
    )
    for f in ("id", "podman", "stat", "getent", "timeout"):
        (bindir / f).chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path / "home")}
    if sudo_user:
        env["SUDO_USER"] = sudo_user
    (tmp_path / "home").mkdir(exist_ok=True)
    r = subprocess.run(["/bin/sh", str(script), *args], env=env, capture_output=True, text=True)
    af = tmp_path / "argv"
    argv = af.read_text().split() if af.exists() else []
    if af.exists():
        af.unlink()  # one run's argv must not leak into the next
    _run_enter.err, _run_enter.out = r.stderr, r.stdout
    assert not (tmp_path / "lock-leak").exists()  # no podman call inherits the launch lock
    return r.returncode, argv


def _view_cell(tmp_path):
    """A provisioned cell `x`."""
    cells = tmp_path / "cells"
    (cells / "x").mkdir(parents=True)
    return cells


def test_rpl_70_view_runs_one_fixed_command_without_a_tty(tmp_path):
    cells = _view_cell(tmp_path)
    fixed = ["exec", "-i", "-w", "/", "cct-org-x", "/usr/local/bin/cct-view"]
    assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=_created()) == (0, fixed)
    assert (tmp_path / "limits").read_text() == "-k 5 3660\n"  # nobody else can end it
    asked = (tmp_path / "asked").read_text()
    assert asked.startswith("container inspect --format ") and asked.endswith(" cct-org-x\n")
    assert ".Config.CreateCommand" in asked and "cct.profile" in asked
    # a project folder may be called dev
    dev = _created(project="/srv/cct-cells/x/project/dev/app")
    assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=dev) == (0, fixed)


def test_rpl_71_view_takes_nothing_from_the_caller(tmp_path):
    cells = _view_cell(tmp_path)
    for more in (["sh"], ["--", "sh"], [""], ["a1", "--", "sh", "-c", "id"], ["--view"]):
        assert _run_enter(tmp_path, (), ["--view", *more], cells=cells, view=_created()) == (
            64,
            [],
        ), more
    # an older script answers `--view` like any malformed call: it runs nothing either
    assert _run_enter(tmp_path, (), ["--other"], cells=cells) == (64, [])


@pytest.mark.parametrize("marker", ["root", "devices"])
def test_rpl_72_view_is_never_for_a_root_or_devices_cell(tmp_path, marker):
    cells = _view_cell(tmp_path)
    m = cells / "x" / marker
    m.symlink_to(tmp_path / "nowhere")  # a dangling link is a marker too
    assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=_created()) == (65, [])
    m.unlink()
    m.write_text("")
    assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=_created()) == (65, [])
    m.unlink()  # the marker is gone, the running container still has it
    for held in {
        "root": [_created(profile="root")],
        "devices": [
            _created("--device=/dev/ttyACM0:/dev/cct/dev0"),
            _created("--volume=/dev/ttyACM0:/dev/cct/dev0:rw"),
        ],
    }[marker]:
        assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=held) == (65, []), held


def test_rpl_73_view_needs_a_running_provisioned_cell(tmp_path):
    cells = _view_cell(tmp_path)
    states = [_created(status=x) for x in ("exited", "created", "paused", "stopping")]
    for state in (*states, "", None):
        assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=state) == (69, []), state
    # no command line, or another answer nobody understands
    for odd in ("running//", "running//<no value>", "running/x/--network=none"):
        assert _run_enter(tmp_path, (), ["--view"], cells=cells, view=odd) == (65, []), odd
    assert _run_enter(tmp_path, (), ["--view"], cells=tmp_path / "none") == (65, [])  # an old cell


def test_rpl_02c_cct_enter_v6_adds_the_orgs_existing_secrets_by_name_before_the_image(tmp_path):
    base = ["--ensure", "--", "podman", "run", "--detach", *OLD, "cct-org-agent"]
    rc, argv = _run_enter(tmp_path, ["mistral_key", "claude_token", "codex_auth"], base)
    assert rc == 0 and argv[0] == "run" and argv[-1] == "cct-org-agent"
    assert "--secret=claude_token,type=env,target=CLAUDE_CODE_OAUTH_TOKEN" in argv
    assert "--secret=mistral_key,type=env,target=MISTRAL_API_KEY" in argv
    assert not [a for a in argv if "codex" in a]  # a codex_auth secret is NEVER added
    assert argv.index("--detach") < argv.index(
        "--secret=claude_token,type=env,target=CLAUDE_CODE_OAUTH_TOKEN"
    )
    # an org that has only some secrets gets only those; none is not an error
    rc, argv = _run_enter(tmp_path, ["claude_token"], base)
    assert rc == 0 and [a for a in argv if a.startswith("--secret")] == [
        "--secret=claude_token,type=env,target=CLAUDE_CODE_OAUTH_TOKEN"
    ]
    rc, argv = _run_enter(tmp_path, ["openrouter_key"], base)
    assert "--secret=openrouter_key,type=env,target=OPENROUTER_API_KEY" in argv
    rc, argv = _run_enter(tmp_path, ["torrent_token", "fetch_addr", "mistral_key"], base)
    assert "--secret=torrent_token,type=env,target=CCT_FETCH_TOKEN" in argv
    rc, argv = _run_enter(tmp_path, ["fetch_done_dir"], base)  # optional, on its own
    assert rc == 0 and "--secret=fetch_done_dir,type=env,target=CCT_FETCH_DONE_DIR" in argv
    rc, argv = _run_enter(tmp_path, [], base)
    assert rc == 0 and not [a for a in argv if a.startswith("--secret")]
    # a caller can no longer smuggle a secret flag of its own through the generator's argv
    rc, _ = _run_enter(tmp_path, [], [*base[:-1], "--secret=x,type=env,target=Y", base[-1]])
    assert rc == 65


def test_rpl_02d_cct_enter_v13_takes_only_the_loopback_model_route_flag(tmp_path):
    base = ["--ensure", "--", "podman", "run", "--detach", *OLD]
    good = [*base, "--env=CCT_MODEL_FWD=127.0.0.1:18793", "cct-org-agent"]
    rc, argv = _run_enter(tmp_path, [], good)
    assert rc == 0 and "--env=CCT_MODEL_FWD=127.0.0.1:18793" in argv
    for bad in ("evil.com:443", "127.0.0.2:80", "127.0.0.1:", "127.0.0.1:0", "127.0.0.1:1x",
                "127.0.0.1:123456", "127.0.0.1:80 --privileged", "127.0.0.1:80,x"):  # fmt: skip
        rc, _ = _run_enter(tmp_path, [], [*base, f"--env=CCT_MODEL_FWD={bad}", "cct-org-agent"])
        assert rc == 65, bad


def test_rpl_09_script_is_one_set_eu_script_of_the_missing_steps_ending_in_the_probe(tmp_path):
    import io
    import subprocess

    from cct.config import Config

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    out = io.StringIO()
    assert runnerplan.run(cfg, ["ghost", "--script"], out, fake_env(), me="user") == 0
    text = out.getvalue()
    assert text.startswith("#!/bin/sh\n") and "\nset -eu\n" in text
    assert text.index("useradd") < text.index("podman build")  # the plan's order
    assert text.rstrip().endswith("cct org provision-runner ghost --probe")
    assert "== 1/" in text and "provision-runner ghost --script" in text
    assert "--replace" not in text and "podman secret rm" in text  # empty-store safe
    # it is valid shell (parsed, not run)
    path = tmp_path / "p.sh"
    path.write_text(text)
    assert subprocess.run(["/bin/sh", "-n", str(path)], capture_output=True).returncode == 0
    # a host that already has everything gets only the always-on steps; --probe/--script exclusive
    done = io.StringIO()
    runnerplan.run(cfg, ["ghost", "--script"], done, fake_env(**READY), me="user")
    assert "useradd" not in done.getvalue() and "podman build" in done.getvalue()
    with pytest.raises(CctError, match="--probe \\| --script"):
        runnerplan.run(cfg, ["ghost", "--probe", "--script"], io.StringIO(), fake_env(), me="user")


def test_rpl_10_a_private_ancestor_gets_a_traverse_only_acl_step(tmp_path):
    home = tmp_path / "home"
    orgdir = home / "Agent" / "ghost"
    orgdir.mkdir(parents=True)
    home.chmod(0o750)
    blocked = runnerplan._blocked_ancestors(str(orgdir))
    assert blocked[-1] == str(home) and blocked == sorted(blocked, key=len)  # outermost first
    steps = runnerplan.plan("ghost", str(orgdir), [], "user", 200000)
    walk = [c for t, c in steps if "walk down" in t]
    assert len(walk) == 1 and walk[0].endswith(f"sudo setfacl -m u:cct-org-ghost:x {home}")
    assert runnerplan._blocked_ancestors("/usr/local/nothing") == []  # world-x all the way


def test_rpl_11_an_existing_container_is_started_only_when_it_matches_what_would_be_created(
    tmp_path,
):
    base = ["--ensure", "--", "podman", "run", "--detach", *OLD]
    org = tmp_path / "ophome" / "Agent" / "x"
    (org / "other").mkdir(parents=True)
    sock = tmp_path / "ophome" / ".cct" / "egress-sock" / "x"
    sock.mkdir(parents=True)
    vol = f"--volume={org}:{org}:rw"
    img = "cct-org-agent"
    rc, argv = _run_enter(tmp_path, [], [*base, vol, "--memory=1g", img])
    assert rc == 0
    (label,) = [a for a in argv if a.startswith("--label=cct.sig=v6-")]
    sig = label.split("=", 2)[2]
    # same flags, other SIZING: the same container (limits are per launch, not identity)
    rc, argv = _run_enter(tmp_path, [], [*base, vol, "--memory=9g", "--cpus=4", img], label=sig)
    assert rc == 0 and argv == ["start", "cct-org-x"]
    # another mount, or no label at all (a container from an older cct-enter): refused, rc 66
    other = [*base, f"--volume={org}/other:/o:rw", img]
    rc, argv = _run_enter(tmp_path, [], other, label=sig)
    assert rc == 66 and argv == [] and "recreate: podman rm -f cct-org-x" in _run_enter.err
    rc, _ = _run_enter(tmp_path, [], [*base, vol, img], label="")
    assert rc == 66
    # a read-only mount is allowed (the egress socket dir); a caller-supplied label never is
    rc, argv = _run_enter(tmp_path, [], [*base, f"--volume={sock}:/s:ro", img])
    assert rc == 0 and f"--volume={sock}:/s:ro" in argv
    rc, _ = _run_enter(tmp_path, [], [*base, "--label=cct.sig=evil", img])
    assert rc == 65


def test_rpl_12_the_plan_makes_the_egress_socket_dir_and_gives_the_org_user_traverse_only(
    tmp_path,
):
    d = tmp_path / ".cct"
    d.mkdir()
    d.chmod(0o700)
    sockdir = str(d / "egress-sock" / "ghost")
    steps = runnerplan.plan("ghost", "/o/ghost", [], "user", 200000, sockdir=sockdir)
    (cmd,) = [c for t, c in steps if "egress socket directory" in t]
    assert cmd.startswith(f"mkdir -p -m 700 {sockdir} && setfacl -m u:cct-org-ghost:x ")
    assert str(d) in cmd and cmd.endswith(sockdir)  # the private .cct is on the traverse list
    assert not [t for t, _ in runnerplan.plan("ghost", "/o/ghost", [], "user", 1) if "egress" in t]


def test_rpl_13_a_new_hooks_overlay_does_not_make_an_existing_container_refuse(tmp_path):
    base = ["--ensure", "--", "podman", "run", "--detach", *OLD]
    org = tmp_path / "ophome" / "Agent" / "x"
    (org / "p9" / ".git" / "hooks").mkdir(parents=True)
    (org / ".claude").mkdir()
    vol = f"--volume={org}:{org}:rw"
    rc, argv = _run_enter(tmp_path, [], [*base, vol, "cct-org-agent"])
    sig = next(a for a in argv if a.startswith("--label=cct.sig=")).split("=", 2)[2]
    more = [*base, vol, f"--volume={org}/p9/.git/hooks:{org}/p9/.git/hooks:ro", "cct-org-agent"]
    rc, argv = _run_enter(tmp_path, [], more, label=sig)  # a project added since creation
    assert rc == 0 and argv == ["start", "cct-org-x"]
    bad = [*base, vol, f"--volume={org}/.claude:{org}/.claude:ro", "cct-org-agent"]
    rc, _ = _run_enter(tmp_path, [], bad, label=sig)  # any OTHER ro mount is part of identity
    assert rc == 66


def test_rpl_09b_the_script_can_run_twice(tmp_path, monkeypatch):
    """Run the generated script twice against stub tools: the 2nd run must not fail (useradd)."""
    import io
    import os
    import subprocess

    from cct.config import Config

    # the shared image archive never points at the real /srv in a test
    monkeypatch.setattr(runnerplan, "IMAGE_ARCHIVE_ROOT", str(tmp_path / "img-archive"))
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    os.makedirs(os.path.join(cfg.cct_dir, "egress"))  # the stamp dir (mkdir is a stub)
    out = io.StringIO()
    runnerplan.run(cfg, ["ghost", "--script"], out, fake_env(), me="user")
    script = tmp_path / "p.sh"
    script.write_text(out.getvalue())
    bin_, state, log = tmp_path / "bin", tmp_path / "users", tmp_path / "calls"
    bin_.mkdir()
    # `sudo [-n] [-u user] cmd...` runs cmd; every tool that would touch the host is a stub
    skip = 'while [ "${1:-}" = -n ] || [ "${1:-}" = -u ]; do [ "$1" = -u ] && shift; shift; done'
    stubs = {
        "sudo": skip + '; exec "$@"',
        "id": f'grep -qx "$2" {state} 2>/dev/null && echo 60000',
        "useradd": (
            f"echo useradd >> {log}; for a; do u=$a; done\n"
            f'grep -qx "$u" {state} 2>/dev/null && exit 9; echo "$u" >> {state}'
        ),
        "install": "cat >/dev/null",
        "tee": "cat >/dev/null",
        "mktemp": f"exec /usr/bin/mktemp -d {tmp_path}/tmpd.XXXXXX",
        "cct-secret": "echo secret",
    }
    for name in (
        "cct",
        "usermod",
        "loginctl",
        "setfacl",
        "visudo",
        "apt-get",
        "systemctl",
        "mkdir",
        "ln",
        "chmod",
        "mv",
    ):
        stubs[name] = "exit 0"
    stubs["podman"] = "cat >/dev/null </dev/null; exit 0"
    for name, body in stubs.items():
        f = bin_ / name
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(0o755)
    env = {"PATH": f"{bin_}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    for _ in range(2):
        r = subprocess.run(
            ["/bin/sh", str(script)],
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        assert r.returncode == 0, r.stderr
    assert log.read_text().count("useradd") == 1  # created once, skipped the second time


@pytest.mark.parametrize("valid", [True, False])
def test_rpl_44_the_sudoers_line_is_checked_before_it_is_live(tmp_path, valid):
    """The step against a throwaway /etc: a line visudo refuses never reaches sudoers.d, and the
    script stops there."""
    import subprocess

    steps = runnerplan.plan(
        "ghost", "/o/ghost", [runnerplan.Check("sudoers", "todo", "")], "o'brien", 200000
    )
    ((title, cmd),) = [(t, c) for t, c in steps if "visudo" in c]
    etc, bin_ = tmp_path / "etc", tmp_path / "bin"
    live = etc / "sudoers.d" / "cct-org-ghost"
    live.parent.mkdir(parents=True)
    live.write_text("old line\n")
    bin_.mkdir()
    stubs = {
        "sudo": 'exec "$@"',
        # what visudo sees, where it sees it, and what is live at that moment
        "visudo": f'echo "$2" > {tmp_path}/seen; cat "$2" {live} >> {tmp_path}/seen; '
        + ("exit 0" if valid else "exit 1"),
    }
    for name, body in stubs.items():
        (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_ / name).chmod(0o755)
    text = runnerplan.script("ghost", [(title, cmd), ("next", "echo NEXT-STEP")], probe=False)
    r = subprocess.run(
        ["sh", "-c", text.replace("/etc/", f"{etc}/")],
        env={"PATH": f"{bin_}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    want = "o'brien ALL=(cct-org-ghost) NOPASSWD: /usr/local/bin/cct-enter\n"
    path, _, rest = (tmp_path / "seen").read_text().partition("\n")
    assert path.startswith(f"{etc}/.cct-sudoers.") and rest == want + "old line\n"
    assert os.listdir(etc) == ["sudoers.d"]  # the work dir is gone either way
    if valid:
        assert r.returncode == 0 and "NEXT-STEP" in r.stdout
        assert live.read_text() == want and live.stat().st_mode & 0o777 == 0o440
    else:
        assert r.returncode == 1 and "NEXT-STEP" not in r.stdout
        assert "is unchanged" in r.stderr and live.read_text() == "old line\n"


def test_home_of_reads_the_passwd_entry_and_falls_back_to_slash_home(monkeypatch):
    import pwd

    from cct import runnerplan

    root = pwd.getpwnam("root").pw_dir
    assert runnerplan.home_of("root") == root
    assert runnerplan.home_of("cct-org-no-such-user-xyz") == "/home/cct-org-no-such-user-xyz"


def test_secret_get_defaults_to_the_provider_module_and_follows_the_env(monkeypatch):
    from cct import runnerplan

    monkeypatch.delenv("CCT_SECRET_CMD", raising=False)
    monkeypatch.delenv("CCT_RUNNER_KEY", raising=False)
    assert "-m cct.secretprov provider_key" in runnerplan.secret_get(runnerplan.key_secret())
    monkeypatch.setenv("CCT_SECRET_CMD", "pass show")
    assert runnerplan.secret_get("k") == "pass show k"


def test_rpl_cwd_the_script_starts_from_root_not_the_operators_home():
    text = runnerplan.script("acme", [("t", "true")])
    assert text.index("set -eu") < text.index("\ncd /") < text.index("== 1/")


ROOT_CAPS_FLAG = "--cap-add=CHOWN,DAC_OVERRIDE,FOWNER,FSETID,SETUID,SETGID,SETFCAP,KILL"
ROOT_SET = [ROOT_CAPS_FLAG]


# what a cell with no cell root yet must carry
OLD = ["--name=cct-org-x", "--cap-drop=all", "--security-opt=no-new-privileges", "--network=none"]


def _hard(cells, root=False):
    """The flags a provisioned cell MUST carry (containerrunner.run_argv's hardening)."""
    return [
        "--name=cct-org-x", "--cap-drop=all", "--security-opt=no-new-privileges",
        f"--security-opt=seccomp={cells}/x/seccomp.json", "--network=none",
        *([] if root else ["--read-only", "--userns=keep-id"]),
    ]  # fmt: skip


def _cells(tmp_path, marker=False):
    cells = tmp_path / "cells"
    (cells / "x" / "project").mkdir(parents=True, exist_ok=True)
    if marker:
        (cells / "x" / "root").write_text("")
    (cells / "x" / "seccomp.json").write_text("{}")
    return cells


def test_rpl_24_cct_enter_v13_accepts_the_root_profile_set_only_with_the_root_owned_marker(
    tmp_path,
):
    cells = _cells(tmp_path, marker=True)
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells, root=True)]
    env = ["--env=https_proxy=http://127.0.0.1:3128", "--env=http_proxy=http://127.0.0.1:3128"]
    labels = ["--label=cct.profile=root", "--label=cct.tools=0123456789ab"]
    good = [*base, *ROOT_SET, *labels, *env, "--env=no_proxy=127.0.0.1,localhost", "cct-org-agent"]
    rc, argv = _run_enter(tmp_path, [], good, cells=cells)
    assert rc == 0 and ROOT_CAPS_FLAG in argv and not [a for a in argv if "--userns" in a]
    assert "--label=cct.profile=root" in argv and "--label=cct.tools=0123456789ab" in argv
    # the profile and the tool list are part of the container's identity (recreate, rc 66)
    sig = next(a for a in argv if a.startswith("--label=cct.sig=")).split("=", 2)[2]
    for changed in (labels[:1], labels[1:], ["--label=cct.tools=ba9876543210", labels[0]]):
        other = [*base, *ROOT_SET, *changed, *env, "--env=no_proxy=127.0.0.1,localhost"]
        rc, _ = _run_enter(tmp_path, [], [*other, "cct-org-agent"], label=sig, cells=cells)
        assert rc == 66
    off = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    rc, _ = _run_enter(tmp_path, [], [*off, "cct-org-agent"], label=sig, cells=cells)
    assert rc == 66  # root -> off recreates too
    # M2: root needs the marker, and the marker must be ROOT-owned, a real file
    rc, _ = _run_enter(tmp_path, [], [*good], cells=cells, owner="1000")
    assert rc == 65  # made by the operator (or a host agent), not root
    (cells / "x" / "root").unlink()
    rc, _ = _run_enter(tmp_path, [], good, cells=cells)
    assert rc == 65  # no marker: the cell was not provisioned as root=on
    (cells / "elsewhere").write_text("")
    (cells / "x" / "root").symlink_to(cells / "elsewhere")
    rc, _ = _run_enter(tmp_path, [], good, cells=cells)
    assert rc == 65  # a symlink is never a marker
    # root never together with the keep-id userns
    (cells / "x" / "root").unlink()
    (cells / "x" / "root").write_text("")
    rc, _ = _run_enter(tmp_path, [], [*good[:-1], "--userns=keep-id", "cct-org-agent"], cells=cells)
    assert rc == 65
    # an old (not provisioned) cell never gets root
    for flag in ROOT_SET:
        rc, _ = _run_enter(tmp_path, [], [*base, flag, "cct-org-agent"], cells=tmp_path / "none")
        assert rc == 65, flag


def test_rpl_25_cct_enter_v13_refuses_everything_that_widens_root(tmp_path):
    cells = _cells(tmp_path, marker=True)
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells, root=True), *ROOT_SET]
    bad = [
        ["--cap-add=SYS_ADMIN"],
        [ROOT_CAPS_FLAG + ",SYS_ADMIN"],
        [ROOT_CAPS_FLAG.replace(",KILL", "")],
        ["--cap-add=ALL"],
        ["--privileged"],
        ["--userns=host"],
        ["--userns=keep-id:uid=0,gid=0"],
        ["--userns=keep-id:uid=1,gid=1"],
        ["--security-opt=seccomp=unconfined"],
        ["--label=cct.tools=zz"],
        ["--label=cct.tools=0123456789abc"],
        ["--label=cct.tools=0123456789AB"],
        ["--label=cct.profile=x"],
        ["--env=http_proxy=http://evil:3128"],
        ["--volume=/run/docker.sock:/run/docker.sock:rw"],
        ["--volume=/run/podman/podman.sock:/run/podman/podman.sock:ro"],
        ["--volume=/run/user/1000/podman/podman.sock:/p.sock:rw"],
        ["--volume=/var/run/docker.sock:/var/run/docker.sock:rw"],
        ["--volume=/mnt:/mnt:rw"],
        [f"--volume={cells}/x/project/../../..:/h:rw"],
        [f"--volume={cells}/y/project:/y:rw"],
        [f"--volume={cells}/x/project:{cells}/x/project:rw"],  # no nosuid,nodev
    ]
    for extra in bad:
        rc, argv = _run_enter(tmp_path, [], [*base, *extra, "cct-org-agent"], cells=cells)
        assert rc == 65 and argv == [], extra
    # the cell's own mounts are fine
    mine = [
        f"--volume={cells}/x/project:{cells}/x/project:rw,nosuid,nodev",
        f"--volume={cells}/x/sock:/s:ro",
    ]
    rc, _ = _run_enter(tmp_path, [], [*base, *mine, "cct-org-agent"], cells=cells)
    assert rc == 0


@pytest.mark.parametrize(
    "missing",
    [
        "--cap-drop=all",
        "--security-opt=no-new-privileges",
        "--network=none",
        "seccomp",
        "--read-only",
        "--userns=keep-id",
    ],
)
def test_rpl_28_cct_enter_v13_requires_every_hardening_flag_of_a_provisioned_cell(
    tmp_path, missing
):
    """M2: a host agent that runs the hop while the container is absent cannot make a looser one."""
    cells = _cells(tmp_path)
    head = ["--ensure", "--", "podman", "run", "--detach"]
    whole = [*head, *_hard(cells), "cct-org-agent"]
    rc, _ = _run_enter(tmp_path, [], whole, cells=cells)
    assert rc == 0
    cut = [a for a in whole if a != missing and not (missing == "seccomp" and "seccomp" in a)]
    assert len(cut) == len(whole) - 1
    rc, argv = _run_enter(tmp_path, [], cut, cells=cells)
    assert rc == 65 and argv == []
    # an old (not provisioned) cell needs neither seccomp nor the read-only root
    rc, _ = _run_enter(tmp_path, [], [*head, *OLD, "cct-org-agent"], cells=tmp_path / "n")
    assert rc == 0


def test_rpl_29_provisioning_writes_or_removes_the_root_marker(tmp_path):
    from cct import isolation

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    cell = isolation.cell_paths(cfg, "ghost", "f1")
    title, cmd = runnerplan._root_marker_step(cell, True)
    assert "-o root -g root" in cmd and cmd.endswith(cell.root + "/root") and "root=on" in title
    assert "rm -f" in runnerplan._root_marker_step(cell, False)[1]
    steps = runnerplan.teardown_steps("ghost", "/o/ghost", "user", "/s", cell)
    assert any("rm -f " + cell.root + "/root" in c for _, c in steps)


def test_rpl_26_the_cell_user_must_be_in_no_privileged_group():
    def host(groups):
        outs = {**READY["outs"], "id -nG cct-org-ghost": groups}
        return fake_env(**{**READY, "outs": outs})

    def check(groups):
        return next(
            (c for c in runnerplan.probe("ghost", host(groups)) if c.name == "cell groups"), None
        )

    assert check("cct-org-ghost\n").status == "ok"
    for g in runnerplan.BAD_GROUPS:
        c = check(f"cct-org-ghost {g}\n")
        assert c.status == "todo" and g in c.detail
    assert check(None) is None  # unreadable: no verdict
    assert not [c for c in runnerplan.probe("nobody", fake_env()) if c.name == "cell groups"]
    todo = runnerplan.probe("ghost", host("cct-org-ghost docker\n"))
    steps = runnerplan.plan("ghost", "/o/ghost", todo, "user", 200000)
    (cmd,) = [c for t, c in steps if "privileged group" in t]
    assert "gpasswd -d cct-org-ghost $g" in cmd and "id -nG cct-org-ghost" in cmd


def test_rpl_27_teardown_gives_subuid_owned_files_back_before_the_acls_go(tmp_path):
    from cct import isolation
    from cct.config import Config

    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    cell = isolation.cell_paths(cfg, "ghost", "f1")
    steps = runnerplan.teardown_steps("ghost", "/o/ghost", "user", "/s", cell)
    assert "podman unshare chown -R 0:0 " + cell.project in steps[0][1]
    assert "sudo -u cct-org-ghost" in steps[0][1] and "setfacl" not in steps[0][1]
    assert steps[0][1].count("unshare") == 1
    plain = runnerplan.teardown_steps("ghost", "/o/ghost", "user", "/s")
    assert not [c for _, c in plain if "unshare" in c]


# ---- cct-enter v16: the devices plugin's --device flags, transmit env and live helper ----


def test_rpl_30_cct_enter_v16_accepts_a_device_only_from_the_root_owned_marker(tmp_path):
    cells = _cells(tmp_path)
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    dev = "--device=/dev/null:/dev/cct/dev0"
    # the marker lists the by-id path whose readlink IS the passed node (/dev/null: a real
    # char device on any host, so the template's `-c` test is exercised for real)
    (cells / "x" / "devices").write_text("# devices marker\n/dev/null\n/dev/zero\ntransmit=full\n")
    good = [*base, "--env=CCT_DEVICES_TRANSMIT=full", dev, "cct-org-agent"]
    rc, argv = _run_enter(tmp_path, [], good, cells=cells)
    assert rc == 0 and dev in argv and "--env=CCT_DEVICES_TRANSMIT=full" in argv
    # the device set is part of the container's identity: a change recreates (rc 66)
    sig = next(a for a in argv if a.startswith("--label=cct.sig=")).split("=", 2)[2]
    extra = ["--device=/dev/zero:/dev/cct/dev1"]  # marker-listed: only the sig differs
    rc, _ = _run_enter(tmp_path, [], [*good[:-1], *extra, good[-1]], label=sig, cells=cells)
    assert rc == 66
    # a marker without the transmit line keeps filtered (the safe default) but not full
    (cells / "x" / "devices").write_text("/dev/null\n")
    rc, _ = _run_enter(tmp_path, [], [*good[:-1], "cct-org-agent"], cells=cells)
    assert rc == 65  # transmit=full needs the marker to say exactly that
    rc, _ = _run_enter(
        tmp_path,
        [],
        [*base, "--env=CCT_DEVICES_TRANSMIT=filtered", dev, "cct-org-agent"],
        cells=cells,
    )
    assert rc == 0  # filtered is the safe default, marker or not


def test_rpl_31_cct_enter_v16_refuses_every_unlisted_or_loose_device(tmp_path):
    cells = _cells(tmp_path)
    (cells / "x" / "devices").write_text("/dev/null\ntransmit=full\n")
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    plain_file = tmp_path / "not-a-device"
    plain_file.write_text("x")
    bad = [
        # a node the marker does not list (the forgery cct-enter exists to refuse)
        ["--device=/dev/zero:/dev/cct/dev0"],
        # a bind outside the stable in-box path scheme
        ["--device=/dev/null:/dev/evil0"],
        # a src that is not a character device
        [f"--device={plain_file}:/dev/cct/dev0"],
        # src/dst separator games
        ["--device=/dev/null:/dev/cct/dev0:rw"],
        # an env value other than the two named modes falls to the catch-all
        ["--env=CCT_DEVICES_TRANSMIT=sometimes"],
    ]
    for flags in bad:
        rc, _ = _run_enter(tmp_path, [], [*base, *flags, "cct-org-agent"], cells=cells)
        assert rc == 65, flags
    # a not-provisioned (strict=0) cell never gets a device, marker or not
    rc, _ = _run_enter(
        tmp_path,
        [],
        [*base, "--device=/dev/null:/dev/cct/dev0", "cct-org-agent"],
        cells=tmp_path / "none",
    )
    assert rc == 65
    # and no marker file: the device case refuses before the readlink loop
    (cells / "x" / "devices").unlink()
    rc, _ = _run_enter(
        tmp_path,
        [],
        [*base, "--device=/dev/null:/dev/cct/dev0", "cct-org-agent"],
        cells=cells,
    )
    assert rc == 65


def test_rpl_32_cct_enter_v16_runs_the_lockdown_helper_live_on_every_device(tmp_path):
    """r2-3 repro -> test: a direct cct-enter call (the sudoers hop is callable by any
    operator-uid process) cannot skip the live hid-lockdown check: it runs IN cct-enter,
    refusing when the helper is missing or says the host is degraded."""
    cells = _cells(tmp_path)
    (cells / "x" / "devices").write_text("/dev/null\n")
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    dev = "--device=/dev/null:/dev/cct/dev0"
    calls = tmp_path / "helper-calls"
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells)
    assert rc == 0  # a pass lets the launch through
    assert calls.read_text().splitlines() == [f"--marker {cells}/x/devices"]
    # the helper failing (the host's USBGuard degraded) refuses the device, fail closed
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells, helper_rc=1)
    assert rc == 65
    n = len(calls.read_text().splitlines())  # two --device runs, two live checks
    # a host where the helper was never installed refuses too: never "no helper, no check"
    rc, _ = _run_enter(
        tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells, helper=str(tmp_path / "gone")
    )
    assert rc == 65
    # and no --device flag: the helper is not invoked at all
    rc, _ = _run_enter(tmp_path, [], [*base, "cct-org-agent"], cells=cells)
    assert rc == 0 and len(calls.read_text().splitlines()) == n


@pytest.mark.skipif(
    not os.path.isdir(os.path.join(os.path.dirname(__file__), os.pardir, "plugins", "devices")),
    reason="the lockdown helper ships with the devices plugin, not in a public export",
)
def test_rpl_33_a_missing_or_outdated_lockdown_helper_is_a_todo_that_reinstalls():
    files = {k: v for k, v in READY["files"].items() if k != runnerplan.LOCKDOWN_HELPER}
    missing = runnerplan.probe("ghost", fake_env(**{**READY, "files": files}))
    assert next(c for c in missing if c.name == "cct-enter").status == "todo"
    cmds = "\n".join(c for _, c in runnerplan.plan("ghost", "/o/ghost", missing, "user-a", 200000))
    inst = f"sudo install -o root -g root -m 0755 {runnerplan._lockdown_src()}"
    assert f"{inst} {runnerplan.LOCKDOWN_HELPER}" in cmds
    old = {**READY["files"], runnerplan.LOCKDOWN_HELPER: "#!/usr/bin/env python3\n# old\n"}
    outdated = runnerplan.probe("ghost", fake_env(**{**READY, "files": old}))
    assert next(c for c in outdated if c.name == "cct-enter").status == "todo"
    # the installed copy is versioned by a tag that must match the repo source (no drift)
    src = runnerplan._lockdown_src()
    assert src is not None and runnerplan.LOCKDOWN_TAG in src.read_text()


def test_rpl_33b_a_repo_without_the_plugins_dir_ships_no_helper_leg(monkeypatch):
    """The other side of _lockdown_src: a shipped zipapp has no plugins/ dir, so there
    is no helper source to install and the probe never demands the installed helper —
    such a host cannot enable the devices plugin either, so there is nothing for the
    v16 leg to gate; the install step is the plain hop script."""
    real = runnerplan.Path

    class _Absent:  # a Path whose every step is a file that does not exist
        def __init__(self, *a, **k):
            self._p = real(*a, **k)

        def resolve(self):
            return self

        @property
        def parent(self):
            return self

        def __truediv__(self, _):
            return self

        def is_file(self):
            return False

    monkeypatch.setattr(runnerplan, "Path", _Absent)
    assert runnerplan._lockdown_src() is None
    files = {k: v for k, v in READY["files"].items() if k != runnerplan.LOCKDOWN_HELPER}
    checks = runnerplan.probe("ghost", fake_env(**{**READY, "files": files}))
    assert next(c for c in checks if c.name == "cct-enter").status == "ok"
    # and the cct-enter reinstall step carries no helper install without a source
    files = {k: v for k, v in files.items() if k != "/usr/local/bin/cct-enter"}
    checks = runnerplan.probe("ghost", fake_env(**{**READY, "files": files}))
    steps = runnerplan.plan("ghost", "/o/ghost", checks, "user-a", 200000)
    hop = [(t, c) for t, c in steps if "hop script" in t]
    assert hop and all("devices-lockdown" not in t for t, _ in hop)
    # no source -> no `sudo install <src> <helper>` prefix: the step is the script alone
    # (the SCRIPT body still names the helper path: v16 runs it per device bind)
    assert all(c.startswith("sudo install -o root -g root -m 0755 /dev/stdin") for _, c in hop)


def test_rpl_34_a_device_node_is_never_a_plain_volume(tmp_path):
    """r3-1 repro -> test: --volume can hand a device node into a non-provisioned
    (strict=0) cell with no marker and no live check. Every bypass form is refused:
    a direct /dev path, a symlink to the node, a by-id path, a bind of /dev itself."""
    cells = tmp_path / "cells"  # no x/: strict=0, the legacy loose rule
    cells.mkdir()
    base = ["--ensure", "--", "podman", "run", "--detach", *OLD]
    lnk = tmp_path / "lnk-to-dev"
    lnk.symlink_to("/dev/null")
    for vol in (
        "--volume=/dev/null:/dev/cct/dev0:rw",  # a direct /dev path
        f"--volume={lnk}:/dev/cct/dev0:rw",  # a symlink to a device node
        "--volume=/dev/serial/by-id/usb-A-if00:/dev/cct/dev0:ro",  # a by-id path
        "--volume=/dev:/dev/host-dev:ro",  # a bind of /dev itself
    ):
        rc, _ = _run_enter(tmp_path, [], [*base, vol, "cct-org-agent"], cells=cells)
        assert rc == 65, vol
    assert not (tmp_path / "helper-calls").exists()  # nothing reached the device gate
    # a non-device volume keeps the legacy loose rule on a strict=0 org
    good = tmp_path / "ophome" / "Agent" / "x" / "somedir"
    good.mkdir(parents=True)
    rc, _ = _run_enter(
        tmp_path, [], [*base, f"--volume={good}:/x:rw", "cct-org-agent"], cells=cells
    )
    assert rc == 0


def test_rpl_35_a_marker_listed_device_volume_takes_the_devices_route(tmp_path):
    """The one allowed device-volume shape (r3-1): a strict cell whose root-owned marker
    names exactly the resolved node — the volume then rides the devices route, the live
    helper runs, and a failing helper or an unlisted node refuses the launch."""
    cells = _cells(tmp_path)
    (cells / "x" / "devices").write_text("/dev/null\n")
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    vol = "--volume=/dev/null:/dev/cct/dev0:rw,nosuid,nodev"
    calls = tmp_path / "helper-calls"
    rc, argv = _run_enter(tmp_path, [], [*base, vol, "cct-org-agent"], cells=cells)
    assert rc == 0 and vol in argv  # marker-listed + live pass: through
    assert calls.read_text().splitlines() == [f"--marker {cells}/x/devices"]
    # the helper failing (the host's USBGuard degraded) refuses the device volume
    rc, _ = _run_enter(tmp_path, [], [*base, vol, "cct-org-agent"], cells=cells, helper_rc=1)
    assert rc == 65
    # a node the marker does not name: refused before the helper is ever consulted
    (cells / "x" / "devices").write_text("/dev/zero\n")
    rc, _ = _run_enter(tmp_path, [], [*base, vol, "cct-org-agent"], cells=cells)
    assert rc == 65
    assert len(calls.read_text().splitlines()) == 2  # only the two listed runs ran it


def test_rpl_36_the_helper_is_verified_root_owned_and_not_a_symlink(tmp_path):
    """r3-S2 -> test: a misinstalled helper — agent-owned, or a symlink at the path —
    would be a devices gate the cell user itself could rewrite; cct-enter refuses to
    execute it, exactly the two checks the root= marker gets."""
    cells = _cells(tmp_path)
    (cells / "x" / "devices").write_text("/dev/null\n")
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    dev = "--device=/dev/null:/dev/cct/dev0"
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells)
    assert rc == 0  # the fixture stat says root: the helper runs
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells, owner="1000")
    assert rc == 65  # an agent-owned helper is never executed
    # r4-S1: a root-owned helper with a group/world write bit is agent-writable —
    # a devices gate the cell user itself could rewrite, so it is never executed
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells, perm="-rwxrwxr-x")
    assert rc == 65  # group-writable
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells, perm="-rwxr-xrwx")
    assert rc == 65  # world-writable
    link = tmp_path / "helper-link"
    link.symlink_to(tmp_path / "cct-devices-lockdown")
    rc, _ = _run_enter(tmp_path, [], [*base, dev, "cct-org-agent"], cells=cells, helper=link)
    assert rc == 65  # a symlink at the helper path is refused outright


def test_rpl_37_a_symlinked_device_volume_source_is_refused_outright(tmp_path):
    """r4-1 repro -> test: the v16 gate validated the symlink's TARGET once, but podman
    opens the LINK itself after the whole gate+helper chain — a swap in between bound a
    node the marker does not list, with the gate and the live helper both green. The
    source must BE the resolved node: no symlinks in a device volume source, ever."""
    cells = _cells(tmp_path)
    (cells / "x" / "devices").write_text("/dev/null\n")
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    lnk = tmp_path / "evil-lnk"
    lnk.symlink_to("/dev/null")
    calls = tmp_path / "helper-calls"
    vol = f"--volume={lnk}:/dev/cct/dev0:rw,nosuid,nodev"
    rc, _ = _run_enter(tmp_path, [], [*base, vol, "cct-org-agent"], cells=cells)
    assert rc == 65  # marker-listed target or not: a symlinked source never passes
    assert not calls.exists()  # refused before the helper is ever consulted
    # the literal resolved node is the one allowed form (rpl_35 covers it end to end)
    rc, _ = _run_enter(
        tmp_path,
        [],
        [*base, "--volume=/dev/null:/dev/cct/dev0:rw,nosuid,nodev", "cct-org-agent"],
        cells=cells,
    )
    assert rc == 0


# ---- the image step: reuse a published build keyed on the org-agent content -------------------


def test_rpl_38_org_agent_files_reads_only_plain_files_and_refuses_the_rest(tmp_path, monkeypatch):
    d = tmp_path / "etc"
    (d / "org-agent").mkdir(parents=True)
    (d / "org-agent" / "Containerfile").write_text("FROM x\n")
    (d / "org-agent" / "cct-fwd.js").write_text("node\n")
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(d))  # overrides the autouse fixture
    real = runnerplan._org_agent_files()
    assert "Containerfile" in real and "cct-fwd.js" in real
    assert list(real) == sorted(real)  # a stable key input: names in sorted order
    assert real["Containerfile"]  # bytes, not text
    (d / "org-agent" / "__pycache__").mkdir()  # bytecode litter from importing a module in
    (d / "org-agent" / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"litter")
    assert runnerplan._org_agent_files() == real  # the tree: skipped, never build input
    sub = d / "org-agent" / "sub"
    sub.mkdir()  # a non-plain entry: the key must never drift from what `cp` copies
    with pytest.raises(CctError, match="not a plain file"):
        runnerplan._org_agent_files()
    with pytest.raises(CctError, match="not a plain file"):  # the plan refuses loudly too
        runnerplan.plan("ghost", "/o/ghost", [], "op-a", 200000)
    sub.rmdir()
    (d / "org-agent" / "link.js").symlink_to(d / "org-agent" / "Containerfile")
    with pytest.raises(CctError, match="not a plain file"):
        runnerplan._org_agent_files()
    (d / "org-agent" / "link.js").unlink()
    monkeypatch.setattr(runnerplan, "_ETC_DIR", str(tmp_path / "gone"))  # no org-agent dir
    assert runnerplan._org_agent_files() == {}


def test_rpl_39_the_image_step_loads_by_id_and_builds_locally_without_the_builder(monkeypatch):
    from cct import toolscatalog

    assert runnerplan.IMAGE_ARCHIVE_ROOT == "/srv/cct-org-images"  # the real default stands
    monkeypatch.setattr(runnerplan, "IMAGE_ARCHIVE_ROOT", "/srv/img-a")  # synthetic, strings only
    steps = runnerplan.plan("ghost", "/o/ghost", [], "op-a", 200000, tools=["build"])
    (title, cmd) = next((t, c) for t, c in steps if t.startswith("build the org image"))
    key = toolscatalog.image_key(["build"], runnerplan._org_agent_files())
    assert f"key {key}" in title  # the operator sees which build is being reused
    assert f"key={key}\n" in cmd
    assert "imgd=/srv/img-a/cct-org-agent-$key\n" in cmd
    # the load gate: the root dir AND the key dir AND both files, then sha256 against the
    # manifest, then the digest BY THE RECORDED IMAGE ID (a save-by-ID archive loads
    # untagged), and only then the tag — a mismatch rmis the ID and falls back to a build
    assert 'for e in "/srv/img-a" "$imgd"' in cmd
    assert "s/^id=\\(sha256:[0-9a-f]\\{64\\}\\)$" in cmd
    assert "sha256sum -c --status" in cmd and 'podman load -i "$imgd/image.oci"' in cmd
    assert "image inspect --format '{{.Digest}}' \"$img_id\"" in cmd
    assert 'podman rmi -f "$img_id"' in cmd
    assert 'podman tag "$img_id" cct-org-agent' in cmd
    # a cell NEVER publishes: no save, no root install, no getent in the cell-only step
    assert "podman save" not in cmd and "install -o root" not in cmd and "getent" not in cmd
    assert "cct-imgbuild" not in cmd
    assert toolscatalog.build_command("cct-org-ghost", ["build"]) in cmd
    # the stamp write is still the tail of the step
    assert cmd.splitlines()[-1].startswith("[ $rc = 0 ] || exit $rc")
    bare = runnerplan.plan("ghost", "/o/ghost", [], "op-a", 200000, tools=[])
    (bt, bc) = next((t, c) for t, c in bare if t.startswith("build the org image"))
    assert "tools " not in bt and "--build-arg" not in bc  # no tools row: no tools layer


def test_rpl_39b_the_builder_leg_is_exactly_one_sudoers_command_shape(monkeypatch):
    from cct import toolscatalog

    monkeypatch.setattr(runnerplan, "IMAGE_ARCHIVE_ROOT", "/srv/img-a")  # synthetic, strings only
    on = [runnerplan.Check("img builder", "ok", "cct-imgbuild (shared image builds active)")]
    steps = runnerplan.plan("ghost", "/o/ghost", on, "op-a", 200000, tools=["build"])
    (title, cmd) = next((t, c) for t, c in steps if t.startswith("build the org image"))
    assert "cct-imgbuild" in title
    # exactly ONE builder-uid command, and it is the publish script with the key: the shape
    # the one proposed sudoers line pins (everything else in the leg is plain root sudo)
    assert cmd.count("sudo -u cct-imgbuild") == 3  # publish + the two pinned cat reads
    assert f'sudo -u cct-imgbuild {runnerplan.IMG_BUILDER_SCRIPT} "$key"' in cmd
    assert "podman" not in cmd.split("sudo -u cct-imgbuild")[1].split("\n")[0]
    # the leg stages the build context + the args file root-owned for the script to read
    # (`--` stops a leading-dash filename in the glob from parsing as an option)
    assert "cct-image-args" in cmd and f"{runnerplan.IMG_BUILDER_STAGE}/publish/$key" in cmd
    assert 'install -o root -g root -m 0644 -- $d/* "$s"/' in cmd
    # and root revalidates the builder-owned output before it reads anything out of it
    # (SHOULD 3 r3): every component plain, not a symlink, builder-owned
    assert "bu=$(id -u cct-imgbuild)" in cmd
    assert 'sudo test ! -L "$w/image.oci"' in cmd
    assert '[ "$(sudo stat -c %u "$w/image.oci" 2>/dev/null)" = "$bu" ]' in cmd
    # root never READS a builder-owned path (r3b MUST, pinned): the pair is read AS THE
    # BUILDER and only root's own copies are installed — no root-side install/cp/cat of a
    # builder path exists in the step
    flat = re.sub(r"\s*\\\n\s*", " ", cmd)  # join the emitted line continuations
    assert (
        'sudo -u cct-imgbuild /usr/bin/cat "$w/image.oci" '
        '| sudo install -o root -g root -m 0644 /dev/stdin "$t/image.oci"'
    ) in flat
    assert (
        'sudo -u cct-imgbuild /usr/bin/cat "$w/image.meta" '
        '| sudo install -o root -g root -m 0644 /dev/stdin "$t/image.meta"'
    ) in flat
    # ...and nothing root-side ever opens a builder path: split the step into its commands
    # and require that no plain `sudo install/cp/cat` carries a $w path (the builder-side
    # cat is `sudo -u cct-imgbuild ...` and never matches; stat/test/rm do not read content)
    for piece in re.split(r"&&|\|", flat):
        if re.match(r"sudo (install|cp|cat)\b", piece.strip()):
            assert "$w/" not in piece, piece
    # the tools row and its label are exactly what the key hashed
    assert toolscatalog.tools_hash(["build"]) in cmd
    assert f"CCT_APT={toolscatalog.build_args(['build'])['CCT_APT']}" in cmd


with open(os.path.join(runnerplan._ETC_DIR, "imgbuild", "cct-image-publish")) as _fh:
    PUBLISH = _fh.read()  # what the deploy installs


def test_rpl_40_the_img_builder_probe_gates_the_publish_half_and_the_report_notes_it(
    tmp_path, capsys
):
    cfg = make_cfg(tmp_path)
    script = runnerplan.IMG_BUILDER_SCRIPT
    imgbuild = os.path.join(runnerplan._ETC_DIR, "imgbuild")  # the fixture's tree has none
    os.makedirs(imgbuild, exist_ok=True)
    with open(os.path.join(imgbuild, "cct-image-publish"), "w") as fh:
        fh.write(PUBLISH)

    def env_with(
        user=True, sudoers=True, script_owner="0", script_mode="755", script_kind="regular file",
        text=PUBLISH,
    ):  # fmt: skip
        outs = {
            **READY["outs"],
            **({"getent passwd cct-imgbuild": "x\n"} if user else {}),
            **(
                {
                    f"stat -c %u {script}": f"{script_owner}\n",
                    f"stat -c %a {script}": f"{script_mode}\n",
                    f"stat -c %F {script}": f"{script_kind}\n",
                }
                if script_owner is not None
                else {}
            ),
        }
        exist = tuple(READY["exist"]) + ((runnerplan.IMG_BUILDER_SUDOERS,) if sudoers else ())
        files = {**READY["files"], script: text}
        return fake_env(**{**READY, "files": files, "outs": outs, "exist": exist})

    # absent: an ok row, no publish half, and the report says so exactly once
    none = fake_env(**{**READY, "outs": {**READY["outs"]}})
    checks = runnerplan.probe("ghost", none)
    row = next(c for c in checks if c.name == "img builder")
    assert row.status == "ok" and "not deployed" in row.detail
    out = io.StringIO()
    runnerplan.run(cfg, ["ghost", "--probe"], out, none, me="op-a")
    assert out.getvalue().count("no shared image builder on this host") == 1
    img = next(
        c
        for t, c in runnerplan.plan("ghost", "/o/ghost", checks, "op-a", 200000)
        if t.startswith("build the org image")
    )
    assert "cct-imgbuild" not in img and "getent" not in img
    # --script says it too (on stderr: stdout is the piped script)
    out = io.StringIO()
    runnerplan.run(cfg, ["ghost", "--script"], out, none, me="op-a")
    assert "no shared image builder" in capsys.readouterr().err
    assert "no shared image builder" not in out.getvalue()
    # deployed (user + sudoers + root-owned 755 script): the publish half is in, no note
    checks = runnerplan.probe("ghost", env_with())
    row = next(c for c in checks if c.name == "img builder")
    assert row.status == "ok" and "active" in row.detail
    out = io.StringIO()
    runnerplan.run(cfg, ["ghost"], out, env_with(), me="op-a")
    assert "no shared image builder" not in out.getvalue()
    (title, img) = next(
        (t, c)
        for t, c in runnerplan.plan("ghost", "/o/ghost", checks, "op-a", 200000)
        if t.startswith("build the org image")
    )
    assert "cct-imgbuild" in title and runnerplan.IMG_BUILDER_SCRIPT in img
    # --script with the builder deployed (the note's false branch, MUST 1 r3): silent on
    # both streams, and stdout is still the script itself
    capsys.readouterr()
    out = io.StringIO()
    runnerplan.run(cfg, ["ghost", "--script"], out, env_with(), me="op-a")
    assert "no shared image builder" not in capsys.readouterr().err
    assert "no shared image builder" not in out.getvalue()
    assert out.getvalue().startswith("#!/bin/sh")
    # an older script (it would drop a build argument it does not know), or an unreadable one: warn,
    # and the cell builds its own image
    for old in (PUBLISH.replace("CCT_BROWSER", "CCT_OTHER"), "", None):
        checks = runnerplan.probe("ghost", env_with(text=old))
        row = next(c for c in checks if c.name == "img builder")
        assert row.status == "warn" and "outdated: reinstall; cells build locally" in row.detail
        steps = runnerplan.plan("ghost", "/o/ghost", checks, "op-a", 200000)
        img = next(c for t, c in steps if t.startswith("build the org image"))
        assert "cct-imgbuild" not in img and "podman build" in img
    # half-deployed shapes: a missing piece is a warn, never a silent publish half
    for why, env in (
        ("no sudoers line", env_with(sudoers=False)),
        ("no publish script", env_with(script_owner=None)),
        ("script not root-owned", env_with(script_owner="1000")),
        ("script group-writable", env_with(script_mode="775")),
        ("script is a symlink", env_with(script_kind="symbolic link")),
    ):
        checks = runnerplan.probe("ghost", env)
        row = next(c for c in checks if c.name == "img builder")
        assert row.status == "warn" and "half-deployed" in row.detail, why
        img = next(
            c
            for t, c in runnerplan.plan("ghost", "/o/ghost", checks, "op-a", 200000)
            if t.startswith("build the org image")
        )
        assert "cct-imgbuild" not in img, why


@pytest.mark.parametrize(
    "bad", ["/x/my root", "/x/a; touch PWN #", "/x/$(id)", "/x/a'b", "/x/../y"]
)
@pytest.mark.parametrize("key", ["CCT_ROOT", "CCT_DIR"])
def test_rpl_50_a_path_setting_that_is_not_plain_prints_no_step(tmp_path, key, bad):
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1", key: bad})
    for argv in (["acme"], ["acme", "--script"], ["acme", "--teardown"]):
        out = io.StringIO()
        with pytest.raises(CctError, match=f"{key}: .* is not a plain absolute path"):
            runnerplan.run(cfg, argv, out, fake_env(), "op")
        assert "sudo setfacl" not in out.getvalue() and bad not in out.getvalue()


def test_rpl_51_every_path_in_a_step_is_quoted(monkeypatch):
    odd = "/x/a b'c; touch PWN $(id)"
    monkeypatch.setattr(runnerplan, "_no_world_x", lambda d: d == odd)
    checks = runnerplan.probe("acme", fake_env())
    cell = isolation.CellPaths("/c", "/c/project", "/c/sock", "/c/s.json", f"{odd}/link")
    whole = runnerplan.plan("acme", f"{odd}/acme", checks, "op", 1, 0, f"{odd}/sock")
    steps = [
        *whole,
        *runnerplan.plan("acme", "/c/project", checks, "op", 1, cell=cell),
        *runnerplan.teardown_steps("acme", f"{odd}/acme", "op", f"{odd}/sock"),
    ]
    hit = [cmd for _title, cmd in steps if "PWN" in cmd]
    assert len(hit) == 5  # walk, folder, socket, link, teardown
    for cmd in hit:  # the shell's own quoting of the odd path, never the path as it is
        assert odd not in cmd and shlex.quote(odd)[1:-1] in cmd


def test_rpl_40_cct_enter_v18_takes_one_positional_argument_and_it_is_the_last(tmp_path):
    """Every checked flag must be read by podman as a flag: nothing may follow the image."""
    cells = _cells(tmp_path)
    head = ["--ensure", "--", "podman", "run", "--detach"]
    img = "cct-org-agent"
    for hard, where in ((_hard(cells), cells), (OLD, tmp_path / "none")):
        rc, argv = _run_enter(tmp_path, [], [*head, *hard, img], cells=where)
        assert rc == 0 and argv[-1] == img
        for bad in (
            [img, *hard],  # flags after the image
            [*hard, img, "--init"],  # one flag after it
            [*hard, img, img],
            [*hard, "sh", img],
            [*hard, img, "sh"],
            ["", *hard, img],  # an empty positional counts too
            [*hard, "--", img],
            [*hard],  # no image at all
            [*hard, "other-image"],
        ):
            rc, argv = _run_enter(tmp_path, [], [*head, *bad], cells=where)
            assert rc == 65 and argv == [], bad


def test_rpl_41_cct_enter_v18_hardens_and_confines_a_cell_with_no_cell_root(tmp_path):
    head = ["--ensure", "--", "podman", "run", "--detach"]
    none = tmp_path / "none"
    op = tmp_path / "ophome"
    org, sock = op / "Agent" / "x", op / ".cct" / "egress-sock" / "x"
    other = op / "Agent" / "xy"
    for d in (org / "p" / ".git" / "hooks", sock, other, tmp_path / "home" / "state"):
        d.mkdir(parents=True)
    (org / "out").symlink_to(op)

    def go(*flags, **kw):
        args = [*head, *flags, "cct-org-agent"]
        return _run_enter(tmp_path, [], args, cells=none, **kw)[0]

    # what containerrunner.run_argv sends for such a cell
    ok = [
        f"--volume={org}:{org}:rw,nosuid,nodev",
        f"--volume={org}/p/.git/hooks:{org}/p/.git/hooks:ro",
        f"--volume={tmp_path}/home/state:/state:rw,nosuid,nodev",
        f"--volume={sock}:{sock}:ro",
    ]
    assert go(*OLD, *ok) == 0
    assert go(*OLD, f"--volume={sock}:{sock}:ro,nosuid,nodev") == 0
    for flag in OLD[1:]:  # cap-drop, no-new-privileges, network none
        assert go(*(f for f in OLD if f != flag), *ok) == 65, flag
    for bad in (
        f"--volume={op}:/h:ro",  # the operator's home
        f"--volume={op}/Agent:/h:ro",
        f"--volume={other}:/h:ro",  # a sibling that shares the prefix
        f"--volume={op}/.cct:/h:ro",
        f"--volume={sock}:/h:rw",  # the socket directory is read-only
        f"--volume={sock}/..:/h:ro",
        f"--volume={org}/out:/h:ro",  # a link that leads out
        f"--volume={tmp_path}/absent/deeper:/h:ro",
        "--volume=/etc:/h:ro",
    ):
        assert go(*OLD, bad) == 65, bad
    # no sudo caller, or one with no passwd entry: no operator folder at all
    assert go(*OLD, ok[0], sudo_user="") == 65
    assert go(*OLD, ok[0], sudo_user="nobody-here") == 65


def test_rpl_42_cct_enter_v18_pins_the_tmpfs_and_the_device_destination(tmp_path):
    cells = _cells(tmp_path)
    (cells / "x" / "devices").write_text("/dev/null\n")
    base = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]

    def go(flag):
        return _run_enter(tmp_path, [], [*base, flag, "cct-org-agent"], cells=cells)[0]

    assert go("--tmpfs=/tmp:rw,nosuid,nodev,size=512m") == 0
    for bad in ("rw,exec,suid,dev", "rw,nosuid,nodev,size=900g", "rw,nosuid,nodev,size=512m,exec"):
        assert go(f"--tmpfs=/tmp:{bad}") == 65, bad
    for n in ("0", "9", "12"):
        assert go(f"--device=/dev/null:/dev/cct/dev{n}") == 0, n
    for bad in ("", "0x", "01", "100", "0/x", "0/../../sda"):
        assert go(f"--device=/dev/null:/dev/cct/dev{bad}") == 65, bad


def test_rpl_43_cct_enter_v18_requires_a_root_owned_seccomp_file(tmp_path):
    cells = _cells(tmp_path)
    f = cells / "x" / "seccomp.json"
    args = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells), "cct-org-agent"]
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 0
    rc, argv = _run_enter(tmp_path, [], args, cells=cells, seccomp_owner="1000")
    assert rc == 65 and argv == []
    assert f"{f} is not a root-owned file: re-run" in _run_enter.err
    for perm in ("-rw-rw-r--", "-rw-r--rw-"):
        assert _run_enter(tmp_path, [], args, cells=cells, seccomp_perm=perm)[0] == 65, perm
    f.rename(cells / "x" / "real.json")
    f.symlink_to(cells / "x" / "real.json")
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 65
    f.unlink()
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 65


def test_rpl_44_provisioning_installs_the_cells_seccomp_profile_root_owned(
    tmp_path, monkeypatch, capsys
):
    import shlex

    from cct import containerrunner, isolation

    default = tmp_path / "default.json"
    default.write_text('{"defaultAction": "SCMP_ACT_ERRNO", "syscalls": []}')
    monkeypatch.setattr(containerrunner, "DEFAULT_SECCOMP", str(default))
    cfg = Config.from_env({"HOME": str(tmp_path), "CCT_TEST_MODE": "1"})
    cell = isolation.cell_paths(cfg, "ghost", "f1")
    (cmd,) = [c for t, c in runnerplan._cell_steps("u", cell, "user-a") if "seccomp profile" in t]
    make, put = cmd.split("\n")
    assert put.startswith("printf '%s\\n' \"$s\" | sudo install -m 0644 -o root -g root ")
    assert put.endswith(f"/dev/stdin {cell.root}/seccomp.json")
    assert make.startswith("s=$(PYTHONPATH=") and make.endswith(")")
    exec(shlex.split(make[len("s=$(") : -1])[-1], {})  # noqa: S102 -- the script's own one-liner
    assert capsys.readouterr().out == containerrunner.seccomp_text()
    # the same bytes cct writes itself, so a launch leaves the root-owned file alone
    written = containerrunner.seccomp_profile_path(cfg)
    with open(written, encoding="utf-8") as fh:
        assert fh.read() == containerrunner.seccomp_text()


def test_rpl_44_cct_enter_v19_never_follows_a_link_into_a_volume_source(tmp_path):
    """The project is writable from inside the box: a link in it must not steer a mount."""
    cells = _cells(tmp_path)
    proj = cells / "x" / "project"
    out = tmp_path / "outside" / ".git" / "hooks"
    for d in (out, proj / "real" / ".git" / "hooks"):
        d.mkdir(parents=True)
    (proj / "evil").symlink_to(tmp_path / "outside")
    (proj / "twin").symlink_to("real")
    head = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]

    def go(sub):
        vol = f"--volume={proj}/{sub}:/h:ro"
        return _run_enter(tmp_path, [], [*head, vol, "cct-org-agent"], cells=cells)

    assert go("real/.git/hooks")[0] == 0
    for sub, to in (
        ("evil/.git/hooks", out),
        ("twin/.git/hooks", proj / "real" / ".git" / "hooks"),  # inside too: one rule
        ("evil", tmp_path / "outside"),
        ("gone/.git/hooks", "nothing"),
    ):
        assert go(sub) == (65, []), sub
        assert f"{proj}/{sub} is missing or goes through a symlink (resolves to {to})" in (
            _run_enter.err
        )


def test_rpl_45_cct_enter_v19_takes_the_state_dir_of_a_home_behind_a_link(tmp_path):
    cells = _cells(tmp_path)
    head = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells)]
    args = [*head, f"--volume={tmp_path}/home/state:/state:rw,nosuid,nodev", "cct-org-agent"]
    (tmp_path / "disk").mkdir()
    (tmp_path / "home").symlink_to(tmp_path / "disk")  # a host whose /home is a link
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 0
    (tmp_path / "disk" / "state").rmdir()  # the script made it
    (tmp_path / "disk" / "state").symlink_to(tmp_path)  # the state dir itself never is one
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 65


def test_rpl_46_cct_enter_v19_checks_a_stopped_containers_mounts_before_starting_it(tmp_path):
    """podman resolves a bind source again at every start: the box may have swapped it."""
    cells = _cells(tmp_path)
    proj = cells / "x" / "project"
    hooks = proj / "p" / ".git" / "hooks"
    (tmp_path / "outside" / ".git" / "hooks").mkdir(parents=True)
    hooks.mkdir(parents=True)
    args = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells), "cct-org-agent"]
    _rc, argv = _run_enter(tmp_path, [], args, cells=cells)
    sig = next(a for a in argv if a.startswith("--label=cct.sig=")).split("=", 2)[2]
    kw = {"label": sig, "cells": cells, "mounts": (hooks, proj)}
    assert _run_enter(tmp_path, [], args, **kw) == (0, ["start", "cct-org-x"])
    (proj / "p").rename(proj / "old")
    assert _run_enter(tmp_path, [], args, **kw) == (66, [])  # gone
    (proj / "p").symlink_to(tmp_path / "outside")
    assert _run_enter(tmp_path, [], args, **kw) == (66, [])  # a link out of the cell
    assert f"mount source {hooks} of cct-org-x" in _run_enter.err
    assert "recreate: podman rm -f cct-org-x" in _run_enter.err
    # while it runs its mounts are already made: launches go on, and nothing is (re)started
    assert _run_enter(tmp_path, [], args, status="running", **kw) == (0, [])


def test_rpl_47_cct_enter_v19_never_starts_a_box_whose_processes_may_still_live(tmp_path):
    cells = _cells(tmp_path)
    args = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells), "cct-org-agent"]
    _rc, argv = _run_enter(tmp_path, [], args, cells=cells)
    sig = next(a for a in argv if a.startswith("--label=cct.sig=")).split("=", 2)[2]
    for status in ("stopping", "paused", "removing"):
        assert _run_enter(tmp_path, [], args, label=sig, cells=cells, status=status) == (75, [])
        assert f"cct-org-x is still {status}: try again" in _run_enter.err
    for status in ("created", "exited", "stopped"):
        rc, argv = _run_enter(tmp_path, [], args, label=sig, cells=cells, status=status)
        assert (rc, argv) == (0, ["start", "cct-org-x"])


def test_rpl_48_cct_enter_v19_runs_one_ensure_per_cell_at_a_time(tmp_path, monkeypatch):
    import fcntl

    short = runnerplan._ENTER_TEMPLATE.replace("flock -w 60 9", "flock -w 0 9")
    assert short != runnerplan._ENTER_TEMPLATE
    monkeypatch.setattr(runnerplan, "_ENTER_TEMPLATE", short)
    cells = _cells(tmp_path)
    args = ["--ensure", "--", "podman", "run", "--detach", *_hard(cells), "cct-org-agent"]
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 0
    with open(tmp_path / "home" / ".cct-enter.lock", "w") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert _run_enter(tmp_path, [], args, cells=cells) == (75, [])
        assert "another launch into cct-org-x" in _run_enter.err
    assert _run_enter(tmp_path, [], args, cells=cells)[0] == 0


def test_rpl_99_a_slug_useradd_would_refuse_is_refused_up_front(tmp_path):
    cfg = make_cfg(tmp_path)
    assert runnerplan._NAME.match("a" * 24) and not runnerplan._NAME.match("a" * 25)
    with pytest.raises(CctError, match="does not make a Linux user name"):
        cli.cmd_org(cfg, ["provision-runner", "a" * 25, "--script"])


FETCH_ON = ["torrent_token", "fetch_addr"]


@pytest.mark.parametrize(
    ("secrets", "kw", "rc", "line"),
    [
        ([], {}, 0, ""),
        (["torrent_token"], {}, 2, "fetch on but the podman secret fetch_addr is missing"),
        ([], {"secret_rc": 125}, 2, "cannot read the podman secrets"),
        (["torrent_token"], {"secret_rc": 125}, 2, "cannot read the podman secrets"),
        (FETCH_ON, {"status": "exited"}, 0, "not running"),
        (FETCH_ON, {"status": "running"}, 0, ""),
        (FETCH_ON, {"status": "running", "exec_rc": 2}, 2, "missing or bad in the box"),
    ],
)
def test_rpl_cct_enter_check_of_the_fetch_settings(tmp_path, secrets, kw, rc, line):
    got, argv = _run_enter(tmp_path, secrets, ["--check"], label="x", **kw)
    assert got == rc and line in _run_enter.err
    assert bool(_run_enter.err) is bool(line)
    asked = secrets == FETCH_ON and kw.get("status") == "running"
    assert argv == (["exec", "cct-org-x", "cct-fetch", "check"] if asked else [])


def test_rpl_cct_enter_check_takes_no_other_word(tmp_path):
    assert _run_enter(tmp_path, FETCH_ON, ["--check", "x"])[0] == 64


def test_rpl_cct_enter_makes_no_box_with_fetch_on_and_no_fetch_addr(tmp_path):
    base = ["--ensure", "--", "podman", "run", "--detach", *OLD, "cct-org-agent"]
    rc, argv = _run_enter(tmp_path, ["torrent_token"], base)
    assert rc == 2 and argv == [] and "fetch_addr is missing" in _run_enter.err
    rc, argv = _run_enter(tmp_path, FETCH_ON, base)
    assert rc == 0 and "--secret=fetch_addr,type=env,target=CCT_FETCH_ADDR" in argv


def test_rpl_cct_enter_check_lets_no_word_of_the_box_into_the_log(tmp_path):
    words = "echo box-says-this; echo box-says-that >&2"
    for rc in (0, 2):
        got, _ = _run_enter(
            tmp_path,
            FETCH_ON,
            ["--check"],
            label="x",
            status="running",
            exec_rc=rc,
            exec_more=words,
        )
        assert got == rc and "box-says" not in _run_enter.err + _run_enter.out


def test_rpl_cct_enter_check_does_not_wait_for_a_box_that_never_answers(tmp_path):
    began = time.monotonic()
    got, _ = _run_enter(
        tmp_path, FETCH_ON, ["--check"], label="x", status="running", exec_more="exec sleep 8"
    )
    assert got == 2 and "does not answer" in _run_enter.err
    assert time.monotonic() - began < 6
    assert (tmp_path / "limits").read_text() == "-k 5 20\n"
