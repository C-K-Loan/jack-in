"""P0 security: a FLEET cell gets ONLY its own project folder, never the org folder.

Fakes only: the generated script is read as text (never run), the container is created through a
fake hop script, the proxy probe is patched or a loopback listener. No sudo, no setfacl, no podman.
"""

from __future__ import annotations

import dataclasses
import io
import os
import re
import shlex
import subprocess

import pytest

from cct import containerrunner as cr
from cct import isolation, orgs, runnerplan, settings
from cct.config import Config
from cct.errors import CctError

pytestmark = pytest.mark.usefixtures("no_ambient_secrets")


@pytest.fixture(autouse=True)
def _no_broker(monkeypatch):
    from cct import egressbroker

    monkeypatch.setattr(egressbroker, "ensure", lambda cfg, org, fleet="": None)


def _cfg(tmp_path, hop="", **env):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    base = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "CCT_TEST_MODE": "1",
        "CCT_SANDBOX_LOCAL": "100.64.0.9:8790",
        **env,
    }  # synthetic: none is shipped
    if hop:
        base["CCT_TEST_CONTAINER_HOP"] = hop
        base["CCT_RUNNER_CONTAINER"] = "on"
    cfg = Config.from_env(base)
    orgs.add_org_file(cfg, "org-ops")
    orgs.add_fleet(cfg, "org-ops", "abl")
    for sib in ("user-secrets", "mail-hub", "abl"):  # siblings of the project, inside the org
        os.makedirs(os.path.join(cfg.agent_root, "org-ops", sib), exist_ok=True)
    settings.set_value(cfg, "fleet", "abl", "isolation", {"state": "on", "model": "local"})
    return cfg


def _hop(tmp_path):
    log = tmp_path / "hop.log"
    f = tmp_path / "hop"
    f.write_text(f'#!/bin/sh\necho "$*" >> {log}\nexit 0\n')
    f.chmod(0o755)
    return str(f), log


def _script(cfg, *argv):
    out = io.StringIO()
    runnerplan.run(cfg, ["org-ops", *argv, "--script"], out, runnerplan.Env(), me="user")
    return out.getvalue()


def _acl_lines(text):
    return [ln for ln in text.splitlines() if "setfacl" in ln]


def _cellpaths(cfg):
    return isolation.cell_paths(cfg, "org-ops", "abl")


def test_cs_01_fleet_script_sets_no_acl_under_home_and_only_the_cell_root_gets_one(tmp_path):
    cfg = _cfg(tmp_path)
    cp = _cellpaths(cfg)
    text = _script(cfg, "--fleet", "abl")
    home = os.path.dirname(os.path.dirname(os.path.dirname(cfg.agent_root)))  # the fake $HOME's top
    for ln in _acl_lines(text):
        for tok in shlex.split(ln.replace("\n", " ")):
            assert not tok.startswith(cfg.home), ln  # never a path under the login home
            assert tok != home
    user = "cct-org-org-ops--abl"
    assert f"sudo setfacl -m u:{user}:x {cp.root} {cp.sock}" in text
    rec = [ln for ln in _acl_lines(text) if " -R " in ln]
    assert len(rec) == 1 and shlex.split(rec[0].split(" && ")[0])[-1] == cp.project
    assert "user-secrets" not in text and "mail-hub" not in text  # no sibling is named at all
    assert cp.root.startswith(isolation.CELLS_ROOT + "/")


def test_cs_02_script_links_the_project_and_never_over_a_real_folder(tmp_path):
    cfg = _cfg(tmp_path)
    cp = _cellpaths(cfg)
    text = _script(cfg, "--fleet", "abl")
    assert f"ln -s {cp.project} {cp.link}" in text and f"[ -e {cp.link} ]" in text
    assert "is a real folder" in text and "is a symlink to somewhere else" in text
    # the link step is a real shell: run just it against a temp tree
    import subprocess

    step = next(ln for ln in text.splitlines() if ln.startswith("if [ -L "))
    os.makedirs(cp.project)
    os.rmdir(cp.link)  # _cfg made it as a real folder
    sh = lambda: subprocess.run(["sh", "-c", step], capture_output=True, text=True)  # noqa: E731
    assert sh().returncode == 0 and os.readlink(cp.link) == cp.project
    assert sh().returncode == 0  # idempotent
    os.unlink(cp.link)
    os.symlink("/elsewhere", cp.link)
    assert "somewhere else" in sh().stderr and sh().returncode == 1
    os.unlink(cp.link)
    os.mkdir(cp.link)
    assert "real folder" in sh().stderr and sh().returncode == 1


def test_cs_02b_project_dir_follows_only_the_symlink_into_its_own_cell_root(tmp_path):
    cfg = _cfg(tmp_path)
    cp = _cellpaths(cfg)
    assert isolation.project_dir(cfg, "org-ops", "abl") == cp.link  # a real folder: as before
    assert not isolation.migrated(cfg, "org-ops", "abl")
    os.rmdir(cp.link)
    os.makedirs(cp.project)
    os.symlink(cp.project, cp.link)
    assert isolation.migrated(cfg, "org-ops", "abl")
    assert isolation.project_dir(cfg, "org-ops", "abl") == cp.project
    for bad in (os.path.join(cfg.agent_root, "org-ops"), cp.root, str(tmp_path)):
        os.unlink(cp.link)
        os.symlink(bad, cp.link)  # the org root, the cell root, anywhere: all refused
        with pytest.raises(CctError, match="symlink"):
            isolation.project_dir(cfg, "org-ops", "abl")
    os.unlink(cp.link)
    os.symlink(cp.project + "-x", cp.link)  # dangling
    with pytest.raises(CctError, match="symlink"):
        isolation.project_dir(cfg, "org-ops", "abl")
    assert isolation.migrated(cfg, "org-ops", "") is False
    os.unlink(cp.link)
    os.symlink(cp.project, cp.link)
    os.rename(cp.project, cp.project + ".real")  # the project itself replaced by a symlink out
    os.symlink(str(tmp_path), cp.project)
    with pytest.raises(CctError, match="symlink"):
        isolation.project_dir(cfg, "org-ops", "abl")


def test_cs_02c_a_migrated_cell_uses_its_root_for_socket_profile_and_cwd(tmp_path):
    from cct import egressbroker, egressunit

    hop, log = _hop(tmp_path)
    cfg = _cfg(tmp_path, hop)
    cp = _cellpaths(cfg)
    os.rmdir(cp.link)
    os.makedirs(cp.project)
    os.symlink(cp.project, cp.link)
    assert egressbroker.sock_dir(cfg, "org-ops", "abl") == cp.sock
    assert f"ReadWritePaths={cfg.cct_dir}/egress {cp.sock}" in egressunit.unit_text(
        cfg, "org-ops", "abl"
    )
    cr.ContainerRunner(cfg).prepare("org-ops", "abl")
    line = log.read_text().strip()
    assert f"--volume={cp.project}:{cp.project}:rw,nosuid,nodev" in line and cp.link not in line
    assert f"--volume={cp.sock}:{cp.sock}:ro" in line
    assert f"--security-opt=seccomp={cp.seccomp}" in line
    assert os.path.isfile(cp.seccomp)
    assert not os.path.exists(cfg.cct_dir + "/seccomp-no-userns.json")
    box = cr.ContainerRunner(cfg)
    box.confine("org-ops", "abl", cp.link + "/sub")  # the link is in scope
    for cwd, want in ((cp.link, cp.project), (cp.link + "/sub", cp.project + "/sub")):
        assert box.wrap(["opencode"], "ag", "org-ops", "abl", cwd)[9] == want
    assert box.wrap(["opencode"], "ag", "org-ops", "abl", "/elsewhere")[9] == "/elsewhere"
    assert cr.ContainerRunner(cfg).wrap(["claude"], "ag", "org-ops", "", "/x")[9] == "/x"


def test_cs_03_whole_org_cell_script_is_unchanged(tmp_path):
    cfg = _cfg(tmp_path)
    root = os.path.join(cfg.agent_root, "org-ops")
    text = _script(cfg)  # the org's own cell
    rec = [ln for ln in _acl_lines(text) if "-R" in ln]
    assert len(rec) == 1 and f"{root}" in rec[0] and "cct-org-org-ops:rwX" in rec[0]
    assert "project folder" not in text and "mkdir -p " + root + "/abl" not in text


def test_cs_04_container_mounts_the_project_only_and_a_sibling_is_unreachable(tmp_path):
    from cct import egressbroker

    hop, log = _hop(tmp_path)
    cfg = _cfg(tmp_path, hop)
    root = os.path.join(cfg.agent_root, "org-ops")
    os.makedirs(f"{root}/abl/.git/hooks")  # so the read-only hook overlay is in the set too
    cr.ContainerRunner(cfg).prepare("org-ops", "abl")
    line = log.read_text().strip()
    mounts = [a.split("=", 1)[1].split(":")[0] for a in line.split() if a.startswith("--volume=")]
    home = cr._org_dirs(cfg, "org-ops", "abl")[2]
    assert set(mounts) == {  # every host path in the box: project, hooks, state, socket
        f"{root}/abl",
        f"{root}/abl/.git/hooks",
        f"{home}/state",
        egressbroker.sock_dir(cfg, "org-ops", "abl"),
    }
    assert f"--volume={root}:" not in line
    for sib in ("user-secrets", "mail-hub"):
        assert f"{root}/{sib}" not in line
    # the container runs as the cell's own user (cell slug), not the org user
    assert "-u cct-org-org-ops--abl " in line


def test_cs_05_cwd_outside_the_project_is_refused_and_inside_is_not(tmp_path):
    hop, _ = _hop(tmp_path)
    cfg = _cfg(tmp_path, hop)
    root = os.path.join(cfg.agent_root, "org-ops")
    box = cr.ContainerRunner(cfg)
    for bad in (
        root,
        root + "/user-secrets",
        cfg.agent_root,
        root + "/abl/../mail-hub",
        "",
        "/tmp",
    ):
        with pytest.raises(CctError, match="only work inside its project folder"):
            box.confine("org-ops", "abl", bad)
    box.confine("org-ops", "abl", root + "/abl")
    box.confine("org-ops", "abl", root + "/abl/sub/dir")
    # a symlink inside the project that points out of it does not smuggle the cwd out
    os.symlink(root + "/user-secrets", root + "/abl/escape")
    with pytest.raises(CctError, match="outside it"):
        box.confine("org-ops", "abl", root + "/abl/escape")


def test_cs_05b_a_cwd_through_any_link_reaches_the_box_as_its_real_path(tmp_path):
    hop, _ = _hop(tmp_path)
    cfg = _cfg(tmp_path, hop)
    box = cr.ContainerRunner(cfg)
    root = os.path.realpath(cfg.agent_root) + "/org-ops"
    os.makedirs(root + "/abl/sub")
    links = tmp_path / "links"
    links.mkdir()
    (links / "p").symlink_to(root + "/abl/sub")
    (links / "agents").symlink_to(cfg.agent_root)
    (links / "out").symlink_to(root + "/mail-hub")
    os.symlink("sub", root + "/abl/twin")
    for cwd in (f"{links}/p", f"{links}/agents/org-ops/abl/sub", root + "/abl/twin"):
        box.confine("org-ops", "abl", cwd)
        got = box.wrap(["opencode"], "ag", "org-ops", "abl", cwd)[9]
        assert os.path.realpath(got) == got == root + "/abl/sub"
    assert box.wrap(["opencode"], "ag", "org-ops", "", f"{links}/p")[9] == root + "/abl/sub"
    with pytest.raises(CctError, match=r"links/out' \(a symlink to '.*/mail-hub'\) is outside it"):
        box.confine("org-ops", "abl", f"{links}/out")
    with pytest.raises(CctError, match="not a plain absolute path"):  # never this process's cwd
        box.wrap(["opencode"], "ag", "org-ops", "abl", "")


def test_cs_06_org_cell_and_unisolated_fleet_are_not_confined(tmp_path):
    cfg = _cfg(tmp_path)
    orgs.add_fleet(cfg, "org-ops", "plain")
    box = cr.ContainerRunner(cfg)
    box.confine("org-ops", "plain", "/anywhere")  # not its own cell: the org's cell, unchanged
    box.confine("org-ops", "", "/anywhere")
    settings.set_value(cfg, "org", "org-ops", "isolation", {"state": "on"})
    box.confine("org-ops", "abl", "/anywhere")  # inherited org `on`: a whole-org cell


def test_cs_07_project_is_configurable_validated_and_human_only(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    proj = isolation.project_dir
    assert proj(cfg, "org-ops", "") == ""
    assert proj(cfg, "org-ops", "abl").endswith("/org-ops/abl")
    settings.set_value(cfg, "fleet", "abl", "isolation", {"state": "on", "project": "other.x"})
    assert proj(cfg, "org-ops", "abl").endswith("/org-ops/other.x")
    settings.set_value(cfg, "fleet", "abl", "isolation", {"state": "on", "project": "../x"})
    with pytest.raises(CctError, match="plain folder name"):
        proj(cfg, "org-ops", "abl")
    settings.set_value(cfg, "fleet", "abl", "isolation", {"state": "on"})
    orgs.add_fleet(cfg, "org-ops", "Odd Name")
    settings.set_value(cfg, "fleet", "Odd Name", "isolation", {"state": "on"})
    with pytest.raises(CctError, match="set one with"):  # default = fleet name, if it is a name
        proj(cfg, "org-ops", "Odd Name")
    # the verb: validation, display, and human-only (changing it widens what the cell reaches)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "")
    assert isolation.command(cfg, "set-isolation", ["org-ops", "project=pj"], "abl", False) == 0
    assert isolation.effective_sandbox(cfg, "org-ops", "abl")["project"] == "pj"
    assert isolation.command(cfg, "isolation", ["org-ops"], "abl", False) == 0
    with pytest.raises(CctError, match="ONE folder name"):
        isolation.command(cfg, "set-isolation", ["org-ops", "project=a/b"], "abl", False)
    monkeypatch.setattr(isolation, "_not_human", lambda c: "an agent pane")
    with pytest.raises(CctError, match="project folder"):
        isolation.command(cfg, "set-isolation", ["org-ops", "project=zz"], "abl", False)


def test_cs_10_profiles_report_the_project_folder_and_the_cell_slug(tmp_path):
    hop, _ = _hop(tmp_path)
    cfg = _cfg(tmp_path, hop)
    rows = [r for r in cr.profiles(cfg) if r["fleet"] == "abl"]
    assert len(rows) == 1
    assert rows[0]["folder"].endswith("/org-ops/abl") and rows[0]["cell"] == "org-ops--abl"


def _acl_targets(text, flag):
    """{path: ...} of every `setfacl ... <flag>` target: the paths an ACL line names."""
    out = set()
    for ln in text.splitlines():
        for part in re.split(r" (?:&&|\|\|) ", ln):
            if "setfacl" not in part or flag not in part.split("setfacl", 1)[1].split():
                continue
            toks = shlex.split(part.split("setfacl", 1)[1])
            skip = False
            for t in toks:
                if skip:
                    skip = False
                elif t in ("-m", "-x"):
                    skip = True
                elif not t.startswith("-"):
                    out.add(t)
    return out


def test_cs_11_every_cell_script_denies_the_folders_data_disks_are_mounted_under(tmp_path):
    assert runnerplan.DENY_PATHS == ("/mnt", "/media")
    for disk in ("/mnt/data", "/media/user", "/mnt/backup"):  # no access above = none below
        assert any(disk.startswith(d + "/") for d in runnerplan.DENY_PATHS)
    cfg = _cfg(tmp_path)
    for argv in (("--fleet", "abl"), ()):
        text = _script(cfg, *argv)
        user = "cct-org-org-ops--abl" if argv else "cct-org-org-ops"
        for d in runnerplan.DENY_PATHS:
            assert f"[ ! -d {d} ] || sudo setfacl -m u:{user}:--- {d}" in text


def test_cs_12_a_whole_org_cell_under_a_data_root_is_not_denied_its_own_folder():
    n = lambda d, cell=None: runnerplan._deny_steps("u", d, cell)[0][1].count("setfacl")  # noqa: E731
    assert runnerplan._deny_paths("/mnt/data/Agent/x/y", None) == ["/media"]
    # the other disks beside its own stay denied when the config names them
    deny = runnerplan.deny_list("/mnt/data:/media/user:/mnt/backup")
    left = ["/media", "/media/user", "/mnt/backup"]
    assert runnerplan._deny_paths("/mnt/data/Agent/x/y", None, deny) == left
    assert n("/mnt") == 1 and n("/media/user/a") == 1
    assert n("/x") == 2
    cell = isolation.CellPaths("/srv/c/s", "/srv/c/s/project", "/srv/c/s/sock", "/s", "/l")
    assert n("/mnt/data/a", cell) == 2  # a fleet cell lives under /srv: both denied
    saved = runnerplan.DENY_PATHS
    try:
        runnerplan.DENY_PATHS = ("/mnt",)
        assert runnerplan._deny_steps("u", "/mnt/data/a", None) == []
    finally:
        runnerplan.DENY_PATHS = saved


def test_cs_13_teardown_removes_every_acl_provisioning_adds_before_deleting_the_user(tmp_path):
    cfg = _cfg(tmp_path)
    for argv in (("--fleet", "abl"), ()):
        add = _script(cfg, *argv)
        out = io.StringIO()
        runnerplan.run(cfg, ["org-ops", *argv, "--teardown"], out, runnerplan.Env(), me="user")
        down = out.getvalue()
        added, removed = _acl_targets(add, "-m"), _acl_targets(down, "-x")
        assert added and added <= removed, added - removed  # nothing is left behind
        assert set(runnerplan.DENY_PATHS) <= added & removed
        user = "cct-org-org-ops--abl" if argv else "cct-org-org-ops"
        assert f"u:{user},d:u:{user}" in down
        assert down.index("setfacl") < down.index(f"userdel {user}")  # ACLs first, user last
        assert "provision-runner" not in down.split("userdel")[-1]  # no probe after a teardown
        assert "set -eu" in down


def test_cs_14_a_cell_script_grants_nothing_under_the_login_home(tmp_path):
    cfg = _cfg(tmp_path)
    text = _script(cfg, "--fleet", "abl")
    login_home = "/home/" + os.environ.get("USER", "user")
    granted = _acl_targets(text, "-m")
    assert granted
    for path in granted:
        assert not path.startswith(cfg.home + "/") and not path.startswith(login_home + "/")
        assert path != cfg.home
    # the only /home path an ACL names is the CELL user's own home (the operator reads it)
    assert {p for p in granted if p.startswith("/home/")} <= {"/home/cct-org-org-ops--abl"}


def test_cs_15_provision_refuses_the_image_build_from_a_dev_tree(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    real = runnerplan._refuse_dev_tree.__wrapped__
    monkeypatch.setattr(runnerplan, "_refuse_dev_tree", real)
    with pytest.raises(CctError, match="not the deployed tree"):
        _script(cfg, "--fleet", "abl")
    prod = os.path.join(cfg.agent_root, "cct", "cct-prod", "etc")
    os.makedirs(prod)
    monkeypatch.setattr(runnerplan, "_ETC_DIR", prod)
    assert "podman build" in _script(cfg, "--fleet", "abl")


def test_cs_16_cct_enter_confines_a_migrated_cell_to_its_own_paths(tmp_path):
    from test_runnerplan import _run_enter

    cells = tmp_path / "cells"
    (cells / "x" / "project" / ".git" / "hooks").mkdir(parents=True)
    (cells / "x" / "seccomp.json").write_text("{}")
    script = runnerplan._ENTER_TEMPLATE.replace("@CELLS@", str(cells))
    home = str(tmp_path / "home")
    base = ["--ensure", "--", "podman", "run", "--detach", "--name=cct-org-x"]
    img = ["cct-org-agent"]

    def go(*flags):
        old = runnerplan._ENTER_SCRIPT
        runnerplan._ENTER_SCRIPT = script
        try:
            return _run_enter(tmp_path, [], [*base, *flags, *img])[0]
        finally:
            runnerplan._ENTER_SCRIPT = old

    c = str(cells)
    ok = [
        # what containerrunner.run_argv emits for a hardened cell; v12 --ensure requires them all
        "--read-only",
        "--cap-drop=all",
        "--security-opt=no-new-privileges",
        "--network=none",
        "--userns=keep-id",
        f"--volume={c}/x/project:{c}/x/project:rw,nosuid,nodev",
        f"--volume={c}/x/project/.git/hooks:{c}/x/project/.git/hooks:ro",
        f"--volume={c}/x/sock:{c}/x/sock:ro",
        f"--volume={home}/state:/state:rw,nosuid,nodev",
        f"--env=CCT_EGRESS_SOCK={c}/x/sock/proxy.sock",
        f"--security-opt=seccomp={c}/x/seccomp.json",
    ]
    assert go(*ok) == 0
    for bad in (
        "--volume=/home/user:/h:ro",
        f"--volume={c}/x/project:{c}/x/project:rw",  # no nosuid,nodev: root could plant a setuid
        f"--volume={c}/x/project:{c}/x/project:rw,suid",
        f"--volume={c}/x/project:{c}/x/project:rw,nosuid,nodev,x",
        f"--volume={c}/x/pro,ject:{c}/x/project:rw,nosuid,nodev",
        f"--volume={c}/x/project/..:{c}/x:rw,nosuid,nodev",
        f"--volume={home}/state:/state:rw",
        f"--volume={c}/y/project:{c}/y/project:rw",  # another cell's
        f"--volume={c}/x/projectile:/p:rw",
        f"--volume={c}/x:{c}/x:rw",
        "--env=CCT_EGRESS_SOCK=/home/user/.cct/egress-sock/x/proxy.sock",
        "--security-opt=seccomp=/home/user/.cct/seccomp-no-userns.json",
        f"--security-opt=seccomp={c}/y/seccomp.json",
    ):
        assert go(*ok, bad) == 65, bad
    # an old cell (no root yet) keeps the old, looser rule until it is re-provisioned
    os.rename(cells / "x", tmp_path / "moved")
    hard = ["--cap-drop=all", "--security-opt=no-new-privileges", "--network=none"]
    org = tmp_path / "ophome" / "Agent" / "x"
    org.mkdir(parents=True)
    assert go(*hard, f"--volume={org}:{org}:rw") == 0
    assert go(*hard, f"--volume={org}:{org}:rw,nosuid,nodev") == 0
    assert "@CELLS@" not in runnerplan._ENTER_SCRIPT
    assert "\ncells=/srv/cct-cells\n" in runnerplan._ENTER_SCRIPT  # the baked, fixed root


def test_cs_17_a_teardown_without_a_socket_dir_names_only_the_folder_and_home():
    steps = runnerplan.teardown_steps("x", "/o/x", "user")
    assert steps[0][1].count("setfacl") == 4  # folder, home, the two data roots
    assert "egress-sock" not in steps[0][1]


# ---- deny paths from config, open mounts, audio units --------------------------------------------


def test_cs_deny_list_parses_and_refuses_bad_values():
    assert runnerplan.deny_list("") == runnerplan.DENY_PATHS
    assert runnerplan.deny_list(" : ") == runnerplan.DENY_PATHS
    base = runnerplan.DENY_PATHS
    assert runnerplan.deny_list("/srv/a/: /mnt/b c ") == (*base, "/srv/a", "/mnt/b c")
    assert runnerplan.deny_list("/mnt/:/srv/a:/srv/a") == (*base, "/srv/a")
    for bad in ("data", "/srv/a:../x", "/", "//", "/a/.."):
        with pytest.raises(CctError, match="is not an absolute path below /"):
            runnerplan.deny_list(bad)


def test_cs_configured_deny_paths_add_to_the_built_in_ones_for_scripts_and_teardown(tmp_path):
    cfg = _cfg(tmp_path, CCT_RUNNER_DENY_PATHS="/srv/data:/mnt/with space")
    text = _script(cfg, "--fleet", "abl")
    user = "cct-org-org-ops--abl"
    assert f"[ ! -d /srv/data ] || sudo setfacl -m u:{user}:--- /srv/data" in text
    assert f"[ ! -d '/mnt/with space' ] || sudo setfacl -m u:{user}:--- '/mnt/with space'" in text
    for d in runnerplan.DENY_PATHS:  # a configured list never drops a built-in root
        assert f"[ ! -d {d} ] || sudo setfacl -m u:{user}:--- {d}" in text
    out = io.StringIO()
    argv = ["org-ops", "--fleet", "abl", "--teardown"]
    runnerplan.run(cfg, argv, out, runnerplan.Env(), me="operator")
    for d in (*runnerplan.DENY_PATHS, "/srv/data", "'/mnt/with space'"):
        assert f"-x u:{user},d:u:{user} {d}\n" in out.getvalue()


def test_cs_the_script_masks_the_audio_services_for_the_cell_user(tmp_path):
    text = _script(_cfg(tmp_path), "--fleet", "abl")
    user = "cct-org-org-ops--abl"
    home = runnerplan.home_of(user)
    assert f"sudo -u {user} mkdir -p {home}/.config/systemd/user" in text
    assert f"sudo -u {user} ln -sfn /dev/null {home}/.config/systemd/user/$u" in text
    for unit in ("pipewire.socket", "pipewire-pulse.service", "wireplumber.service"):
        assert unit in text


def _mounts(*points, root="/"):
    """An Env whose mounts file (a fake) holds these mount points."""
    text = "".join(f"dev {p} ext4 rw 0 0\n" for p in (root, *points))
    return runnerplan.Env(
        which=lambda t: None,
        read={"/proc/self/mounts": text}.get,
        exists=lambda p: False,
        out=lambda argv: None,
        uids=set,
    )


def _at_mnt_a(tmp_path):
    return dataclasses.replace(_cfg(tmp_path), agent_root="/mnt/a/Agent")


def test_cs_a_cell_exempt_from_a_root_is_denied_each_other_disk_below_it():
    fs = ("/mnt/a", "/mnt/b", "/mnt/with\\040space", "/mnt/a/Agent/org/data", "/mnt/a/x", "/srv")
    got = runnerplan._with_disks("/mnt/a/Agent/org", None, runnerplan.DENY_PATHS, _mounts(*fs))
    assert got == ("/mnt", "/media", "/mnt/b", "/mnt/with space", "/mnt/a/x")
    kept = ["/media", "/mnt/b", "/mnt/with space", "/mnt/a/x"]
    assert runnerplan._deny_paths("/mnt/a/Agent/org", None, got) == kept
    # its own folder is a disk, or a disk's name only starts like its own
    got = runnerplan._with_disks("/mnt/a", None, ("/mnt",), _mounts("/mnt/a", "/mnt/ab"))
    assert got == ("/mnt", "/mnt/ab")
    # a cell that is denied the whole root needs no mounts
    cell = isolation.CellPaths("/srv/c/s", "/srv/c/s/project", "/srv/c/s/sock", "/s", "/l")
    for own, c in (("/srv/x", None), ("/mnt/a/Agent/org", cell)):
        got = runnerplan._with_disks(own, c, runnerplan.DENY_PATHS, _mounts(root="/x"))
        assert got == runnerplan.DENY_PATHS


@pytest.mark.parametrize("argv", [["--script"], ["--teardown"]])
def test_cs_the_script_and_the_teardown_name_the_other_disk(tmp_path, argv, monkeypatch):
    out = io.StringIO()
    env = _mounts("/mnt/a", "/mnt/b")
    runnerplan.run(_at_mnt_a(tmp_path), ["org-ops", *argv], out, env, me="u")
    acl = [ln for ln in out.getvalue().splitlines() if "setfacl" in ln and "/mnt/b" in ln]
    assert acl
    denied = _acl_targets(out.getvalue(), "-m") | _acl_targets(out.getvalue(), "-x")
    assert "/mnt/b" in denied and not {"/mnt", "/mnt/a"} & denied


@pytest.mark.parametrize("rc", [0, 1])
def test_cs_a_disk_without_acls_stops_the_script_and_is_named(tmp_path, rc):
    disk = tmp_path / "it's a stick"
    disk.mkdir()
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "sudo").write_text(f"#!/bin/sh\nexit {rc}\n")
    (fake / "sudo").chmod(0o755)
    missing = str(tmp_path / "gone")
    [(_, text)] = runnerplan._deny_steps("u", "/x", None, (missing, str(disk)))
    r = subprocess.run(
        ["sh", "-euc", text + "\necho after"],
        env={"PATH": f"{fake}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert r.returncode == rc
    assert r.stdout == ("" if rc else "after\n")
    assert (f"cannot deny {disk} to the cell user" in r.stderr) == bool(rc)


@pytest.mark.parametrize("argv", [["--script"], ["--probe"], ["--teardown"], []])
@pytest.mark.parametrize("env", [_mounts(root="/x"), _mounts("/mnt/a", "/mnt/b\\012evil")])
def test_cs_mounts_that_cannot_be_trusted_refuse_the_cell(tmp_path, argv, env):
    out = io.StringIO()
    with pytest.raises(CctError, match="mount"):
        runnerplan.run(_at_mnt_a(tmp_path), ["org-ops", *argv], out, env, me="u")
    assert out.getvalue() == ""


def test_cs_the_probe_warns_about_world_readable_mounts_without_a_deny_entry():
    mounts = "\n".join(
        [
            "dev / ext4 rw 0 0",
            "proc /proc proc rw 0 0",
            "a /mnt/open ext4 rw 0 0",
            "b /mnt/walk\\040only xfs rw 0 0",
            "c /mnt/closed ext4 rw 0 0",
            "d /mnt/denied ext4 rw 0 0",
            "e /mnt/denied/inner ext4 rw 0 0",
            "f /home/x/hidden ext4 rw 0 0",
            "g /mnt/unreadable fuse.sshfs rw 0 0",
            "short line",
        ]
    )
    modes = {"/": "755", "/mnt": "755", "/home": "755", "/home/x": "750", "/mnt/open": "755",
             "/mnt/walk only": "711", "/mnt/closed": "750", "/home/x/hidden": "777"}  # fmt: skip

    def out(argv):
        return modes.get(argv[-1]) if argv[0] == "stat" else None

    env = runnerplan.Env(
        which=lambda t: None,
        read={"/proc/self/mounts": mounts}.get,
        exists=lambda p: False,
        out=out,
        uids=set,
    )
    checks = runnerplan.probe("acme", env, ("/mnt/denied",))
    (warn,) = [c for c in checks if c.name == "open mounts"]
    assert warn.status == "warn"
    assert ": /mnt/open, /mnt/walk only (add to CCT_RUNNER_DENY_PATHS" in warn.detail
    exempt = runnerplan.probe("acme", env, ())  # denied nothing: every open mount is named
    (warn,) = [c for c in exempt if c.name == "open mounts"]
    assert "/mnt/denied" not in modes and ": /mnt/open, /mnt/walk only (" in warn.detail
    assert [c for c in runnerplan.probe("acme", env) if c.name == "open mounts"] == []  # built-in
    quiet = runnerplan.probe("acme", env, ("/mnt",))
    assert [c for c in quiet if c.name == "open mounts"] == []


@pytest.mark.parametrize("fleet", [(), ("--fleet", "abl")])
def test_cs_the_probe_gets_what_this_cell_is_denied_not_the_whole_list(
    tmp_path, monkeypatch, fleet
):
    # a whole-org cell under /mnt is exempt from /mnt: the probe must not call its disks covered
    cfg = dataclasses.replace(_cfg(tmp_path), agent_root="/mnt/data/Agent")
    seen = []
    monkeypatch.setattr(runnerplan, "probe", lambda _slug, _env, deny: seen.append(deny) or [])
    env = _mounts("/mnt/data", "/mnt/b")
    runnerplan.run(cfg, ["org-ops", *fleet, "--probe"], io.StringIO(), env, me="u")
    assert seen == [("/mnt", "/media") if fleet else ("/media", "/mnt/b")]
