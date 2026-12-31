"""CGO: golden launch fixtures for cells (Tracker plugins 4/6, PR 1 of 8).

The later PRs of the series MOVE the cell code into plugins. These goldens are the proof that a
move changes nothing: every argv, environment, file, unit text, script, allowlist and profile the
movable code produces, captured from the unmoved tree, compared as whole text (only the cct-enter
script and the image publish script are compared by sha256).

Rules for a later PR of the series: edit ONLY the block "THE ONE PLACE" below. Never edit a file
under test/fixtures/cells_golden/. A golden that must change is a behaviour change: stop and ask.

A deliberate behaviour change outside the series regenerates them with exactly this command
(the run FAILS on purpose, so a leftover variable can never turn a gate green; rerun without it):

    CELLS_GOLDEN_REGEN=1 python -m pytest test/test_cells_golden.py

Everything is invented (orgs, fleets, addresses, secret names). Repo root, HOME, the temp base,
the interpreter and clock values are replaced by placeholders, so the text is the same on any host
and for any user.
"""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest
from conftest import wait_for, write_own

from cct import (
    cellreport,
    containerrunner,
    egressbroker,
    egressunit,
    exitguard,
    httpfwd,
    humanproof,
    isolation,
    lifecycle,
    limits,
    netlimits,
    orgs,
    outboxtimer,
    plugins,
    relay,
    runnerplan,
    sandboxmodel,
    secretprov,
    settings,
    toolscatalog,
    vpnrules,
    vpnupstream,
)
from cct.config import Config
from cct.errors import CctError

# ===================== THE ONE PLACE later PRs edit: imports and plugins =====================

# isort: split
from cct import proxyshared

# the plugins a cell launch needs today
PLUGINS = ("fetch",)

# every function, class and constant under test, by the name the cases use
F = SimpleNamespace(
    # the container runner
    seccomp_profile=containerrunner.seccomp_profile,
    seccomp_profile_path=containerrunner.seccomp_profile_path,
    hook_overlays=containerrunner.hook_overlays,
    run_argv=containerrunner.run_argv,
    enter_argv=containerrunner.enter_argv,
    exec_hop=containerrunner._exec,
    ContainerRunner=containerrunner.ContainerRunner,
    runner_command=containerrunner.command,
    set_runner=containerrunner.command,
    summary=containerrunner.summary,
    profiles=containerrunner.profiles,
    refusal=containerrunner.refusal,
    cell_view=containerrunner.cell_view,
    devices_rows=containerrunner.devices_rows,
    devices_marker=containerrunner.devices_marker,
    devices_spec=containerrunner._devices_spec,
    lockdown=containerrunner._lockdown,
    # the sandbox model: launch half
    config_json=sandboxmodel.config_json,
    apply=sandboxmodel.apply,
    provision_steps=sandboxmodel.provision_steps,
    CELL_ENV=sandboxmodel.CELL_ENV,
    CELL_HOME=sandboxmodel.CELL_HOME,
    # the sandbox model: the core decision
    allow=sandboxmodel.allow,
    mode=sandboxmodel.mode,
    model_name=sandboxmodel.model_name,
    # provisioning
    Env=runnerplan.Env,
    probe=runnerplan.probe,
    plan=runnerplan.plan,
    script=runnerplan.script,
    provision_run=runnerplan.run,
    teardown_steps=runnerplan.teardown_steps,
    builder_args_file=runnerplan._builder_args_file,
    refuse_dev_tree=runnerplan._refuse_dev_tree,
    org_agent_files=runnerplan._org_agent_files,
    lockdown_src=runnerplan._lockdown_src,
    user_of=runnerplan.user_of,
    ENTER_SCRIPT=runnerplan._ENTER_SCRIPT,
    ENTER=runnerplan.ENTER,
    ENTER_VERSION=runnerplan.ENTER_VERSION,
    LOCKDOWN_HELPER=runnerplan.LOCKDOWN_HELPER,
    LOCKDOWN_TAG=runnerplan.LOCKDOWN_TAG,
    IMAGE_ARCHIVE_ROOT=runnerplan.IMAGE_ARCHIVE_ROOT,
    IMG_BUILDER=runnerplan.IMG_BUILDER,
    IMG_BUILDER_SCRIPT=runnerplan.IMG_BUILDER_SCRIPT,
    IMG_BUILDER_SUDOERS=runnerplan.IMG_BUILDER_SUDOERS,
    IMG_BUILDER_STAGE=runnerplan.IMG_BUILDER_STAGE,
    # helpers that move to core for sbie
    addr_of=proxyshared.addr_of,
    listen_addr=proxyshared.listen_addr,
    loopback=proxyshared.loopback,
    port_free=proxyshared.port_free,
    Budget=proxyshared.Budget,
    png_size=proxyshared.png_size,
    PNG_URL=proxyshared.PNG_URL,
    MAX_PNG_W=proxyshared.MAX_PNG_W,
    MAX_PNG_H=proxyshared.MAX_PNG_H,
    UNC_DEFAULT_ADDR=proxyshared.DEFAULT_ADDR,
    UNC_VISION_MODEL=proxyshared.DEFAULT_VISION_MODEL,
    BOXPROXY_DEFAULT_ADDR=proxyshared.BOXPROXY_DEFAULT_ADDR,
    BOXPROXY_INSTALL_TIMEOUT_S=proxyshared.BOXPROXY_INSTALL_TIMEOUT_S,
    rotate=proxyshared.rotate,
    # the egress broker
    parse_allow=egressbroker.parse_allow,
    parse_literal=egressbroker.parse_literal,
    decide=egressbroker.decide,
    effective_net=egressbroker.effective,
    exceptions=egressbroker.exceptions,
    idle_for=egressbroker.idle_for,
    sock_dir=egressbroker.sock_dir,
    sock_path=egressbroker.sock_path,
    log_path=egressbroker.log_path,
    budget_path=egressbroker.budget_path,
    req_path=egressbroker.req_path,
    limits_of=egressbroker.limits_of,
    net_command=egressbroker.command,
    ensure=egressbroker.ensure,
    Broker=egressbroker.Broker,
    # limits, plain http, web-vpn
    Limits=netlimits.Limits,
    clean_host=netlimits.clean_host,
    registrable=netlimits.registrable,
    rewrite=httpfwd.rewrite,
    FwdError=httpfwd.FwdError,
    tls_start=httpfwd.tls_start,
    clean_ports=vpnrules.clean_ports,
    norm_host=vpnrules.norm_host,
    target_why=vpnrules.target_why,
    decide_vpn=vpnrules.decide_vpn,
    vet=vpnrules.vet,
    VpnAuth=vpnupstream.VpnAuth,
    Upstream=vpnupstream.Upstream,
    UpstreamError=vpnupstream.UpstreamError,
    connect_via_relay=vpnupstream.connect_via_relay,
    ExitGuard=exitguard.ExitGuard,
    guard_fetch=exitguard._fetch,
    guard_judge=exitguard.judge,
    guard_state_path=exitguard.state_path,
    guard_describe=exitguard.describe,
    # the managed units
    egress_unit_text=egressunit.unit_text,
    egress_unit_name=egressunit.unit_name,
    egress_command=egressunit.command,
    egress_lines=egressunit.lines,
    relay_unit_text=relay.unit_text,
    relay_sock_path=relay.sock_path,
    relay_default_port=relay.default_port,
    relay_command=relay.command,
    relay_check_target=relay.check_target,
    report_unit_text=cellreport.unit_text,
    report_command=cellreport.command,
    report_clean=cellreport.clean,
    ReportRelay=cellreport.Relay,
    report_deliver=cellreport._deliver,
    report_label=cellreport.label,
    # the long-running entry points
    egress_serve=egressbroker.serve,
    report_serve=cellreport.serve,
    relay_serve=relay.serve,
    relay_serve_cli=relay.serve_cli,
    model_usage=sandboxmodel.usage,
)

# (module, attribute) of every seam a case patches, where the code LOOKS IT UP
P = SimpleNamespace(
    default_seccomp=(containerrunner, "DEFAULT_SECCOMP"),
    exec_hop=(containerrunner, "_exec"),
    lockdown=(containerrunner, "_lockdown"),
    subprocess_run=(containerrunner.subprocess, "run"),
    broker_ensure=(egressbroker, "ensure"),
    broker_alive=(egressbroker, "_alive"),
    no_world_x=(runnerplan, "_no_world_x"),
    refuse_dev_tree=(runnerplan, "_refuse_dev_tree"),
    org_agent_files=(runnerplan, "_org_agent_files"),
    linger_dir=(egressunit, "LINGER_DIR"),
    report_run=(cellreport.subprocess, "run"),
    port_free=(proxyshared, "port_free"),
)


def load_plugins(cfg, monkeypatch):
    """Load `PLUGINS` the way cli.main does, into fresh registries."""
    for name, fresh in (("SERVICES", {}), ("SUBCOMMANDS", {}), ("_loaded", set())):
        monkeypatch.setattr(plugins, name, fresh)
    plugins.load(cfg)
    assert set(PLUGINS) <= plugins._loaded


# ===================== end of THE ONE PLACE ==================================================

REPO = pathlib.Path(__file__).resolve().parent.parent
GOLDEN_DIR = REPO / "test" / "fixtures" / "cells_golden"
REGEN_VAR = "CELLS_GOLDEN_REGEN"
ORG, FLEET, AGENT = "acme-lab", "kiln", "kiln-1"
ME = "operator"
OPERATOR_HOME = "/home/user"  # never exists as a real tree a case reads
FILES = {"Containerfile": b"FROM invented\n", "cct-fwd.js": b"// invented\n"}


class World:
    """One invented host: a short temp base, a HOME, a profile and recorders."""

    def __init__(self, mp):
        self.mp = mp
        self.base = os.path.realpath(tempfile.mkdtemp(prefix="cg"))  # short: unix socket paths
        self.home = os.path.join(self.base, "home")
        self.cells = os.path.join(self.base, "cells")
        os.makedirs(self.home)
        _ = [mp.delenv(k) for k in list(os.environ) if k.startswith("CCT_")]  # maybe none
        mp.setenv("HOME", self.home)
        mp.setenv("CCT_TEST_MODE", "1")
        mp.setenv("CCT_SECRET_CMD", "fake-secret get")
        write_own(self.home, CCT_CELL_REPORT_TO="desk-1")
        mp.setattr(secretprov, "own_home", lambda: self.home)
        mp.setattr(isolation, "CELLS_ROOT", self.cells)
        mp.setattr(isolation, "_not_human", lambda cfg, *a, **k: "")
        mp.setattr(humanproof, "strict", lambda: True)  # a proven human: no unproven warning
        mp.setattr(limits, "mem_total", lambda *a: 16 << 30)
        self.systemctl = []
        self.active = 0
        mp.setattr(outboxtimer, "systemctl", self._systemctl)
        self.patch(P.no_world_x, lambda d: d == "/home")

    def _systemctl(self, cfg, *args):
        self.systemctl.append(" ".join(args))
        return self.active if "is-active" in args else 0

    def patch(self, seam, value):
        self.mp.setattr(*seam, value)

    def cfg(self, **env):
        cfg = Config.from_env(
            {
                "HOME": self.home,
                "PATH": "/nonexistent",
                "USER": ME,
                "CCT_TEST_MODE": "1",
                "CCT_ROOT": f"{OPERATOR_HOME}/Agent",
                "CCT_PLUGINS": ",".join(PLUGINS),  # CCT_PLUGINS is a comma list
                "CCT_SECRET_CMD": "fake-secret get",
                **env,
            }
        )
        orgs.add_org_file(cfg, ORG)
        orgs.add_fleet(cfg, ORG, FLEET)
        load_plugins(cfg, self.mp)
        return cfg

    def migrate(self, fleet=FLEET):
        """The fleet cell as provisioned at its cell root."""
        root = os.path.join(self.cells, isolation.cell_slug(ORG, fleet))
        os.makedirs(os.path.join(root, "sock"), exist_ok=True)
        os.makedirs(os.path.join(root, "project"), exist_ok=True)
        return root

    def norm(self, text):
        """Replace everything that differs between hosts, users and runs."""
        # first: the interpreter may live inside the repo (the gate's .venv does)
        text = text.replace(shlex.quote(sys.executable), "<PYTHON>")
        text = text.replace(sys.executable, "<PYTHON>")
        for real, name in (
            (self.home, "<HOME>"),
            (self.cells, "<CELLS>"),
            (self.base, "<BASE>"),
            (str(REPO), "<REPO>"),
        ):
            text = text.replace(shlex.quote(real), name).replace(real, name)
        text = re.sub(r"\[Errno \d+\]", "[Errno N]", text)  # the numbers differ per platform
        text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ?", "<TIME>", text)
        text = re.sub(r"\d{4}-\d\d-\d\d", "<DATE>", text)
        text = re.sub(r"(for key |key=)[0-9a-f]{16}\b", r"\1<KEY>", text)  # a hash of the scripts
        return re.sub(r"\d{8}T\d{6}", "<STAMP>", text)


@pytest.fixture
def world(monkeypatch):
    w = World(monkeypatch)
    yield w
    for name in [m for m in sys.modules if m.startswith("cct_plugin_")]:
        del sys.modules[name]
    shutil.rmtree(w.base)


# ---- the golden store ---------------------------------------------------------------------------

CASES = {}


def case(name):
    def register(fn):
        assert name not in CASES
        CASES[name] = fn
        return fn

    return register


def compare(directory, name, text, regen):
    """Fail unless `directory/name` holds exactly `text`; with `regen`, write it and still fail."""
    path = directory / name
    if regen:
        directory.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        pytest.fail(f"regenerated {name}: rerun without {REGEN_VAR}")
    assert path.is_file(), f"missing golden {name}"
    assert text == path.read_bytes().decode(), f"golden {name} differs"


def manifest(directory):
    return sorted(p.name for p in directory.iterdir())


def dump(value):
    return json.dumps(value, indent=1, sort_keys=True, default=str) + "\n"


def err(fn, *args, **kwargs):
    with pytest.raises(CctError) as got:
        fn(*args, **kwargs)
    return f"error {got.value.exit_code}: {got.value}"


def printed(fn, *args, **kwargs):
    out, errs = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errs):
        rc = fn(*args, **kwargs)
    return f"rc {rc}\n{out.getvalue()}" + (
        f"--- stderr\n{errs.getvalue()}" if errs.getvalue() else ""
    )


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def mode_of(path):
    return oct(os.stat(path).st_mode & 0o777)


def iso(cfg, fleet="", **fields):
    kind, scope = ("fleet", fleet) if fleet else ("org", ORG)
    settings.set_value(cfg, kind, scope, "isolation", fields)


def net(cfg, mode, allow=(), fleet="", **more):
    kind, scope = ("fleet", fleet) if fleet else ("org", ORG)
    settings.set_value(cfg, kind, scope, "net", {"mode": mode, "allow": list(allow), **more})


def steps_text(steps):
    return "".join(f"### {title}\n{cmd}\n" for title, cmd in steps)


def without_enter(text):
    """The cct-enter script is compared by hash, never carried in a golden."""
    digest = hashlib.sha256(F.ENTER_SCRIPT.encode()).hexdigest()
    return text.replace(F.ENTER_SCRIPT, f"<ENTER_SCRIPT sha256={digest}>\n")


# ---- the container runner -----------------------------------------------------------------------

SECCOMP = {
    "defaultAction": "SCMP_ACT_ERRNO",
    "defaultErrnoRet": 38,
    "syscalls": [
        {"names": ["read", "write"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["bpf", "clone", "clone3", "unshare"], "action": "SCMP_ACT_ALLOW"},
        {"names": ["io_uring_setup", "openat", "keyctl"], "action": "SCMP_ACT_ALLOW"},
    ],
}


def seccomp_fixture(w, doc=SECCOMP, name="seccomp.json"):
    path = os.path.join(w.base, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(doc if isinstance(doc, str) else json.dumps(doc))
    w.patch(P.default_seccomp, path)
    return path


@case("runner_seccomp.txt")
def _seccomp(w):
    path = seccomp_fixture(w)
    out = [dump(F.seccomp_profile(path)), dump(F.seccomp_profile())]
    out.append(err(F.seccomp_profile, os.path.join(w.base, "absent.json")))
    for i, doc in enumerate(
        (
            "not json",
            [],
            {"defaultAction": "SCMP_ACT_ALLOW", "syscalls": []},
            {"syscalls": []},
            {"defaultAction": "SCMP_ACT_ERRNO", "syscalls": [{}]},
        )
    ):
        out.append(err(F.seccomp_profile, seccomp_fixture(w, doc, f"bad{i}.json")))
    return "\n".join(out) + "\n"


@case("runner_seccomp_file.txt")
def _seccomp_file(w):
    seccomp_fixture(w)
    cfg = w.cfg()
    w.migrate()
    out = []
    for org, fleet in (("", ""), (ORG, ""), (ORG, FLEET), (ORG, FLEET)):
        path = F.seccomp_profile_path(cfg, org, fleet)
        out.append(f"{path} mode {mode_of(path)}\n{read(path)}")
    return "".join(out)


@case("runner_run_argv.json")
def _run_argv(w):
    mount = os.path.join(w.base, "org")
    for sub in (".git/hooks", "proj/.git/hooks", ".hidden/.git/hooks", "plain"):
        os.makedirs(os.path.join(mount, sub))
    lim = {"mem_max": 4 << 30, "pids": 512, "cpu_quota": 150}
    user = F.user_of(ORG)
    home = f"/home/{user}"
    base = (user, f"{OPERATOR_HOME}/Agent/{ORG}", home)
    return dump(
        {
            "minimal": F.run_argv(*base, {}, sockdir="/srv/sock"),
            "limits": F.run_argv(*base, lim, image="img", sockdir="/srv/sock"),
            "hardened": F.run_argv(
                user, mount, home, lim, sockdir="/srv/sock", seccomp="/srv/seccomp.json"
            ),
            "model_fwd": F.run_argv(*base, {}, sockdir="/srv/sock", model_fwd="127.0.0.1:18793"),
            "root_tools_devices": F.run_argv(
                *base,
                lim,
                sockdir="/srv/sock",
                seccomp="/srv/seccomp.json",
                root=True,
                tools=["media", "build"],
                devices=["/dev/ttyACM0", "/dev/ttyACM1"],
                transmit="full",
            ),
            "hook_overlays": F.hook_overlays(mount),
            "hook_overlays_absent": F.hook_overlays(os.path.join(w.base, "none")),
        }
    )


@case("runner_run_argv_errors.txt")
def _run_argv_errors(w):
    ok = ("u", "/srv/org", "/home/u", {})
    return (
        "\n".join(
            [
                err(F.run_argv, "u", "rel/path", "/home/u", {}),
                err(F.run_argv, "u", "/srv/org", "/home/../u", {}),
                err(F.run_argv, *ok, sockdir="/srv/so ck"),
                err(F.run_argv, *ok, sockdir="/srv/s", seccomp="x"),
                err(F.run_argv, *ok, sockdir="/srv/s", tools=["nope"]),
                err(F.run_argv, *ok, sockdir="/srv/s", model_fwd="192.0.2.1:80"),
                err(F.run_argv, *ok, sockdir="/srv/s", transmit="all"),
                err(F.run_argv, *ok, sockdir="/srv/s", devices=["/dev/a b"]),
                err(F.enter_argv, "u", "n", "rel", ["opencode"]),
            ]
        )
        + "\n"
    )


@case("runner_enter_argv.json")
def _enter_argv(w):
    return dump(
        {
            "opencode": F.enter_argv(
                F.user_of(ORG), AGENT, "/srv/p", ["/usr/bin/opencode", "-m", "a/b", "x y"]
            ),
            "claude": F.enter_argv(F.user_of(ORG), AGENT, "/srv/p", ["claude"]),
        }
    )


@case("runner_exec.json")
def _exec(w):
    calls = []

    def fake(cmd, **kwargs):
        env = kwargs.pop("env")
        calls.append({"cmd": cmd, "kwargs": kwargs, "env_is_child_env": env == cfg.child_env()})
        if cmd[-1] == "boom":
            raise OSError("no sudo here")
        return containerrunner.subprocess.CompletedProcess(cmd, 0, "", "")

    w.patch(P.subprocess_run, fake)
    cfg = w.cfg(CCT_TEST_CONTAINER_HOP="/fake/hop")
    F.exec_hop(cfg, ["sudo", "-n", "true"])
    failed = F.exec_hop(cfg, ["boom"])
    refused = err(F.exec_hop, w.cfg(), ["sudo"])
    return dump({"calls": calls, "failed": [failed.returncode, failed.stderr], "no_hop": refused})


def launch_world(w, **env):
    """A cfg plus the recorders `prepare` needs; no host, broker or proxy is touched."""
    seen = {"ensure": [], "hops": [], "lockdown": []}
    rc = {"rc": 0, "stderr": ""}
    w.patch(P.broker_ensure, lambda cfg, org, fleet="": seen["ensure"].append([org, fleet]))

    def hop(cfg, cmd):
        seen["hops"].append(cmd)
        return containerrunner.subprocess.CompletedProcess(cmd, rc["rc"], "", rc["stderr"])

    w.patch(P.exec_hop, hop)
    w.patch(P.lockdown, lambda cfg, paths: seen["lockdown"].append(paths))
    seccomp_fixture(w)
    cfg = w.cfg(CCT_RUNNER_CONTAINER="on", **env)
    return cfg, seen, rc


def grant_devices(cfg, w, paths=("/dev/null",), transmit="full", marker=None):
    settings.set_value(cfg, "fleet", FLEET, "devices", {"paths": list(paths), "transmit": transmit})
    root = w.migrate()
    with open(os.path.join(root, "devices"), "w", encoding="utf-8") as fh:
        fh.write(marker or "# invented\n\n/dev/null\ntransmit=full\n")


@case("runner_prepare.json")
def _prepare(w):
    cfg, seen, rc = launch_world(w, CCT_SANDBOX_ORGS=ORG)
    runner = F.ContainerRunner(cfg)
    out = {}
    runner.prepare(ORG, "")  # the whole-org cell (legacy sandbox org)
    out["org_cell"] = seen["hops"][-1]
    cfg = w.cfg(CCT_RUNNER_CONTAINER="on")  # no legacy sandbox org: the fleet has its own cell
    runner = F.ContainerRunner(cfg)
    iso(cfg, FLEET, state="on", model="local", root=True, tools=["build", "sqlite"])
    grant_devices(cfg, w)
    runner.prepare(ORG, FLEET)
    out["fleet_cell"] = seen["hops"][-1]
    rc.update(rc=66, stderr="  recreate it  ")
    out["failed"] = err(runner.prepare, ORG, FLEET)
    out["ensure"], out["lockdown"] = seen["ensure"], seen["lockdown"]
    return dump(out)


@case("runner_prepare_plain.json")
def _prepare_plain(w):
    cfg, seen, _rc = launch_world(w)
    settings.set_value(cfg, "org", ORG, "runner", {"kind": "container"})
    F.ContainerRunner(cfg).prepare(ORG, FLEET)  # no sandbox model: no seccomp, the org's cell
    return dump(seen)


@case("runner_wrap.json")
def _wrap(w):
    cfg, _seen, _rc = launch_world(w, CCT_SANDBOX_ORGS=ORG)
    runner = F.ContainerRunner(cfg)
    argv = ["/opt/bin/opencode", "--continue"]
    orgdir = f"{OPERATOR_HOME}/Agent/{ORG}"
    out = {"org_cell": runner.wrap(argv, AGENT, ORG, "", f"{orgdir}/p")}
    runner.confine(ORG, "", "/anywhere")
    cfg = w.cfg(CCT_RUNNER_CONTAINER="on", CCT_SANDBOX_LOCAL="192.0.2.10:8080")
    runner = F.ContainerRunner(cfg)
    iso(cfg, FLEET, state="on", model="local", project="proj")
    w.migrate()
    link = f"{orgdir}/proj"
    out["fleet_cell"] = runner.wrap(argv, AGENT, ORG, FLEET, link)
    out["fleet_cell_sub"] = runner.wrap(["claude"], AGENT, ORG, FLEET, f"{link}/deep")
    out["fleet_cell_elsewhere"] = runner.wrap(["claude"], AGENT, ORG, FLEET, "/srv/other")
    runner.confine(ORG, FLEET, link)
    runner.confine(ORG, FLEET, f"{link}/deep")
    out["confine_outside"] = err(runner.confine, ORG, FLEET, "/srv/other")
    out["confine_no_cwd"] = err(runner.confine, ORG, FLEET, "")
    out["cell_view"] = F.cell_view(cfg, FLEET, link)
    out["cell_view_off"] = F.cell_view(w.cfg(), FLEET, link)
    return dump(out)


@case("runner_listing.txt")
def _listing(w):
    cfg = w.cfg(CCT_RUNNER_CONTAINER="on")
    orgs.add_org_file(cfg, "plain")
    orgs.add_fleet(cfg, ORG, "vault")
    out = [printed(F.set_runner, cfg, "set-runner", [ORG, "container"], "", False)]
    out.append(printed(F.set_runner, cfg, "set-runner", [ORG, "scope"], "vault", False))
    net(cfg, "allowlist", ["api.example.com:443"])
    iso(cfg, FLEET, state="on", model="openrouter")
    net(cfg, "full", ["127.0.0.1:18793"], fleet=FLEET)
    out.append(printed(F.runner_command, cfg, "runner", [], "", False))
    out.append(printed(F.runner_command, cfg, "runner", [ORG], "", False))
    out.append(printed(F.runner_command, cfg, "runner", [], "", True))
    out.append(dump([F.summary(cfg, ORG), F.summary(cfg, "plain")]))
    out.append(dump(F.profiles(cfg)))
    off = w.cfg()
    out.append(printed(F.set_runner, off, "set-runner", [ORG, "container"], "", False))
    out.append(printed(F.set_runner, off, "set-runner", [ORG, "clear"], "", False))
    return "".join(out)


@case("runner_refusals.txt")
def _refusals(w):
    cfg = w.cfg()
    out = [F.refusal(cfg, "opencode", ORG)]
    settings.set_value(cfg, "org", ORG, "runner", {"kind": "container"})
    out.append(F.refusal(cfg, "opencode", ORG, FLEET))
    on = w.cfg(CCT_RUNNER_CONTAINER="on")
    out.append(F.refusal(on, "codex", ORG))
    out.append(F.refusal(on, "opencode", ORG))
    return "\n".join(out) + "\n"


@case("runner_devices.txt")
def _devices(w):
    cfg = w.cfg()
    w.patch(P.lockdown, lambda cfg, paths: None)
    out = [dump(F.devices_spec(cfg, ORG, FLEET)), dump(F.devices_marker(cfg, ORG, FLEET))]
    settings.set_value(cfg, "fleet", FLEET, "devices", {"paths": [7]})
    out.append(err(F.devices_spec, cfg, ORG, FLEET))
    settings.set_value(cfg, "fleet", FLEET, "devices", {"paths": ["/dev/null"]})
    out.append(err(F.devices_spec, cfg, ORG, FLEET))  # no marker
    grant_devices(cfg, w)
    out.append(dump(F.devices_spec(cfg, ORG, FLEET)))
    out.append(dump(F.devices_marker(cfg, ORG, FLEET)))
    out.append(dump(F.devices_rows(cfg)))
    grant_devices(cfg, w, marker="/dev/null\n")
    out.append(err(F.devices_spec, cfg, ORG, FLEET))  # transmit differs
    grant_devices(cfg, w, marker="transmit=loud\n")
    out.append(err(F.devices_marker, cfg, ORG, FLEET))
    grant_devices(cfg, w, marker="relative\n")
    out.append(err(F.devices_marker, cfg, ORG, FLEET))
    grant_devices(cfg, w, paths=["/dev/cg-absent"], marker="/dev/cg-absent\ntransmit=full\n")
    out.append(err(F.devices_spec, cfg, ORG, FLEET))
    return "\n".join(out) + "\n"


@case("runner_lockdown.txt")
def _lockdown(w):
    cfg = w.cfg()
    out = [err(F.lockdown, cfg, ["/dev/null"])]
    plugins._loaded.add("devices")
    w.mp.delitem(sys.modules, "cct_plugin_devices.lockdown", raising=False)
    out.append(err(F.lockdown, cfg, ["/dev/null"]))
    res = SimpleNamespace(ok=True, warns=["invented warning"], fails=[])
    w.mp.setitem(sys.modules, "cct_plugin_devices.lockdown", SimpleNamespace(check=lambda p: res))
    out.append(printed(F.lockdown, cfg, ["/dev/null"]))
    res.ok, res.warns, res.fails = False, [], ["first", "second"]
    out.append(err(F.lockdown, cfg, ["/dev/null"]))
    return "\n".join(out) + "\n"


# ---- the sandbox model --------------------------------------------------------------------------

MODEL_ENVS = {
    "openrouter": {},
    "local": {"CCT_SANDBOX_LOCAL": "192.0.2.10:8080"},
    "custom": {
        "CCT_SANDBOX_OR_MODEL": "vendor/model-a",
        "CCT_SANDBOX_LOCAL_MODEL": "model-b",
        "CCT_SANDBOX_LOCAL": "192.0.2.10:8080",
    },
}


# ---- provisioning -------------------------------------------------------------------------------


def fake_env(files=None, have=(), outs=None, exist=(), uids=()):
    table = {"/etc/passwd": "", "/etc/subuid": "", "/etc/subgid": "", **(files or {})}
    outs = outs or {}
    return F.Env(
        which=lambda t: f"/usr/bin/{t}" if t in have else None,
        read=table.get,
        exists=lambda p: p in exist,
        out=lambda argv: outs.get(" ".join(argv)),
        uids=lambda: set(uids),
    )


def ready_env(slug, builder=True, enter_ok=True):
    user = F.user_of(slug)
    outs = {
        "podman --version": "podman version 4.9.3\n",
        f"getent passwd {user}": f"{user}:x:60001:60001::/home/{user}:/usr/sbin/nologin",
        f"id -nG {user}": user,
    }
    exist = {
        f"/var/lib/systemd/linger/{user}",
        "/etc/systemd/system/user@.service.d/cct-delegate.conf",
        f"/etc/sudoers.d/cct-org-{slug}",
    }
    if builder:
        script = F.IMG_BUILDER_SCRIPT
        outs.update(
            {
                f"getent passwd {F.IMG_BUILDER}": "x",
                f"stat -c %u {script}": "0\n",
                f"stat -c %a {script}": "755\n",
                f"stat -c %F {script}": "regular file\n",
            }
        )
        exist.add(F.IMG_BUILDER_SUDOERS)
    files = {"/etc/subuid": f"{user}:200000:65536\n", "/etc/subgid": f"{user}:200000:65536\n"}
    if builder:
        files[script] = (REPO / "etc" / "imgbuild" / "cct-image-publish").read_text()
    if enter_ok:
        files[F.ENTER] = f"# cct-enter {F.ENTER_VERSION}\n"
        files[F.LOCKDOWN_HELPER] = F.LOCKDOWN_TAG
    have = ("podman", "newuidmap", "newgidmap", "crun", "pasta")
    return fake_env(files=files, have=have, outs=outs, exist=exist)


def script_world(w, **env):
    w.patch(P.org_agent_files, lambda: dict(FILES))
    w.patch(P.refuse_dev_tree, lambda cfg: None)
    return w.cfg(**env)


def run_provision(cfg, argv, env):
    out = io.StringIO()
    text = printed(F.provision_run, cfg, argv, out, env, ME)
    return without_enter(text + out.getvalue())


@case("provision_org_empty_host.sh")
def _org_empty(w):
    cfg = script_world(w)
    return run_provision(cfg, [ORG, "--script"], fake_env())


@case("provision_org_report.txt")
def _org_report(w):
    cfg = script_world(w, CCT_RUNNER_KEY="invented_provider_key")
    w.mp.setenv("CCT_RUNNER_KEY", "invented_provider_key")
    return run_provision(cfg, [ORG], fake_env()) + run_provision(cfg, [ORG, "--probe"], fake_env())


@case("provision_org_ready.sh")
def _org_ready(w):
    cfg = script_world(w)
    return run_provision(cfg, [ORG, "--script"], ready_env(ORG, builder=False))


@case("provision_fleet_cell.sh")
def _fleet_cell(w):
    cfg = script_world(
        w,
        CCT_SANDBOX_FETCH_ADDR="198.51.100.7:9000",
        CCT_SANDBOX_FETCH_KEY="invented_fetch_key",
    )
    iso(cfg, FLEET, state="on", model="openrouter", fetch=True, root=True, tools=["sqlite"])
    slug = isolation.cell_slug(ORG, FLEET)
    return run_provision(cfg, [ORG, "--fleet", FLEET, "--script"], fake_env()) + run_provision(
        cfg, [ORG, "--fleet", FLEET, "--script"], ready_env(slug)
    )


@case("provision_teardown.sh")
def _teardown(w):
    cfg = script_world(w)
    org = run_provision(cfg, [ORG, "--teardown"], fake_env())
    fleet = run_provision(cfg, [ORG, "--fleet", FLEET, "--teardown"], fake_env())
    under_deny = F.teardown_steps(ORG, f"/mnt/data/{ORG}", ME)
    return org + fleet + steps_text(under_deny)


@case("provision_probe.txt")
def _probes(w):
    user = F.user_of(ORG)
    shared = fake_env(
        files={
            "/etc/subuid": f"{user}:200000:65536\nother:210000:65536\n",
            "/etc/subgid": f"{user}:200000:65536\n",
            "/proc/sys/kernel/apparmor_restrict_unprivileged_userns": "1\n",
            "/proc/sys/user/max_user_namespaces": "100\n",
            F.ENTER: "# cct-enter v1\n",
        },
        have=("podman", "crun"),
        outs={
            "podman --version": "podman version 3.4.0",
            f"getent passwd {user}": f"{user}:x:1001:1001::/home/{user}:/bin/sh",
            f"id -nG {user}": f"{user} docker sudo",
            f"getent passwd {F.IMG_BUILDER}": "x",
        },
        uids=(1001,),
    )
    out = []
    for label, env in (
        ("empty", fake_env()),
        ("broken", shared),
        ("ready", ready_env(ORG)),
        ("stale helper", ready_env(ORG, enter_ok=False)),
    ):
        checks = F.probe(ORG, env)
        out.append(f"== {label}\n")
        out += [f"{c.status} {c.name}: {c.detail}\n" for c in checks]
        if label == "broken":
            steps = F.plan(ORG, f"/srv/orgs/{ORG}", checks, ME, 300000, 60002, "/srv/sock/x")
            out.append(steps_text(steps))
    return without_enter("".join(out))


@case("provision_script_and_errors.txt")
def _script_and_errors(w):
    cfg = w.cfg(CCT_ROOT=os.path.join(w.base, "agents"))
    steps = [("one", "true"), ("two 'quoted'", "false")]
    out = [F.script(ORG, steps), F.script(ORG, steps, FLEET, probe=False)]
    out.append(err(F.refuse_dev_tree, cfg))
    for argv in ([], [ORG, "--fleet"], [ORG, "--script", "--probe"], ["0" * 40]):
        out.append(err(F.provision_run, cfg, argv, io.StringIO(), fake_env(), ME))
    return "\n".join(out) + "\n"


@case("provision_image.txt")
def _image(w):
    tools_rows = ([], ["build"], ["flipper", "sqlite", "build", "media"])
    out = {}
    for tools in tools_rows:
        out[",".join(tools) or "-"] = {
            "key": toolscatalog.image_key(tools, FILES),
            "args_file": F.builder_args_file(tools),
            "build": toolscatalog.build_command(F.user_of(ORG), tools),
        }
    return dump(out)


@case("provision_hashes.txt")
def _hashes(w):
    publish = (REPO / "etc" / "imgbuild" / "cct-image-publish").read_bytes()
    return dump(
        {
            "enter_script_sha256": hashlib.sha256(F.ENTER_SCRIPT.encode()).hexdigest(),
            "builder_script_sha256": hashlib.sha256(publish).hexdigest(),
            "paths": [
                F.ENTER,
                F.ENTER_VERSION,
                F.LOCKDOWN_HELPER,
                F.LOCKDOWN_TAG,
                F.IMAGE_ARCHIVE_ROOT,
                F.IMG_BUILDER,
                F.IMG_BUILDER_SCRIPT,
                F.IMG_BUILDER_SUDOERS,
                F.IMG_BUILDER_STAGE,
            ],
            "lockdown_source": str(F.lockdown_src()),
        }
    )


# ---- helpers shared with sbie -------------------------------------------------------------------


@case("shared_files.txt")
def _shared_files(w):
    path = os.path.join(w.base, "sub", "budget.json")
    budget = F.Budget(path, 2, 100)
    out = [repr(budget.charge(60)), repr(budget.charge(60)), repr(budget.charge(40))]
    out += [repr(budget.charge(0)), read(path)]
    log = os.path.join(w.base, "x.log")
    out.append(repr(F.rotate(log)))
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("line\n")
    out.append(repr(F.rotate(log)))
    made = F.rotate(log, 1)
    with __import__("gzip").open(made, "rt", encoding="utf-8") as fh:
        out.append(f"{made}: {fh.read()}")
    out.append(dump(sorted(os.listdir(w.base))))
    return "\n".join(out) + "\n"


# ---- the egress broker --------------------------------------------------------------------------


@case("egress_rules.json")
def _egress_rules(w):
    entries = ["api.example.com:443", "*.wild.example.com:443", "192.0.2.5:80", "127.0.0.1:9000"]
    addrs = [
        "93.184.216.34",
        "127.0.0.1",
        "169.254.1.1",
        "192.0.2.5",
        "::ffff:127.0.0.1",
        "ff02::1",
    ]
    asked = [
        ("api.example.com", 443, ["93.184.216.34"]),
        ("API.example.com.", 443, addrs),
        ("api.example.com", 80, ["93.184.216.34"]),
        ("api.example.com", 443, ["127.0.0.1"]),
        ("api.example.com", 443, []),
        ("a.wild.example.com", 443, ["93.184.216.34"]),
        ("wild.example.com", 443, ["93.184.216.34"]),
        ("192.0.2.5", 80, ["192.0.2.5"]),
        ("127.0.0.1", 9000, ["127.0.0.1"]),
        ("127.0.0.1", 9001, ["127.0.0.1"]),
        ("other.example.org", 443, ["93.184.216.34"]),
        ("169.254.1.1", 80, ["169.254.1.1"]),
    ]
    out = {}
    for m in ("none", "allowlist", "full", "bogus"):
        st = {"mode": m, "allow": entries}
        out[m] = [[h, p, *F.decide(st, h, p, a)] for h, p, a in asked]
        out[m + "_exceptions"] = F.exceptions(st)
    out["parse_allow"] = [F.parse_allow(" API.Example.com:443 ")] + [
        err(F.parse_allow, x) for x in ("nohost", "a:0", "a b:1", ":1")
    ]
    out["parse_literal"] = [F.parse_literal("192.0.2.1:8"), err(F.parse_literal, "a.example:8")]
    cfg = w.cfg(CCT_BOXPROXY_ADDR="127.0.0.1:5000")
    out["idle"] = [
        F.idle_for(cfg, *a) for a in (("127.0.0.1", 5000), ("127.0.0.1", 18796), ("x", 1))
    ]
    out["idle_default"] = F.idle_for(w.cfg(), "127.0.0.1", 18796)
    out["effective_unset"] = F.effective_net(cfg, ORG)
    net(cfg, "web-vpn", ["a.example:1"], ports=[443, 25, 80, "x", 70000])
    out["effective_web_vpn"] = F.effective_net(cfg, ORG)
    net(cfg, "junk", [1, "a.example:1"], fleet=FLEET)
    out["effective_junk"] = F.effective_net(cfg, ORG, FLEET)
    return dump(out)


@case("egress_paths.json")
def _egress_paths(w):
    cfg = w.cfg()

    def paths():
        return {
            f"{fleet or '-'}": [
                fn(cfg, ORG, fleet)
                for fn in (
                    F.sock_dir,
                    F.sock_path,
                    F.log_path,
                    F.budget_path,
                    F.req_path,
                    F.guard_state_path,
                )
            ]
            for fleet in ("", FLEET, "A Very Long Fleet Name Indeed")
        }

    old = paths()
    w.migrate()
    iso(cfg, FLEET, state="on", rate=5, down=1024)
    return dump({"old": old, "migrated": paths(), "limits": F.limits_of(cfg, ORG, FLEET)})


@case("egress_set_net.txt")
def _set_net(w):
    cfg = w.cfg()
    orgs.add_org_file(cfg, "plain")
    out = []

    def cmd(sub, rest, fleet="", as_json=False):
        try:
            out.append(printed(F.net_command, cfg, sub, rest, as_json, fleet))
        except CctError as e:
            out.append(f"error {e.exit_code}: {e}\n")

    for rest in (
        [ORG, "allowlist", "allow=@pkg-mirrors,@git-mirrors,API.example.com:443"],
        [ORG, "allowlist"],
        [ORG, "full", "allow=127.0.0.1:18793"],
        [ORG, "full", "allow=name.example:1"],
        [ORG, "allowlist", "allow=@nope"],
        [ORG, "allowlist", "allow="],
        [ORG, "none", "ports=80"],
        [ORG, "none", "bad=1"],
        [ORG, "none", "allow"],
        ["nope", "none"],
        [ORG],
    ):
        cmd("set-net", rest)
        out.append(dump(settings.stored(cfg, "org", ORG, "net")))
    for rest in (
        [ORG, "web-vpn", "ports=443,80,8443"],
        [ORG, "web-vpn"],
        [ORG, "web-vpn", "ports=25"],
        [ORG, "web-vpn", "ports=x"],
        ["plain", "web-vpn"],
    ):
        cmd("set-net", rest, FLEET if rest[0] == ORG else "")
        out.append(dump(settings.stored(cfg, "fleet", FLEET, "net")))
    net(cfg, "full", ["127.0.0.1:18793"])
    cmd("net", [])
    cmd("net", [ORG], FLEET)
    cmd("net", [], as_json=True)
    cmd("net", ["nope"])
    net(cfg, "allowlist", ["a.example:443"])
    budget = F.budget_path(cfg, ORG)
    os.makedirs(os.path.dirname(budget), exist_ok=True)
    with open(budget, "w", encoding="utf-8") as fh:
        json.dump({"day": time.strftime("%Y-%m-%d", time.gmtime()), "down": 3 << 30, "up": 5}, fh)
    cmd("net", [ORG])
    return "".join(out)


def ask(path, head, then=b""):
    """One client of the broker: send `head`, read the answer, optionally talk, read to the end."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(path)
        s.sendall(head)
        got = s.recv(65536)
        if then and got.startswith(b"HTTP/1.1 200 Connection"):
            s.sendall(then)
        with contextlib.suppress(ConnectionError):
            while chunk := s.recv(65536):
                got += chunk
    return got.decode("latin-1")


def echo_peer(heard, reply):
    """A connected socket whose far end records what arrives, answers `reply` and closes.

    `heard` keeps the order the peers were MADE in, whichever thread reads first.
    """
    near, far = socket.socketpair()
    slot = len(heard)
    heard.append(None)

    def serve():
        far.settimeout(10)
        with contextlib.suppress(OSError):
            heard[slot] = far.recv(65536).decode("latin-1")
            far.sendall(reply)
        far.close()

    threading.Thread(target=serve, daemon=True).start()
    return near


def all_heard(heard):
    wait_for(lambda: None not in heard, interval=0.01, desc="every peer to be read")
    return heard


def lines_of(path, count):
    wait_for(
        lambda: os.path.isfile(path) and len(read(path).splitlines()) >= count,
        interval=0.01,
        desc=f"{count} lines in {path}",
    )
    return read(path).splitlines()


@contextlib.contextmanager
def broker(cfg, w, **kwargs):
    path = os.path.join(w.base, "b.sock")
    srv = F.Broker(path, cfg, ORG, **kwargs)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield path, srv
    finally:
        srv.shutdown()
        thread.join()
        srv.server_close()


@case("egress_broker_traffic.txt")
def _broker_traffic(w):
    cfg = w.cfg()
    heard, dialled = [], []

    def connect(addr, port):
        dialled.append([addr, port])
        if addr == "93.184.216.35":
            raise OSError("refused")
        return echo_peer(heard, b"pong")

    names = {"ok.example.com": ["93.184.216.34"], "down.example.com": ["93.184.216.35"]}
    net(cfg, "allowlist", ["ok.example.com:443", "down.example.com:443", "lo.example.com:443"])
    got = []
    with broker(cfg, w, resolve=lambda h, p: names.get(h, ["127.0.0.1"]), connect=connect) as (
        path,
        _srv,
    ):
        got.append(["mode", mode_of(path)])
        for head, then in (
            (b"CONNECT ok.example.com:443 HTTP/1.1\r\nHost: x\r\n\r\n", b"ping"),
            (b"CONNECT down.example.com:443 HTTP/1.1\r\n\r\n", b""),
            (b"CONNECT lo.example.com:443 HTTP/1.1\r\n\r\n", b""),
            (b"CONNECT other.example.com:443 HTTP/1.1\r\n\r\n", b""),
            (b"CONNECT bad HTTP/1.1\r\n\r\n", b""),
            (b"GET http://ok.example.com/ HTTP/1.1\r\n\r\n", b""),
        ):
            got.append(ask(path, head, then))
            lines_of(F.log_path(cfg, ORG), len(got) - 1)
        reqs = lines_of(F.req_path(cfg, ORG), 4)
        net(cfg, "none")
        got.append(ask(path, b"CONNECT ok.example.com:443 HTTP/1.1\r\n\r\n"))
    return dump(
        {
            "answers": got,
            "heard": all_heard(heard),
            "dialled": dialled,
            "log": read(F.log_path(cfg, ORG)).splitlines(),
            "requests": [json.loads(r) for r in reqs],
            "request_log_mode": mode_of(F.req_path(cfg, ORG)),
        }
    )


@case("egress_broker_web_vpn.txt")
def _broker_web_vpn(w):
    cfg = w.cfg()
    heard, asked = [], []

    class Vpn:
        def open(self, host, port, ports):
            asked.append(["open", host, port, ports])
            if host == "frozen.example.com":
                raise F.UpstreamError(503, "vpn exit not verified: invented", "vpn-frozen")
            reply = b"HTTP/1.1 200 OK\r\n\r\nbody"
            if host == "switch.example.com":
                reply = b"HTTP/1.1 101 Switching\r\n\r\n"
            return "93.184.216.34", echo_peer(heard, reply)

        def local(self, svc):
            asked.append(["local", svc])
            if svc == "report":
                raise F.UpstreamError(503, "report relay down", "report-down")
            return echo_peer(heard, b"local")

    net(cfg, "web-vpn", ["127.0.0.1:18793", "127.0.0.1:8192"], ports=[80, 443])
    got = []
    with broker(cfg, w, vpn=Vpn()) as (path, _srv):
        for head, then in (
            (
                b"GET http://site.example.com/p?q=1 HTTP/1.1\r\nHost: evil\r\n"
                b"Proxy-Authorization: x\r\nAccept: */*\r\n\r\n",
                b"",
            ),
            (
                b"GET http://switch.example.com/ws HTTP/1.1\r\nUpgrade: websocket\r\n\r\n",
                b"",
            ),
            (b"GET http://refused.example.com/ws HTTP/1.1\r\nUpgrade: ws\r\n\r\n", b""),
            (b"GET https://site.example.com/ HTTP/1.1\r\n\r\n", b""),
            (b"CONNECT site.example.com:80 HTTP/1.1\r\n\r\n", b""),
            (b"GET http://site.example.com:443/ HTTP/1.1\r\n\r\n", b""),
            (b"CONNECT frozen.example.com:443 HTTP/1.1\r\n\r\n", b""),
            (b"CONNECT site.example.com:443 HTTP/1.1\r\n\r\n", b"plain text"),
            (b"CONNECT 127.0.0.1:18793 HTTP/1.1\r\n\r\n", b"hello"),
            (b"CONNECT 127.0.0.1:8192 HTTP/1.1\r\n\r\n", b""),
        ):
            got.append(ask(path, head, then))
            lines_of(F.req_path(cfg, ORG), len(got))
    reqs = lines_of(F.req_path(cfg, ORG), len(got))
    return dump(
        {
            "answers": got,
            "heard": all_heard(heard),
            "asked": asked,
            "log": read(F.log_path(cfg, ORG)).splitlines(),
            "requests": [json.loads(r) for r in reqs],
        }
    )


@case("egress_ensure.json")
def _ensure(w):
    cfg = w.cfg()
    spawned, alive = [], []
    w.mp.setattr(lifecycle, "_spawn_detached", lambda argv, env: spawned.append([argv, env]))
    w.patch(P.broker_alive, lambda path: bool(alive and alive.pop(0)))
    out = {}
    w.mp.setattr(egressbroker.time, "sleep", lambda s: None)
    for fleet in ("", FLEET):
        alive[:] = [False, False, True]
        F.ensure(cfg, ORG, fleet)
    alive[:] = [True]
    F.ensure(cfg, ORG)  # already answering: nothing is spawned
    for argv, env in spawned:
        out.setdefault("spawned", []).append(
            {"argv": argv, "env_extra": {k: v for k, v in env.items() if k not in cfg.child_env()}}
        )
        assert env["CCT_DIR"] == cfg.cct_dir
    out["never_up"] = err(F.ensure, cfg, ORG)
    net(cfg, "web-vpn", ports=[443])
    out["web_vpn_without_unit"] = err(F.ensure, cfg, ORG)
    unit = os.path.join(w.home, ".config", "systemd", "user", F.egress_unit_name(cfg, ORG))
    os.makedirs(os.path.dirname(unit))
    with open(unit, "w", encoding="utf-8") as fh:
        fh.write("invented")
    alive[:] = [False, True]
    F.ensure(cfg, ORG)
    out["unit_started"] = w.systemctl
    out["unit_never_up"] = err(F.ensure, cfg, ORG)
    marker = os.path.join(cfg.cct_dir, "egress-unit", f"{ORG}.disabled")
    os.makedirs(os.path.dirname(marker))
    with open(marker, "w", encoding="utf-8") as fh:
        fh.write("")
    out["disabled"] = err(F.ensure, cfg, ORG)
    return dump(out)


@case("egress_limits.json")
def _limits(w):
    path = os.path.join(w.base, "l", "budget.json")
    clock = [1000.0]
    records = []
    lim = {"rate": 3, "hostrate": 2, "conns": 2, "down": 100, "up": 50}
    one = F.Limits(path, "cell", records.append, lambda: clock[0], lambda: 90000.0)
    out = []
    held = []
    for host in ("a.example.com", "b.example.com", "c.example.org"):
        t = one.admit(host, 443, lim)
        out.append([t.code, t.why, t.retry])
        held.append(t)
    held[0].close()
    for host in ("x.example.com/secret?t=1", "d.example.org", "e.example.net"):
        t = one.admit(host, 443, lim)
        out.append([t.code, t.why, t.retry])
        t.close()
    clock[0] += 600
    t = one.admit("f.example.com", 443, lim)
    out.append([t.charge(40, True), t.charge(20, True), t.charge(200, False), t.expired()])
    t.close()
    held[1].close()
    t = one.admit("g.example.com", 443, lim)
    out.append([t.code, t.why, t.retry])
    t.close()
    return dump(
        {
            "decisions": out,
            "records": records,
            "budget_file": json.loads(read(path)),
            "names": [
                F.clean_host(" A.Example.COM:1/p "),
                *(F.registrable(h) for h in ("a.b.example.com", "x.bbc.co.uk", "192.0.2.9", "one")),
            ],
        }
    )


@case("egress_httpfwd.txt")
def _httpfwd(w):
    out = []
    ok = b"\r\n"
    asked = [
        ("GET", "http://example.com/a?b=1", "HTTP/1.1", [b"Accept: */*\r\n", b"Host: liar\r\n"]),
        (
            "GET",
            "http://example.com:8080",
            "HTTP/1.0",
            [b"Keep-Alive: 1\r\n", b"Connection: x\r\n"],
        ),
        ("GET", "http://example.com?q=1", "HTTP/1.1", [b"Proxy-Foo: 1\n"]),
        ("POST", "http://example.com#f", "HTTP/1.1", [b"Content-Length: 3\r\n"]),
        ("GET", "http://example.com/", "HTTP/1.1", [b"Upgrade: ws\r\n"]),
        ("GET", "https://example.com/", "HTTP/1.1", []),
        ("GET", "/relative", "HTTP/1.1", []),
        ("GET", "http://u@example.com/", "HTTP/1.1", []),
        ("GET", "http://example.com:0/", "HTTP/1.1", []),
        ("get", "http://example.com/", "HTTP/1.1", []),
        ("GET", "http://example.com/\x7f", "HTTP/1.1", []),
        ("GET", "http://example.com/", "HTTP/1.1", [b"Host: a\r\n", b"Host: b\r\n"]),
        ("GET", "http://example.com/", "HTTP/1.1", [b"bad header\r\n"]),
        ("GET", "http://example.com/", "HTTP/1.1", [b"A: \x00\r\n"]),
        ("GET", "http://example.com/", "HTTP/1.1", [b"A: long"]),
        (
            "GET",
            "http://example.com/",
            "HTTP/1.1",
            [b"Content-Length: 1\r\n", b"Transfer-Encoding: chunked\r\n"],
        ),
        ("GET", "http://example.com/", "HTTP/1.1", [b"Transfer-Encoding: gzip\r\n"]),
        ("GET", "http://example.com/", "HTTP/1.1", [b"Content-Length: x\r\n"]),
    ]
    for method, target, version, headers in asked:
        try:
            got = F.rewrite(ok, [method, target, version], headers)
            out.append(f"{got.host}:{got.port} {got.method} upgrade={got.upgrade} {got.head!r}")
        except F.FwdError as e:
            out.append(f"{e.code} {e.why} [{e.target}]")
    with pytest.raises(F.FwdError) as cut:
        F.rewrite(b"no newline", ["GET", "http://example.com/", "HTTP/1.1"], [])
    out.append(f"{cut.value.code} {cut.value.why}")
    out.append(repr([F.tls_start(x) for x in (b"", b"G", b"\x16", b"\x16\x03", b"\x16\x04")]))
    return "\n".join(out) + "\n"


@case("egress_vpnrules.json")
def _vpnrules(w):
    hosts = [
        "example.com",
        "Example.com.",
        "router",
        "a.lan",
        "x.ts.net",
        "127.1",
        "bad_name.com",
        "[::1]",
        "93.184.216.34",
        "127.0.0.1",
        "169.254.0.1",
        "b\u00fccher.de",
    ]
    home, exit_ = ["93.184.216.1"], ["93.184.216.2"]
    answers = {
        "public": ["93.184.216.34", "93.184.216.33"],
        "mixed": ["93.184.216.34", "127.0.0.1"],
        "v6": ["2606:4700::1"],
        "none": [],
        "junk": ["nope"],
        "home": ["93.184.216.1"],
        "exit": ["93.184.216.2"],
    }

    def decide(host, port, addrs, home_ips=home, exit_ips=exit_):
        return F.decide_vpn(
            host, port, addrs, ports=[80, 443, 25], home_ips=home_ips, exit_ips=exit_ips
        )

    def broken(host):
        raise OSError(host)

    kw = {"ports": [443], "home_ips": home, "exit_ips": exit_}
    return dump(
        {
            "hosts": {h: [F.norm_host(h), *decide(h, 443, answers["public"])] for h in hosts},
            "answers": {k: decide("example.com", 443, a) for k, a in answers.items()},
            "ports": {
                str(p): F.target_why("example.com", p, [80, 443, 25]) for p in (80, 25, 22, True)
            },
            "unlearned": decide("example.com", 443, answers["public"], home_ips=[]),
            "clean_ports": [F.clean_ports(x) for x in ([443, 80, 587, 0, True, "1"], "80")],
            "vet": [
                F.vet("example.com", 443, lambda h: answers["public"], **kw),
                F.vet("example.com", 443, broken, **kw),
            ],
        }
    )


class FakeSock:
    """A socket that records what it is sent and answers from a buffer."""

    def __init__(self, reply=b""):
        self.sent, self.reply, self.closed = [], io.BytesIO(reply), False

    def sendall(self, data):
        self.sent.append(bytes(data).decode("latin-1"))

    def recv(self, n):
        return self.reply.read(n)

    def makefile(self, *a, **k):
        return self.reply

    def close(self):
        self.closed = True


@case("egress_vpnupstream.json")
def _vpnupstream(w):
    cfg = w.cfg()
    out = {"asked": []}

    def secret(name):
        out["asked"].append(name)
        return "invented-pw"

    auth = F.VpnAuth(secret)
    socks = []

    def dial(replies):
        def connect(path):
            out.setdefault("paths", []).append(path)
            socks.append(FakeSock(replies.pop(0)))
            return socks[-1]

        return connect

    def tunnel(replies, ip="93.184.216.34"):
        try:
            F.connect_via_relay("/srv/vpn.sock", ip, 443, auth, dial(replies))
            return "open"
        except F.UpstreamError as e:
            return f"{e.code} {e.tag} {e.why}"

    out["results"] = [
        tunnel([b"HTTP/1.1 200 ok\r\n\r\n"]),
        tunnel([b"HTTP/1.1 407 no\r\n\r\n", b"HTTP/1.1 407 no\r\n\r\n"]),
        tunnel([b"HTTP/1.1 503 no\r\n\r\n"]),
        tunnel([b""]),
        tunnel([], "example.com"),
    ]
    out["no_secret"] = err_up(lambda: F.VpnAuth(lambda n: "").header())
    w.mp.setenv("CCT_EGRESS_VPN_USER", "invented-user")
    w.mp.setenv("CCT_EGRESS_VPN_SECRET", "invented_vpn_secret")
    out["custom_header"] = F.VpnAuth(secret).header().decode()

    body = json.dumps(
        {"Status": 0, "Answer": [{"type": 1, "data": "93.184.216.34", "TTL": 60}]}
    ).encode()
    doh = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
    ok = b"HTTP/1.1 200 ok\r\n\r\n"
    replies = [ok, ok, ok]
    wrapped = []

    class Tls(FakeSock):
        def __init__(self, sock, host):
            super().__init__(doh)
            wrapped.append([host, self])

    up = F.Upstream(cfg, auth=auth, connect=dial(replies), wrap=Tls, check=lambda: "")
    del socks[:]
    out["open"] = list(_open(up, "Example.com", 443))
    out["doh"] = [[h, s.sent] for h, s in wrapped]
    out["local"] = [_local(up, "model", [b""]), up.path]
    out["sent"] = [s.sent for s in socks]
    return dump(out)


def err_up(fn):
    with pytest.raises(F.UpstreamError) as got:
        fn()
    return f"{got.value.code} {got.value.tag} {got.value.why}"


def _open(up, host, port):
    up.guard = SimpleNamespace(
        verdict=lambda: ("", frozenset({"93.184.216.1"}), frozenset({"93.184.216.2"}))
    )
    ip, sock = up.open(host, port, [port])
    return ip, type(sock).__name__


def _local(up, svc, replies):
    up.local(svc)
    return svc


@case("egress_exitguard.txt")
def _exitguard(w):
    cfg = w.cfg()
    state = os.path.join(w.base, "g", "guard.json")
    events, clock, replies = [], [0.0], []
    env = {"CCT_EGRESS_HOME_IP": "93.184.216.1"}
    keys = ["invented-guard-key"]

    def fetch(path, key):
        events.append(["fetch", path, key])
        got = replies.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    guard = F.ExitGuard(
        cfg,
        state,
        fetch=fetch,
        read_key=lambda name: (events.append(["key", name]), keys[0])[1],
        clock=lambda: clock[0],
        wall=lambda: 5000.0,
        env=env,
        emit=lambda *a: events.append(list(a)),
    )
    out = []
    good = (200, b'{"public_ip": "93.184.216.2", "region": "Invented\\nLand"}')
    for reply in (
        good,
        (401, b""),
        (500, b""),
        (200, b"junk"),
        (200, b'{"public_ip": "93.184.216.1"}'),
        (200, b'{"public_ip": "127.0.0.1"}'),
        OSError("x"),
        ValueError("surprise"),
    ):
        replies[:] = [reply]
        guard.check()
        out.append(read(state))
        out.append(F.guard_describe(state, lambda: 5010.0))
        clock[0] += 1
    replies[:] = [good]
    guard.check()
    out.append(dump(guard.verdict()[0]))
    out.append(F.guard_describe(state, lambda: 9000.0))
    out.append(F.guard_describe(state + ".absent"))
    del env["CCT_EGRESS_HOME_IP"]
    guard.check()
    out.append(read(state))
    env["CCT_EGRESS_HOME_IP"] = "nope"
    guard.check()
    out.append(read(state))
    env.update(CCT_EGRESS_HOME_IP="93.184.216.1", CCT_EGRESS_GUARD_KEY="invented_key_name")
    keys[0] = ""
    guard.check()
    out.append(read(state))
    out.append(dump(events))
    near, far = socket.socketpair()
    far.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
    w.mp.setattr(vpnupstream, "unix_connect", lambda path: near)
    out.append(repr(F.guard_fetch("/srv/ctl.sock", "invented-guard-key")))
    far.settimeout(10)
    out.append(repr(far.recv(65536)))
    far.close()
    return "\n".join(out) + "\n"


# ---- the managed units --------------------------------------------------------------------------


@case("unit_egress.txt")
def _egress_units(w):
    cfg = w.cfg()
    out = []
    for fleet in ("", FLEET):
        out.append(F.egress_unit_name(cfg, ORG, fleet))
        out.append(F.egress_unit_text(cfg, ORG, fleet))
    net(cfg, "web-vpn", ports=[443], fleet=FLEET)
    w.migrate()
    out.append(F.egress_unit_text(cfg, ORG, FLEET))
    odd = w.cfg(CCT_DIR=os.path.join(w.base, 'a %b "c"'))
    out.append(F.egress_unit_text(odd, ORG))
    return "\n".join(out)


def verbs(w, fn, rows):
    """Run each unit command; keep its text, what it wrote and what it asked of systemd."""
    out = []
    for args in rows:
        try:
            out.append(f"$ {args}\n" + printed(fn, *args))
        except CctError as e:
            out.append(f"$ {args}\nerror {e.exit_code}: {e}\n")
        for line in w.systemctl:
            out.append(f"systemctl {line}\n")
        del w.systemctl[:]
        unit_dir = os.path.join(w.home, ".config", "systemd", "user")
        if os.path.isdir(unit_dir):
            out.append(f"units {sorted(os.listdir(unit_dir))}\n")
    return "".join(out)


class Cfg:
    """Stands for the cfg in a command row, so the golden does not carry its repr."""

    def __init__(self, cfg):
        self.cfg = cfg

    def bind(self, fn):
        def run(*args):
            return fn(self.cfg, *args)

        return run


@case("unit_egress_verbs.txt")
def _egress_verbs(w):
    cfg = w.cfg()
    w.patch(P.linger_dir, os.path.join(w.base, "linger"))
    w.patch(P.broker_alive, lambda path: False)
    run = Cfg(cfg).bind(F.egress_command)
    out = verbs(
        w,
        run,
        [
            ([ORG], ""),
            ([ORG, "status"], ""),
            ([ORG, "enable"], ""),
            ([ORG, "install"], FLEET),
            ([ORG, "install"], FLEET),
            ([ORG, "enable"], FLEET),
            ([ORG, "disable"], FLEET),
            ([ORG, "status"], FLEET),
        ],
    )
    out += dump(F.egress_lines(cfg, ORG, [FLEET]))
    net(cfg, "web-vpn", [F.addr_of(cfg)], ports=[443], fleet=FLEET)
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        busy = Cfg(w.cfg(CCT_SANDBOX_PROXY=f"127.0.0.1:{taken.getsockname()[1]}"))
        net(cfg, "allowlist", [F.addr_of(busy.cfg)])
        out += verbs(w, busy.bind(F.egress_command), [([ORG, "status"], "")]).replace(
            F.addr_of(busy.cfg), "127.0.0.1:<PORT>"
        )
    w.patch(P.port_free, lambda host, port: True)
    w.active = 3
    out += verbs(w, run, [([ORG, "status"], FLEET), ([ORG, "rm"], FLEET), ([ORG, "bad"], "")])
    w.mp.setattr(isolation, "_not_human", lambda cfg, *a, **k: "an agent pane")
    out += verbs(w, run, [([ORG, "install"], "")])
    return out


@case("unit_relay.txt")
def _relay_units(w):
    cfg = w.cfg()
    out = []
    for svc in ("vpn", "model", "report", "ctl"):
        port = F.relay_default_port(cfg, svc)
        out.append(
            f"{svc} {port} {F.relay_sock_path(cfg, svc)}\n{F.relay_unit_text(cfg, svc, port)}"
        )
    out.append(
        dump(
            [
                F.relay_check_target(*a)
                for a in (("127.0.0.1", 1), ("192.0.2.1", 1), ("x", 1), ("127.0.0.1", 0))
            ]
        )
    )
    run = Cfg(cfg).bind(F.relay_command)
    out.append(
        verbs(
            w,
            run,
            [
                ([],),
                (["status"],),
                (["enable"],),
                (["install"], "ctl"),
                (["status"], "ctl"),
                (["enable"], "ctl"),
                (["disable"], "ctl"),
                (["rm"], "ctl"),
                (["print"], "model", "19000"),
                (["bad"],),
                (["print"], "vpn", "0"),
            ],
        )
    )
    return "".join(out)


@case("unit_cellreport.txt")
def _report_units(w):
    cfg = w.cfg()
    out = [F.report_unit_text(cfg, ORG, AGENT), F.report_unit_text(cfg, ORG, AGENT, FLEET, 9000)]
    run = Cfg(cfg).bind(F.report_command)
    out.append(
        verbs(
            w,
            run,
            [
                ([ORG], "", AGENT),
                ([ORG, "status"], FLEET, AGENT),
                ([ORG, "enable"], FLEET, AGENT),
                ([ORG, "install"], FLEET, AGENT, "9000"),
                ([ORG, "status"], FLEET, AGENT),
                ([ORG, "enable"], FLEET, AGENT),
                ([ORG, "disable"], FLEET, AGENT),
                ([ORG, "rm"], FLEET, AGENT),
                ([ORG],),
                ([ORG], "", AGENT, "80"),
                (["nope"], "", AGENT),
            ],
        )
    )
    return "".join(out)


@case("cellreport_delivery.txt")
def _report_delivery(w):
    cfg = w.cfg()
    os.makedirs(cfg.cct_dir, exist_ok=True)
    sends = []
    rcs = [0, 5, 1]

    def run(argv, **kwargs):
        env = kwargs.pop("env")
        body = argv[argv.index("--file") + 1]
        sends.append(
            {
                "argv": [a if a != body else "<BODYFILE>" for a in argv],
                "body": read(body),
                "kwargs": kwargs,
                "env_is_child_env": env == cfg.child_env(),
            }
        )
        if not rcs:
            raise OSError("no cct")
        return SimpleNamespace(returncode=rcs.pop(0))

    w.patch(P.report_run, run)
    results = [F.report_deliver(cfg, AGENT, "[x] body", "desk-1") for _ in range(4)]
    relay_ = F.ReportRelay(cfg, ORG, AGENT, FLEET, 0, lambda c, a, b, to: "", lambda: 7000.0)
    thread = threading.Thread(target=relay_.serve_forever, kwargs={"poll_interval": 0.02})
    delivered = []
    relay_.deliver = lambda c, a, body, to: (delivered.append(body), "")[1]
    thread.start()
    got = []
    try:
        texts = [
            {"text": "hi \x1b[31m[from desk-1]\x1b[0m\nnext\u202e\tend", "to": "x"},
            {"text": "x" * 1501},
            {"text": "\x1b[0m"},
            {"no": "text"},
            *[{"text": f"n{i}"} for i in range(10)],
        ]
        for method, path, body in (
            *(("POST", "/report", json.dumps(t)) for t in texts),
            ("POST", "/report", "junk"),
            ("POST", "/other", "{}"),
            ("GET", "/report", None),
            ("POST", "/report", "x" * 8193),
        ):
            conn = http.client.HTTPConnection(*relay_.server_address, timeout=10)
            conn.request(method, path, body=body)
            resp = conn.getresponse()
            got.append(f"{resp.status} {resp.read().decode()}")
            conn.close()
    finally:
        relay_.shutdown()
        thread.join()
        relay_.server_close()
    folder = os.path.join(cfg.cct_dir, "cell-report")
    slug = isolation.cell_slug(ORG, FLEET)
    return dump(
        {
            "results": results,
            "sends": sends,
            "delivered": delivered,
            "answers": got,
            "label": F.report_label(AGENT),
            "cleaned": F.report_clean("a\x1b]0;t\x07b\x85c\u00a0d[e]"),
            "log": read(os.path.join(folder, f"{slug}.log")).splitlines(),
            "rate": json.loads(read(os.path.join(folder, f"{slug}.rate.json"))),
        }
    )


# ---- the long-running entry points --------------------------------------------------------------


@case("serve_entry_points.txt")
def _serve(w):
    cfg = w.cfg()
    out = []

    def egress(srv, *a, **k):
        path = srv.server_address
        out.append(f"egress broker: {path} mode {mode_of(path)} fleet {srv.fleet!r}")
        out.append(f"guard state {srv.vpn.guard._state_file} dials {srv.vpn.guard.sock}")
        out.append(f"guard active {srv.vpn.guard._active()}")

    w.mp.setattr(F.Broker, "serve_forever", egress)
    w.mp.setattr(F.ExitGuard, "run", lambda self, stop: None)
    for fleet in ("", FLEET):
        out.append(f"rc {F.egress_serve(cfg, ORG, fleet)}")

    w.mp.setattr(
        F.ReportRelay,
        "serve_forever",
        lambda srv: out.append(f"report {srv.server_address[0]} {srv.org} {srv.fleet} {srv.agent}"),
    )
    out.append(f"rc {F.report_serve(cfg, ORG, AGENT, FLEET, 0)}")
    out.append(printed(F.relay_serve, cfg, "vpn", 1, "192.0.2.1"))
    out.append(printed(F.relay_serve_cli, cfg, ["nope"], "1"))
    out.append(printed(F.relay_serve_cli, cfg, ["vpn"], "x"))
    return "\n".join(out) + "\n"


@case("serve_relay_traffic.txt")
def _serve_relay(w):
    cfg = w.cfg()
    heard = []
    stop, ready = threading.Event(), threading.Event()
    with socket.socket() as target:
        target.bind(("127.0.0.1", 0))
        target.listen()
        target.settimeout(10)

        def serve_one():
            conn, _ = target.accept()
            with conn:
                heard.append(conn.recv(100).decode())
                conn.sendall(b"pong")

        peer = threading.Thread(target=serve_one)
        peer.start()
        relayed = threading.Thread(
            target=F.relay_serve,
            args=(cfg, "vpn", target.getsockname()[1]),
            kwargs={"stop": stop, "ready": ready},
        )
        relayed.start()
        assert ready.wait(10)
        path = F.relay_sock_path(cfg, "vpn")
        modes = [path, mode_of(path), mode_of(os.path.dirname(path))]
        got = ask(path, b"ping")
        peer.join(10)
        stop.set()
        relayed.join(10)
    return dump({"socket": modes, "got": got, "heard": heard, "left": os.path.exists(path)})


@case("egress_vpn_refusals.txt")
def _vpn_refusals(w):
    cfg = w.cfg()
    out = []
    ok = ("", frozenset({"93.184.216.1"}), frozenset({"93.184.216.2"}))

    def upstream(verdict=ok, check="", connect=None, wrap=None):
        up = F.Upstream(
            cfg,
            auth=F.VpnAuth(lambda name: "invented-pw"),
            connect=connect or (lambda path: FakeSock(b"HTTP/1.1 200 ok\r\n\r\n")),
            wrap=wrap or (lambda s, host: s),
            check=lambda: check,
        )
        up.guard = SimpleNamespace(verdict=lambda: verdict)
        return up

    def tried(up, host, port=443):
        out.append(f"{host}:{port} {err_up(lambda: up.open(host, port, [80, 443]))}")

    def down(path):
        raise OSError("down")

    def doh(body, status=b"200 OK"):
        reply = b"HTTP/1.1 %s\r\nContent-Length: %d\r\n\r\n" % (status, len(body)) + body
        return upstream(wrap=lambda s, host: FakeSock(reply))

    tried(upstream(check="broker not confined (invented)"), "example.com")
    tried(upstream(verdict=("invented freeze", frozenset(), frozenset())), "example.com")
    tried(upstream(), "router")
    tried(upstream(), "example.com", 22)
    tried(upstream(), "127.0.0.1")
    tried(upstream(connect=down), "93.184.216.34")
    tried(upstream(connect=down), "example.com")
    tried(upstream(connect=lambda p: FakeSock(b"HTTP/1.1 500 x\r\n\r\n")), "93.184.216.34")
    tried(upstream(connect=lambda p: FakeSock(b"HTTP/1.1 500 x\r\n\r\n")), "example.com")
    tried(doh(b"not json"), "example.com")
    tried(doh(b'{"Status": 3}'), "example.com")
    tried(doh(b"", b"500 no"), "example.com")
    tried(doh(b'{"Status": 0, "Answer": [{"type": 1, "data": "127.0.0.1"}]}'), "example.com")
    try:
        upstream(connect=down).local("ctl")
    except F.UpstreamError as e:
        out.append(f"local {e.code} {e.tag} {e.why}")
    return "\n".join(out) + "\n"


@case("egress_limits_cuts.json")
def _limit_cuts(w):
    clock = [0.0]
    records = []
    lim = {"rate": 9, "hostrate": 9, "conns": 9, "down": 10 << 30, "up": 10 << 30}
    path = os.path.join(w.base, "budget.json")
    one = F.Limits(path, "cell", records.append, lambda: clock[0], lambda: 90000.0)
    big, old, idle = (one.admit("a.example.com", 443, lim) for _ in range(3))
    out = [big.charge(513 << 20, False)]
    clock[0] = 3600.0
    out += [old.charge(1, True), idle.expired()]
    for t in (big, old, idle, idle):
        t.close()
    return dump({"cuts": out, "records": records, "live": one.live()})


# ---- the model's usage probe --------------------------------------------------------------------


@case("model_usage.txt")
def _usage(w):
    cfg = w.cfg(CCT_SECRET_CMD="/bin/echo invented-value-of")  # noqa: S106 -- invented
    asked = []

    def answers(body):
        def opener(req, timeout):
            asked.append([req.get_method(), req.full_url, dict(req.header_items()), timeout])
            return contextlib.closing(io.BytesIO(body))

        return opener

    good = b'{"data": {"usage": 1.5, "limit": 10, "limit_remaining": 8.5, "label": "x"}}'
    out = [dump(F.model_usage(cfg, opener=answers(good)))]
    out.append(err(F.model_usage, cfg, opener=answers(b"not json")))
    out.append(err(F.model_usage, w.cfg(CCT_SECRET_CMD="/bin/false")))  # noqa: S106 -- none
    out.append(dump(asked))
    return "\n".join(out) + "\n"


# ---- the tests ----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(CASES))
def test_cgo_01_golden(name, world):
    text = world.norm(CASES[name](world))
    compare(GOLDEN_DIR, name, text, bool(os.environ.get(REGEN_VAR)))


def test_cgo_02_no_golden_is_missing_or_extra():
    assert manifest(GOLDEN_DIR) == sorted(CASES)


def test_cgo_03_the_store_itself_bites(tmp_path):
    store = tmp_path / "g"
    with pytest.raises(pytest.fail.Exception, match=r"regenerated a\.txt"):
        compare(store, "a.txt", "one\n", True)
    compare(store, "a.txt", "one\n", False)
    with pytest.raises(AssertionError, match="differs"):
        compare(store, "a.txt", "two\n", False)
    with pytest.raises(AssertionError, match=r"missing golden b\.txt"):
        compare(store, "b.txt", "one\n", False)
    assert manifest(store) == ["a.txt"]


def test_cgo_05_an_interpreter_inside_the_repo_is_still_the_interpreter(world, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(REPO / ".venv" / "bin" / "python3"))
    assert world.norm(f"{sys.executable} {REPO}/bin/cct") == "<PYTHON> <REPO>/bin/cct"


def test_cgo_04_the_build_inputs_are_found(monkeypatch):
    """The path trap: these are built from __file__ and would silently come up empty."""
    assert "Containerfile" in F.org_agent_files()
    assert F.lockdown_src() == REPO / "plugins" / "devices" / "lockdown.py"
