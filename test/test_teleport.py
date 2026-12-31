"""TELEPORT: two fake hosts. A fake `ssh` runs every remote command in a second home, and the
real rsync copies between them. No network, no engine, no real home."""

import dataclasses
import glob
import io
import json
import os
import shutil
import stat
import uuid as uuid_mod
from pathlib import Path
from types import SimpleNamespace

import pytest

from cct import archive, cli, mapping, move, privacy, settings
from cct import teleport as T
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError
from cct.resolve import World
from cct.transcripts import encode

FAKE_SSH = """#!/bin/sh
while :; do case "$1" in -o|-S) shift 2;; -*) shift;; *) break;; esac; done
shift
export HOME={remote} PATH={bin}:$PATH
cd "$HOME" && exec sh -c "$*"
"""


def _script(path, text):
    path.write_text(text)
    path.chmod(0o755)


def _old(path):
    os.utime(path, (1_000_000, 1_000_000))


def _tree(root):
    """relative path -> content, for every file under root."""
    return {str(p.relative_to(root)): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


@pytest.fixture
def hosts(iso, monkeypatch, tmp_path):
    """Host A (this one) with a mapped desktop agent; host B, a "Mac" reached by the fake ssh."""
    remote, fakebin = tmp_path / "mac home", tmp_path / "bin"
    remote.mkdir()
    fakebin.mkdir()
    _script(fakebin / "hostname", "#!/bin/sh\necho mac-host\n")
    _script(fakebin / "uname", "#!/bin/sh\necho Darwin\n")
    _script(tmp_path / "ssh", FAKE_SSH.format(remote=f"'{remote}'", bin=fakebin))
    cfg = Config.from_env({**iso.env, "CCT_SSH": str(tmp_path / "ssh")})
    home = Path(cfg.home)
    (home / ".cct").mkdir(parents=True, exist_ok=True)
    (home / ".cct" / "config").write_text("CCT_TELEPORT_HOSTS=mac\n")

    cwd = home / "Agent" / "voice"
    (cwd / "notes").mkdir(parents=True)
    (cwd / ".claude").mkdir()
    (cwd / "notes" / "plan.md").write_text("plan\n")
    (cwd / ".env").write_text("K=v\n")
    (cwd / ".claude" / "settings.json").write_text("{}")
    (cwd / ".claude" / "settings.local.json").write_text('{"permissions": "grant"}')
    (cwd / ".mcp.json").write_text('{"token": "t"}')
    (cwd / ".credentials.json").write_text("secret")

    uuid = str(uuid_mod.uuid4())
    project = Path(cfg.projects_dir) / encode(str(cwd))
    (project / uuid / "subagents").mkdir(parents=True)
    (project / "memory").mkdir()
    jf = project / f"{uuid}.jsonl"
    jf.write_text('{"cwd": "x", "n": 1}\n')
    (project / uuid / "subagents" / "agent-1.jsonl").write_text("{}\n")
    (project / "memory" / "MEMORY.md").write_text("m\n")
    (project / "other-session.jsonl").write_text("not mine\n")
    _old(jf)

    account = "claude-code-sessions/acct-1/org-1"
    app = home / ".config" / "Claude" / account
    app.mkdir(parents=True)
    desk = "local_" + str(uuid_mod.uuid4())
    entry = {
        "sessionId": desk,
        "cliSessionId": uuid,
        "cwd": str(cwd),
        "originCwd": str(cwd),
        "title": "Voice",
        "lastActivityAt": 5,
        "permissionMode": "bypassPermissions",
        "remoteMcpServersConfig": [{"headers": "Bearer secret"}],
        "enabledMcpTools": {"x": True},
    }
    (app / f"{desk}.json").write_text(json.dumps(entry))
    mac_app = remote / "Library" / "Application Support" / "Claude" / account
    mac_app.mkdir(parents=True)

    name = iso.name("voice")
    iso.write_mapping(name, cwd=str(cwd), uuid=uuid, fleet="cct")
    monkeypatch.setattr(T.hostcfg, "account_home", lambda: "")
    mac_cwd = remote / "Agent" / "voice"
    mac_project = remote / ".claude" / "projects" / T.project_key(str(mac_cwd))
    return SimpleNamespace(
        iso=iso, cfg=cfg, world=World(cfg), name=name, home=home, remote=remote, cwd=cwd,
        uuid=uuid, project=project, jf=jf, app=app, desk=desk, mac_app=mac_app,
        mac_cwd=mac_cwd, mac_project=mac_project, mac_jf=mac_project / f"{uuid}.jsonl",
        fakebin=fakebin, ssh=tmp_path / "ssh",
    )  # fmt: skip


def _run(h, **kw):
    out = io.StringIO()
    kw.setdefault("apply", True)
    rc = T.run(h.cfg, h.world, h.name, "mac", out=out, **kw)
    return rc, out.getvalue()


def _back(h, **kw):
    out = io.StringIO()
    kw.setdefault("apply", True)
    T.back(h.cfg, h.world, h.name, out=out, **kw)
    return out.getvalue()


def _refused(h, match, **kw):
    """Refused, and nothing was marked or sent."""
    with pytest.raises(CctError, match=match) as e:
        _run(h, **kw)
    assert mapping.load(h.cfg, h.name) is not None
    assert not os.path.exists(T._record_path(h.cfg, h.name))
    assert not h.mac_jf.exists()
    return e.value


def test_teleport_copies_marks_and_leaves_the_source_whole(hosts):
    h = hosts
    before = _tree(h.cwd), _tree(h.project), _tree(h.app)
    rc, out = _run(h)
    assert rc == 0
    # the conversation, its sidecar and memory; no other session of the same folder
    assert h.mac_jf.read_bytes() == h.jf.read_bytes()
    assert set(_tree(h.mac_project)) == {
        f"{h.uuid}.jsonl",
        f"{h.uuid}/subagents/agent-1.jsonl",
        "memory/MEMORY.md",
    }
    assert stat.S_IMODE(h.mac_jf.stat().st_mode) == 0o600
    # the folder, without grants, server settings or credentials
    assert set(_tree(h.mac_cwd)) == {".env", ".claude/settings.json", "notes/plan.md"}
    assert stat.S_IMODE((h.mac_cwd / ".env").stat().st_mode) == 0o600
    # the app's entry: allowlisted fields only, folders rewritten
    sent = json.loads((h.mac_app / f"{h.desk}.json").read_text())
    assert sent == {
        "sessionId": h.desk,
        "cliSessionId": h.uuid,
        "cwd": str(h.mac_cwd),
        "originCwd": str(h.mac_cwd),
        "title": "Voice",
        "lastActivityAt": 5,
        "isArchived": False,
    }
    # marked: archived as moved, recorded, noted; nothing of the source is gone or changed
    assert mapping.load(h.cfg, h.name) is None
    assert mapping.load_archived(h.cfg, h.name)["archive"]["moved_to"] == "mac"
    record = Path(T._record_path(h.cfg, h.name))
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    assert (h.cwd / "TELEPORTED-TO-MAC.md").exists()
    after = _tree(h.cwd), _tree(h.project), _tree(h.app)
    assert {k: v for k, v in after[0].items() if k != "TELEPORTED-TO-MAC.md"} == before[0]
    assert after[1:] == before[1:]
    assert "Quit the session in the app HERE" in out
    assert f"claude --desktop --resume {h.uuid}" in out
    with pytest.raises(CctError, match="already teleported"):
        _run(h)


def test_dry_run_sends_and_marks_nothing(hosts):
    rc, out = _run(hosts, apply=False)
    assert rc == 0 and "dry-run" in out
    assert _tree(hosts.remote) == {}
    assert mapping.load(hosts.cfg, hosts.name) is not None


def test_no_cwd_sends_the_conversation_only(hosts):
    _run(hosts, no_cwd=True)
    assert hosts.mac_jf.exists() and (hosts.mac_project / "memory" / "MEMORY.md").exists()
    assert not (hosts.mac_cwd / "notes").exists()


def test_session_can_be_named_by_the_desktop_id(hosts):
    hosts.iso.write_mapping(hosts.name, cwd=str(hosts.cwd), uuid="", fleet="cct")
    _run(hosts, session=hosts.desk)
    assert hosts.mac_jf.exists()
    _back(hosts)
    assert mapping.load(hosts.cfg, hosts.name)["uuid"] == hosts.uuid


# -- refusals ------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["name", "fleet", "undecided"])
def test_private_is_refused_without_override(hosts, monkeypatch, how):
    if how == "name":
        monkeypatch.setattr(privacy, "is_private", lambda c, n: n == hosts.name)
    elif how == "fleet":
        monkeypatch.setattr(privacy, "is_private_fleet", lambda c, f: f == "cct")
    else:
        monkeypatch.setattr(privacy, "undecided", lambda c: True)
    assert _refused(hosts, "private", force=True).exit_code == EXIT_BLOCKED


@pytest.mark.parametrize("where", ["below", "above"])
@pytest.mark.parametrize("archived", [False, True])
def test_a_private_agent_inside_or_above_the_folder_refuses_the_folder(
    hosts, monkeypatch, where, archived
):
    other = hosts.iso.name("secret")
    theirs = hosts.cwd / "sub" if where == "below" else hosts.cwd.parent
    theirs.mkdir(exist_ok=True)
    hosts.iso.write_mapping(other, cwd=str(theirs), uuid=str(uuid_mod.uuid4()))
    if archived:
        archive.run(hosts.cfg, hosts.world, [other], out=io.StringIO())
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == other)
    _refused(hosts, "--no-cwd")
    _run(hosts, no_cwd=True)  # the conversation itself is not theirs
    assert hosts.mac_jf.exists()


def test_a_private_agent_in_the_same_folder_refuses_even_without_it(hosts, monkeypatch):
    other = hosts.iso.name("twin")
    hosts.iso.write_mapping(other, cwd=str(hosts.cwd), uuid=str(uuid_mod.uuid4()))
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == other)
    _refused(hosts, "private", no_cwd=True)


def test_an_isolated_folder_refuses(hosts, monkeypatch):
    monkeypatch.setattr(T, "_isolated_folders", lambda c, said=None: [str(hosts.cwd / "cell")])
    _refused(hosts, "private")
    monkeypatch.setattr(T, "_isolated_folders", lambda c, said=None: [str(hosts.cwd.parent)])
    _refused(hosts, "private", no_cwd=True)


def test_isolated_folders_reads_org_and_fleet_rows(hosts, monkeypatch):
    rows = {
        ("fleet", "placed", "isolation"): {"state": "on", "project": "box"},
        ("fleet", "lost", "isolation"): {"state": "on"},
        ("fleet", "open", "isolation"): {"state": "off"},
    }
    monkeypatch.setattr(T.isolation, "load", lambda c: rows)
    monkeypatch.setattr(T.isolation, "resolve", lambda c, s, f: {"state": "on" if f == "o" else ""})
    monkeypatch.setattr(T.orgs, "folders", lambda c: ["o", "p"])
    monkeypatch.setattr(T.orgs, "org_folder_for", lambda c, fleet: "p" if fleet == "placed" else "")
    root = os.path.realpath(hosts.cfg.agent_root)
    # the unplaced fleet has no agent and no cell: an empty row closes nothing
    assert sorted(T._isolated_folders(hosts.cfg)) == [f"{root}/o", f"{root}/p/box"]


@pytest.fixture
def unplaced(hosts, monkeypatch):
    """One isolated fleet that belongs to no org; its agent works in a folder of its own."""
    root = Path(hosts.cfg.agent_root)
    cell = root / "orgone" / "cellproj"
    (cell / "sub").mkdir(parents=True)
    (root / "orgtwo" / "sibling").mkdir(parents=True)
    rows = {("fleet", "lonely", "isolation"): {"state": "on"}}
    monkeypatch.setattr(T.isolation, "load", lambda c: rows)
    monkeypatch.setattr(T.orgs, "folders", lambda c: [])
    monkeypatch.setattr(T.orgs, "org_folder_for", lambda c, fleet: "")
    hosts.cell, hosts.sibling, hosts.root = cell, root / "orgtwo" / "sibling", root
    return hosts


def _work_in(h, folder):
    """The trial agent works in `folder` (its session moves to that folder's key)."""
    shutil.move(h.project, Path(h.cfg.projects_dir) / encode(str(folder)))
    h.iso.write_mapping(h.name, cwd=str(folder), uuid=h.uuid, fleet="cct")


def test_an_unplaced_isolated_fleet_is_where_its_agents_work(unplaced):
    h = unplaced
    h.iso.write_mapping(h.iso.name("cell"), cwd=str(h.cell), fleet="lonely")
    gone = h.iso.name("old")
    h.iso.write_mapping(gone, cwd=str(h.cell / "sub"), fleet="lonely")
    archive.run(h.cfg, h.world, [gone], out=io.StringIO())
    h.iso.write_mapping(h.iso.name("nocwd"), cwd="", fleet="lonely")
    h.iso.write_mapping(h.iso.name("other"), cwd=str(h.sibling), fleet="elsewhere")
    assert sorted(T._isolated_folders(h.cfg)) == sorted(
        os.path.realpath(p) for p in (h.cell, h.cell / "sub")
    )


@pytest.mark.parametrize("where", ["there", "inside", "above"])
def test_an_unplaced_isolated_fleet_refuses_its_folder_and_the_ones_around_it(unplaced, where):
    h = unplaced
    h.iso.write_mapping(h.iso.name("cell"), cwd=str(h.cell), fleet="lonely")
    mine = {"there": h.cell, "inside": h.cell / "sub", "above": h.cell.parent}[where]
    _work_in(h, mine)
    # a folder above the cell holds it: refused when that folder is copied, not for the talk alone
    _refused(h, "private", no_cwd=where != "above")


def test_an_unplaced_isolated_fleet_leaves_a_sibling_org_folder_alone(unplaced):
    h = unplaced
    h.iso.write_mapping(h.iso.name("cell"), cwd=str(h.cell), fleet="lonely")
    _work_in(h, h.sibling)
    _run(h, no_cwd=True)
    assert h.mac_project.parent.exists()


def test_an_empty_isolated_fleet_closes_nothing_and_says_so(unplaced, capsys):
    h = unplaced
    h.iso.write_mapping(h.iso.name("other"), cwd=str(h.cell), fleet="elsewhere")
    assert T._isolated_folders(h.cfg) == []
    _work_in(h, h.sibling)
    _run(h, apply=False, no_cwd=True)
    assert "an isolated fleet has no agent and no folder" in capsys.readouterr().err
    _run(h, no_cwd=True)
    assert h.mac_project.parent.exists()


@pytest.fixture
def second(unplaced, monkeypatch, tmp_path):
    """Another view of the same host, with its own records."""
    h = unplaced
    other = tmp_path / "other-view"
    (other / "sessions").mkdir(parents=True)
    env = {**h.cfg.env, "CCT_DIR": str(other), "CCT_MAP_DIR": str(other / "sessions")}
    view = Config.from_env(env)
    monkeypatch.setattr(privacy, "views", lambda c: (view, c))
    h.other, h.view = other / "sessions", view
    return h


def _record(folder, name, **fields):
    (folder / f"{name}.json").write_text(json.dumps({"tmux_name": name, "uuid": "", **fields}))


def test_an_agent_in_a_second_view_closes_its_folder(second):
    h = second
    _record(h.other, h.iso.name("there"), cwd=str(h.cell), fleet="lonely")
    assert T._isolated_folders(h.cfg) == [os.path.realpath(h.cell)]
    _work_in(h, h.cell)
    _refused(h, "private", no_cwd=True)


@pytest.mark.parametrize("how", ["broken", "unreadable"])
def test_a_second_view_that_cannot_be_read_closes_the_root(second, how, capsys):
    h = second
    if how == "broken":
        (h.other / f"{h.iso.name('broken')}.json").write_text("{not json")
    else:
        h.other.rmdir()
        h.other.write_text("not a folder")
    _work_in(h, h.sibling)
    _refused(h, "private", no_cwd=True)
    assert "cannot read the mapping(s)" in capsys.readouterr().err


def test_a_mapping_without_a_folder_closes_the_root(second):
    h = second
    _record(h.other, h.iso.name("nowhere"), cwd="", fleet="lonely")
    assert T._isolated_folders(h.cfg) == [os.path.realpath(h.root)]


def test_a_cell_folder_directly_under_the_agent_root_is_closed(unplaced, monkeypatch):
    h = unplaced
    rows = {("fleet", "lonely", "isolation"): {"state": "on", "project": "direct"}}
    monkeypatch.setattr(T.isolation, "load", lambda c: rows)
    (h.root / "direct").mkdir()
    assert os.path.realpath(h.root / "direct") in T._isolated_folders(h.cfg)
    _work_in(h, h.root / "direct")
    _refused(h, "private", no_cwd=True)


@pytest.fixture
def celled(unplaced, monkeypatch):
    """The unplaced fleet has a cell folder, and no agent."""
    rows = {("fleet", "lonely", "isolation"): {"state": "on", "project": "cellproj"}}
    monkeypatch.setattr(T.isolation, "load", lambda c: rows)
    monkeypatch.setattr(T.orgs, "folders", lambda c: ["orgone"])
    return unplaced


def test_an_unplaced_fleet_with_a_cell_and_no_mapping_closes_only_the_cell(celled):
    h = celled
    assert T._isolated_folders(h.cfg) == [os.path.realpath(h.cell)]
    _work_in(h, h.cell)
    _refused(h, "private", no_cwd=True)
    shutil.move(Path(h.cfg.projects_dir) / encode(str(h.cell)), h.project)
    _work_in(h, h.sibling)
    _run(h, no_cwd=True)


def test_an_agent_without_a_folder_beside_a_cell_still_closes_the_root(celled):
    h = celled
    h.iso.write_mapping(h.iso.name("nocwd"), cwd="", fleet="lonely")
    assert os.path.realpath(h.root) in T._isolated_folders(h.cfg)
    _work_in(h, h.sibling)
    _refused(h, "private", no_cwd=True)


def test_an_empty_isolated_fleet_beside_a_broken_mapping_still_refuses_everything(unplaced):
    h = unplaced
    broken = h.iso.name("broken")
    h.iso.write_mapping(broken, cwd=str(h.cell), fleet="elsewhere")
    for path in glob.glob(f"{h.cfg.map_dir}/**/{broken}*", recursive=True):
        Path(path).write_text("{not json")
    _work_in(h, h.sibling)
    _refused(h, "private", no_cwd=True)


def test_an_unplaced_isolated_fleet_with_no_folder_known_refuses_everything(unplaced):
    h = unplaced
    h.iso.write_mapping(h.iso.name("nocwd"), cwd="", fleet="lonely")
    _work_in(h, h.sibling)
    _refused(h, "private", no_cwd=True)
    assert T._isolated_folders(h.cfg) == [os.path.realpath(h.root)]


def test_an_undecided_privacy_still_refuses(unplaced, monkeypatch):
    monkeypatch.setattr(privacy, "undecided", lambda c: True)
    _refused(unplaced, "private", no_cwd=True)


@pytest.mark.parametrize("archived", [False, True])
def test_a_mapping_nobody_can_read_opens_the_whole_root_and_is_named(unplaced, archived, capsys):
    h = unplaced
    h.iso.write_mapping(h.iso.name("cell"), cwd=str(h.cell), fleet="lonely")
    broken = h.iso.name("broken")
    h.iso.write_mapping(broken, cwd=str(h.cell), fleet="lonely")
    if archived:
        archive.run(h.cfg, h.world, [broken], out=io.StringIO())
    for path in (
        h.iso.mapping_path(broken),
        *glob.glob(f"{h.cfg.map_dir}/**/{broken}*", recursive=True),
    ):
        if os.path.isfile(path):
            Path(path).write_text("{not json")
    _work_in(h, h.sibling)
    _refused(h, "private", no_cwd=True)
    assert broken in capsys.readouterr().err


def test_the_cell_of_an_unplaced_fleet_is_the_whole_folder_under_every_org(unplaced, monkeypatch):
    h = unplaced
    rows = {("fleet", "lonely", "isolation"): {"state": "on", "project": "cellproj"}}
    monkeypatch.setattr(T.isolation, "load", lambda c: rows)
    monkeypatch.setattr(T.orgs, "folders", lambda c: ["orgone", "orgtwo", "orgthree"])
    (h.root / "orgone" / "cellproj" / "other").mkdir()
    h.iso.write_mapping(h.iso.name("cell"), cwd=str(h.cell / "sub"), fleet="lonely")
    cell = os.path.realpath(h.cell)
    assert cell in T._isolated_folders(h.cfg)
    assert not [f for f in T._isolated_folders(h.cfg) if "orgthree" in f or "orgtwo" in f]
    _work_in(h, h.cell / "other")
    _refused(h, "private", no_cwd=True)
    shutil.move(Path(h.cfg.projects_dir) / encode(str(h.cell / "other")), h.project)
    _work_in(h, h.sibling)
    _run(h, no_cwd=True)


def test_a_session_of_another_mapping_is_refused_even_in_the_same_folder(hosts):
    foreign = str(uuid_mod.uuid4())
    (hosts.project / f"{foreign}.jsonl").write_text("theirs\n")
    hosts.iso.write_mapping(
        hosts.iso.name("twin"), cwd=str(hosts.cwd), uuid="", history=[{"uuid": foreign}]
    )
    _refused(hosts, "another agent's mapping", session=foreign)


def test_a_session_needs_exactly_one_transcript_under_the_folder(hosts):
    _refused(hosts, "0 transcripts", session=str(uuid_mod.uuid4()))
    elsewhere = str(uuid_mod.uuid4())
    other = Path(hosts.cfg.projects_dir) / "-somewhere-else"
    other.mkdir()
    (other / f"{elsewhere}.jsonl").write_text("x\n")
    _refused(hosts, "not under the folder", session=elsewhere)
    shutil.copy(hosts.jf, other / hosts.jf.name)
    _refused(hosts, "2 transcripts")
    _refused(hosts, "--session wants", session="../../etc")


def test_bad_sources_are_refused(hosts):
    def agent(**fields):
        base = {"cwd": str(hosts.cwd), "uuid": hosts.uuid, "fleet": "cct"}
        hosts.iso.write_mapping(hosts.name, **{**base, **fields})

    agent(engine="codex")
    _refused(hosts, "only claude")
    agent(cwd=str(hosts.cwd / "gone"))
    _refused(hosts, "no usable folder")
    agent(cwd=str(hosts.home))
    _refused(hosts, "not a folder that can be copied")
    agent(uuid="")
    _refused(hosts, "no session to copy")
    hosts.name = hosts.iso.name("nobody")
    with pytest.raises(CctError, match="no saved mapping"):
        _run(hosts)


def test_only_hosts_of_the_own_profile_are_targets(hosts):
    (hosts.home / ".cct" / "config").write_text("")
    env = {**hosts.cfg.env, "CCT_TELEPORT_HOSTS": "mac"}  # the environment does not count
    hosts.cfg = Config.from_env(env)
    _refused(hosts, "not a teleport target", force=True)


def test_this_machine_and_a_garbled_probe_are_refused(hosts):
    _script(hosts.fakebin / "hostname", f"#!/bin/sh\necho {os.uname().nodename}\n")
    _refused(hosts, "THIS machine")
    _script(hosts.fakebin / "hostname", "#!/bin/sh\nexit 0\n")
    _refused(hosts, "cannot read the host")


@pytest.mark.parametrize("bad", [".ssh/x", ".claude-b/y", "Library/z", ".config", "."])
def test_to_cwd_may_not_be_a_home_or_settings_tree(hosts, bad):
    _refused(hosts, "not a folder to copy into", to_cwd=os.path.normpath(f"{hosts.remote}/{bad}"))


def test_to_cwd_behind_a_link_is_judged_where_it_leads(hosts):
    (hosts.remote / ".ssh").mkdir()
    (hosts.remote / "inno").symlink_to(hosts.remote / ".ssh")
    _refused(hosts, "leads to", to_cwd=str(hosts.remote / "inno"))


def test_a_repository_on_the_target_is_not_merged(hosts):
    (hosts.mac_cwd / ".git").mkdir(parents=True)
    _refused(hosts, "never merged", force=True)
    _run(hosts, no_cwd=True)
    assert hosts.mac_jf.exists()


def test_a_linked_worktree_is_not_copied(hosts):
    (hosts.cwd / ".git").write_text("gitdir: /elsewhere\n")
    _refused(hosts, "linked git worktree")


def test_no_room_on_the_target(hosts, monkeypatch):
    monkeypatch.setattr(move, "_free_bytes", lambda c, h, p: 1)
    _refused(hosts, "is free there")


def test_an_rsync_without_the_options_stops_before_any_copy(hosts):
    _script(hosts.fakebin / "rsync", "#!/bin/sh\nexit 1\n")
    _refused(hosts, "rsync on mac does not do")


@pytest.mark.parametrize("why", ["prefix", "longer", "link"])
def test_a_diverged_copy_on_the_target_is_never_overwritten(hosts, why):
    hosts.mac_project.mkdir(parents=True)
    if why == "link":
        hosts.mac_jf.symlink_to(hosts.remote / "elsewhere")
    else:
        hosts.mac_jf.write_text("own turns\n" * (1 if why == "prefix" else 100))
    before = None if why == "link" else hosts.mac_jf.read_bytes()
    with pytest.raises(CctError, match="is a link" if why == "link" else "not a prefix"):
        _run(hosts, force=True)
    assert why == "link" or hosts.mac_jf.read_bytes() == before
    assert mapping.load(hosts.cfg, hosts.name) is not None
    assert not (hosts.mac_cwd / "notes").exists()


def test_an_older_prefix_there_is_extended(hosts):
    hosts.mac_project.mkdir(parents=True)
    hosts.mac_jf.write_bytes(hosts.jf.read_bytes()[:5])
    _run(hosts)
    assert hosts.mac_jf.read_bytes() == hosts.jf.read_bytes()


def test_newer_files_there_are_kept_and_listed_older_ones_backed_up(hosts):
    (hosts.mac_cwd / "notes").mkdir(parents=True)
    (hosts.mac_cwd / "notes" / "plan.md").write_text("newer there\n")
    os.utime(hosts.mac_cwd / "notes" / "plan.md", (4_000_000_000, 4_000_000_000))
    (hosts.mac_cwd / ".env").write_text("OLD=1\n")
    _old(hosts.mac_cwd / ".env")
    _, out = _run(hosts)
    assert (hosts.mac_cwd / "notes" / "plan.md").read_text() == "newer there\n"
    assert "kept the newer" in out and "notes/plan.md" in out
    kept = list((hosts.remote / ".cct-teleport").glob("*/cwd/.env"))
    assert [p.read_text() for p in kept] == ["OLD=1\n"]


def test_links_that_leave_the_project_folder_are_not_followed(hosts, tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "diary").write_text("secret")
    side = hosts.project / hosts.uuid
    (side / "leak").symlink_to(private / "diary")
    (side / "leakdir").symlink_to(private)
    (side / "mine").symlink_to(hosts.project / "memory")
    (side / "again").symlink_to(hosts.project / "memory")
    _, out = _run(hosts)
    sent = _tree(hosts.mac_project / hosts.uuid)
    assert b"secret" not in sent.values()
    assert sent["mine/MEMORY.md"] == b"m\n"
    assert out.count("leads to another folder") == 2


def test_a_memory_folder_that_is_a_link_elsewhere_is_skipped(hosts, tmp_path):
    shutil.move(hosts.project / "memory", tmp_path / "mem")
    (hosts.project / "memory").symlink_to(tmp_path / "mem")
    _, out = _run(hosts)
    assert not (hosts.mac_project / "memory").exists()
    assert "skipped" in out


@pytest.mark.parametrize("desk_there", ["exists", "no-folder", "no-entry"])
def test_the_app_entry_is_never_overwritten_or_forced_in(hosts, desk_there):
    if desk_there == "exists":
        (hosts.mac_app / f"{hosts.desk}.json").write_text("theirs")
    elif desk_there == "no-folder":
        hosts.mac_app.rmdir()
    else:
        (hosts.app / f"{hosts.desk}.json").unlink()
    _, out = _run(hosts)
    said = {
        "exists": "left as it is",
        "no-folder": "entry not written",
        "no-entry": "nothing to copy",
    }
    assert said[desk_there] in out
    if desk_there == "exists":
        assert (hosts.mac_app / f"{hosts.desk}.json").read_text() == "theirs"
    else:
        assert not (hosts.mac_app / f"{hosts.desk}.json").exists()


@pytest.mark.parametrize("step", ["grows", "damaged", "archive"])
def test_a_failure_halfway_marks_nothing_and_a_rerun_works(hosts, monkeypatch, step):
    real_push, real_run = T._push, archive.run
    if step == "grows":

        def push(cfg, host, src, dst, **kw):
            real_push(cfg, host, src, dst, **kw)
            if src == str(hosts.jf):
                with open(hosts.jf, "a") as fh:
                    fh.write("more\n")

        monkeypatch.setattr(T, "_push", push)
    elif step == "damaged":

        def push(cfg, host, src, dst, **kw):
            real_push(cfg, host, src, dst, **kw)
            if src == str(hosts.jf):
                Path(dst).write_text("damaged")

        monkeypatch.setattr(T, "_push", push)
    else:

        def boom(*a, **k):
            raise CctError("archive said no", 1)

        monkeypatch.setattr(archive, "run", boom)
    with pytest.raises(CctError):
        _run(hosts)
    assert mapping.load(hosts.cfg, hosts.name) is not None
    assert not os.path.exists(T._record_path(hosts.cfg, hosts.name))
    assert not (hosts.cwd / "TELEPORTED-TO-MAC.md").exists()
    monkeypatch.setattr(T, "_push", real_push)
    monkeypatch.setattr(archive, "run", real_run)
    _old(hosts.jf)
    _run(hosts)
    assert mapping.load(hosts.cfg, hosts.name) is None


def test_privacy_is_asked_again_before_the_first_byte(hosts, monkeypatch):
    answers = iter([False, True])
    monkeypatch.setattr(privacy, "is_private_fleet", lambda c, f: next(answers))
    _refused(hosts, "private")


def test_a_fresh_transcript_waits_or_takes_force(hosts):
    os.utime(hosts.jf)
    _refused(hosts, "mid-turn")
    _run(hosts, force=True)


@pytest.mark.parametrize(
    ("state", "human", "me", "match"),
    [
        ("working", False, "", "mid-turn or busy"),
        ("idle", True, "", "attached human"),
        ("idle", False, "me", "another session"),
    ],
)
def test_a_live_pane_that_is_in_use_is_refused(hosts, monkeypatch, state, human, me, match):
    monkeypatch.setattr(T.monitor, "classify", lambda *a: state)
    monkeypatch.setattr(move, "_self_name", lambda *a: hosts.name if me else "")
    hosts.world = SimpleNamespace(
        has_live=lambda n: True, tmux=SimpleNamespace(has_human_client=lambda n: human)
    )
    _refused(hosts, match)


@pytest.mark.parametrize("ends", ["ok", "no-kill", "copy-fails"])
def test_a_live_idle_pane_is_stopped_and_resumed_if_the_copy_fails(hosts, monkeypatch, ends):
    calls = []
    live = [True]

    def kill(*a):
        calls.append("kill")
        live[0] = ends == "no-kill"
        return 1 if ends == "no-kill" else 0

    monkeypatch.setattr(T.monitor, "classify", lambda *a: "idle")
    monkeypatch.setattr(move, "remote_kill", kill)
    monkeypatch.setattr(move, "resume_source", lambda c, n: calls.append("resume") or 0)
    monkeypatch.setattr(World, "has_live", lambda self, n: live[0])
    monkeypatch.setattr(hosts.world.tmux, "has_human_client", lambda n: False)
    if ends == "copy-fails":
        monkeypatch.setattr(T, "_copy", lambda *a: (_ for _ in ()).throw(CctError("x", 1)))
    if ends == "ok":
        monkeypatch.setattr(archive, "refuse_live", lambda *a: None)
        _run(hosts)
        assert calls == ["kill"]
    else:
        with pytest.raises(CctError):
            _run(hosts)
        assert calls == (["kill"] if ends == "no-kill" else ["kill", "resume"])


def test_a_long_folder_name_is_refused():
    with pytest.raises(CctError, match="200"):
        T.project_key("/x" * 150)


# -- the pane shape (the target runs cct) ---------------------------------------------------


def test_a_target_with_cct_goes_through_move_after_the_prefix_guard(hosts, monkeypatch):
    _script(hosts.fakebin / "uname", "#!/bin/sh\necho Linux\n")
    seen = []
    monkeypatch.setattr(T, "_has_cct", lambda c, h: True)
    monkeypatch.setattr(move, "run", lambda *a, **k: seen.append((a[2], a[3], k["apply"])) or 0)
    assert _run(hosts)[0] == 0 and _run(hosts, apply=False)[0] == 0
    assert seen == [([hosts.name], "mac", True), ([hosts.name], "mac", False)]
    with pytest.raises(CctError, match="--desktop"):
        _run(hosts, no_cwd=True)
    hosts.mac_project.mkdir(parents=True)
    hosts.mac_jf.write_text("own turns\n")
    with pytest.raises(CctError, match="not a prefix"):
        _run(hosts)


def test_has_cct_asks_for_the_banner(hosts, monkeypatch):
    said = SimpleNamespace(returncode=0, stdout="cct 1.0")
    monkeypatch.setattr(T.remote, "run", lambda *a: said)
    monkeypatch.setattr(T.remote, "is_cct_banner", lambda s: s.startswith("cct"))
    assert T._has_cct(hosts.cfg, "mac")


# -- back -------------------------------------------------------------------------------------


def _git(folder, head="ref: refs/heads/main\n", ref="1\n"):
    top = folder / ".git"
    (top / "refs" / "heads").mkdir(parents=True, exist_ok=True)
    (top / "HEAD").write_text(head)
    (top / "refs" / "heads" / "main").write_text(ref)


def test_back_brings_the_newer_turns_and_unmarks(hosts):
    _run(hosts)
    with open(hosts.mac_jf, "a") as fh:
        fh.write("made on the mac\n")
    (hosts.mac_cwd / "new.md").write_text("new")
    (hosts.mac_project / "memory" / "MEMORY.md").write_text("m2 longer\n")
    assert "dry-run" in _back(hosts, apply=False)
    assert mapping.load(hosts.cfg, hosts.name) is None
    assert not (hosts.cwd / "new.md").exists()
    _back(hosts)
    assert hosts.jf.read_bytes() == hosts.mac_jf.read_bytes()
    assert (hosts.cwd / "new.md").read_text() == "new"
    assert (hosts.cwd / ".mcp.json").exists()
    assert (hosts.project / "memory" / "MEMORY.md").read_text() == "m2 longer\n"
    assert mapping.load(hosts.cfg, hosts.name)["uuid"] == hosts.uuid
    assert not os.path.exists(T._record_path(hosts.cfg, hosts.name))
    with pytest.raises(CctError, match="no teleport"):
        _back(hosts)


def test_back_lists_the_files_it_keeps_because_they_are_newer_here(hosts):
    _run(hosts)
    for f in (hosts.cwd / "notes" / "plan.md", hosts.project / "memory" / "MEMORY.md"):
        f.write_text("changed at home\n")
        os.utime(f, (4_000_000_000, 4_000_000_000))
    out = _back(hosts)
    assert "plan.md" in out and "MEMORY.md" in out
    assert (hosts.cwd / "notes" / "plan.md").read_text() == "changed at home\n"


def test_back_follows_a_forked_session(hosts):
    _run(hosts)
    new = str(uuid_mod.uuid4())
    (hosts.mac_project / f"{new}.jsonl").write_text("forked\n")
    entry = hosts.mac_app / f"{hosts.desk}.json"
    entry.write_text(json.dumps({**json.loads(entry.read_text()), "cliSessionId": new}))
    _back(hosts)
    assert mapping.load(hosts.cfg, hosts.name)["uuid"] == new
    assert (hosts.project / f"{new}.jsonl").read_text() == "forked\n"
    assert hosts.jf.exists()


@pytest.mark.parametrize("entry", ["garbage", '{"sessionId": "local_other"}', None])
def test_back_reads_only_our_entry(hosts, entry):
    _run(hosts)
    path = hosts.mac_app / f"{hosts.desk}.json"
    path.unlink() if entry is None else path.write_text(entry)
    _back(hosts)
    assert mapping.load(hosts.cfg, hosts.name)["uuid"] == hosts.uuid


def test_back_refuses_a_session_id_that_is_none_or_someone_elses(hosts):
    _run(hosts)
    path = hosts.mac_app / f"{hosts.desk}.json"
    path.write_text(json.dumps({"sessionId": hosts.desk, "cliSessionId": "../../x"}))
    with pytest.raises(CctError, match="no valid session"):
        _back(hosts)
    theirs = str(uuid_mod.uuid4())
    hosts.iso.write_mapping(hosts.iso.name("twin"), uuid=theirs)
    path.write_text(json.dumps({"sessionId": hosts.desk, "cliSessionId": theirs}))
    with pytest.raises(CctError, match="another agent"):
        _back(hosts)


@pytest.mark.parametrize("side", ["here", "forked", "link", "gone"])
def test_back_refuses_when_the_two_went_apart(hosts, monkeypatch, side):
    _run(hosts)
    match = "not a prefix"
    if side == "here":
        with open(hosts.jf, "a") as fh:
            fh.write("resumed at home\n")
    elif side == "forked":
        new = str(uuid_mod.uuid4())
        (hosts.mac_project / f"{new}.jsonl").write_text("forked\n")
        entry = hosts.mac_app / f"{hosts.desk}.json"
        entry.write_text(json.dumps({"sessionId": hosts.desk, "cliSessionId": new}))
        hosts.jf.write_text("home went on\n")
    elif side == "link":
        os.replace(hosts.jf, hosts.project / "kept")
        hosts.jf.symlink_to(hosts.project / "kept")
        match = "is a link"
    else:
        hosts.mac_jf.unlink()
        match = "not a transcript"
    mine = hosts.jf.read_bytes()
    with pytest.raises(CctError, match=match):
        _back(hosts)
    assert hosts.jf.read_bytes() == mine
    assert mapping.load(hosts.cfg, hosts.name) is None


def test_back_stops_when_the_copy_is_not_what_was_read(hosts, monkeypatch):
    _run(hosts)
    real = T._pull

    def pull(cfg, host, src, dst, **kw):
        real(cfg, host, src, dst, **kw)
        Path(dst).write_text("other")

    monkeypatch.setattr(T, "_pull", pull)
    with pytest.raises(CctError, match="changed while"):
        _back(hosts)
    assert mapping.load(hosts.cfg, hosts.name) is None


def test_back_refuses_private_and_a_lost_mapping(hosts, monkeypatch):
    _run(hosts)
    new = str(uuid_mod.uuid4())
    (hosts.mac_project / f"{new}.jsonl").write_text("x\n")
    entry = hosts.mac_app / f"{hosts.desk}.json"
    entry.write_text(json.dumps({"sessionId": hosts.desk, "cliSessionId": new}))
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == new)
    with pytest.raises(CctError, match="private"):
        _back(hosts)
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == hosts.name)
    with pytest.raises(CctError, match="private"):
        _back(hosts)
    monkeypatch.setattr(T.mapping, "load", lambda *a, **k: None)
    with pytest.raises(CctError, match="is gone"):
        _back(hosts)


def test_back_with_the_repository_unchanged_brings_it_and_keeps_the_old_one(hosts):
    _git(hosts.cwd)
    _run(hosts)
    _git(hosts.mac_cwd, ref="2 on the mac\n")
    out = _back(hosts)
    assert (hosts.cwd / ".git" / "refs" / "heads" / "main").read_text() == "2 on the mac\n"
    kept = list(hosts.cwd.parent.glob("voice.git.teleport-*"))
    assert (kept[0] / "refs" / "heads" / "main").read_text() == "1\n"
    assert str(kept[0]) in out


@pytest.mark.parametrize("why", ["changed", "worktrees"])
def test_back_leaves_the_folder_when_the_repository_moved_on_here(hosts, why):
    _git(hosts.cwd)
    _run(hosts)
    (hosts.mac_cwd / "new.md").write_text("new")
    if why == "changed":
        _git(hosts.cwd, ref="home commit\n")
    else:
        (hosts.cwd / ".git" / "worktrees" / "w").mkdir(parents=True)
    out = _back(hosts)
    assert "NOT brought back" in out
    assert not (hosts.cwd / "new.md").exists()
    assert mapping.load(hosts.cfg, hosts.name) is not None


def test_back_puts_the_repository_back_if_the_copy_fails(hosts, monkeypatch):
    _git(hosts.cwd)
    _run(hosts)
    monkeypatch.setattr(T, "_pull", lambda *a, **k: (_ for _ in ()).throw(CctError("cut", 1)))
    with pytest.raises(CctError, match="cut"):
        _back(hosts)
    assert (hosts.cwd / ".git" / "HEAD").exists()


def test_back_after_no_cwd_brings_the_conversation_only(hosts):
    _run(hosts, no_cwd=True)
    hosts.mac_cwd.mkdir(parents=True, exist_ok=True)
    (hosts.mac_cwd / "new.md").write_text("new")
    _back(hosts)
    assert not (hosts.cwd / "new.md").exists()


# -- transport failures and the verb ----------------------------------------------------------


@pytest.mark.parametrize("fail", ["command", "size", "push", "index"])
def test_a_transport_failure_is_said_and_marks_nothing(hosts, monkeypatch, fail):
    if fail == "command":
        _script(hosts.ssh, "#!/bin/sh\nexit 255\n")
        match = "a command on 'mac' failed"
    elif fail == "size":
        _script(hosts.fakebin / "wc", "#!/bin/sh\necho nonsense\n")
        hosts.mac_project.mkdir(parents=True)
        hosts.mac_jf.write_bytes(hosts.jf.read_bytes())
        match = "could not read"
    elif fail == "push":
        monkeypatch.setattr(
            move, "_rsync", lambda *a, **k: SimpleNamespace(returncode=12, stderr="full")
        )
        match = "copying .* failed"
    else:
        _script(hosts.fakebin / "ln", "#!/bin/sh\nexit 1\n")
        match = "index entry could not be written"
    with pytest.raises(CctError, match=match):
        _run(hosts)
    assert mapping.load(hosts.cfg, hosts.name) is not None


def test_a_failing_compare_or_pull_is_said(hosts, monkeypatch):
    bad = SimpleNamespace(returncode=23, stdout="", stderr="")
    monkeypatch.setattr(T.subprocess, "run", lambda *a, **k: bad)
    with pytest.raises(CctError, match="could not compare"):
        T._newer(hosts.cfg, "mac", "a", "b", pull=True, exclude=())
    with pytest.raises(CctError, match="copying from mac failed"):
        T._pull(hosts.cfg, "mac", "a", "b", is_dir=False)


def test_the_verb(hosts, monkeypatch):
    seen = []
    monkeypatch.setattr(T, "run", lambda *a, **k: seen.append((a[2:], k)) or 0)
    monkeypatch.setattr(T, "back", lambda *a, **k: seen.append((a[2:], k)) or 0)
    cli.cmd_teleport(hosts.cfg, [hosts.name, "mac", "--apply", "--no-cwd", "--session", "s"])
    cli.cmd_teleport(hosts.cfg, [hosts.name, "--back"])
    assert seen == [
        ((hosts.name, "mac"), {"apply": True, "no_cwd": True, "session": "s"}),
        ((hosts.name,), {"apply": False}),
    ]
    for argv in ([hosts.name], [hosts.name, "--back", "--force"]):
        with pytest.raises(CctError, match="usage"):
            cli.cmd_teleport(hosts.cfg, argv)


def test_the_app_data_folder_of_each_system():
    assert T._app_dir("/h", "Darwin") == "/h/Library/Application Support/Claude"
    assert T._app_dir("/h", "Linux") == "/h/.config/Claude"
    assert T._app_dir("/h", "Linux", "/x") == "/x/Claude"


def test_a_bare_session_without_sidecar_memory_env_or_app_entry(hosts):
    shutil.rmtree(hosts.project / hosts.uuid)
    shutil.rmtree(hosts.project / "memory")
    (hosts.cwd / ".env").unlink()
    (hosts.app / f"{hosts.desk}.json").unlink()
    _run(hosts)
    assert set(_tree(hosts.mac_project)) == {f"{hosts.uuid}.jsonl"}
    (hosts.mac_cwd / "new.md").write_text("new")
    _back(hosts)  # no app entry recorded: the recorded session comes home
    assert (hosts.cwd / "new.md").read_text() == "new"


def test_a_newer_memory_note_on_the_target_is_kept(hosts):
    note = hosts.mac_project / "memory" / "MEMORY.md"
    note.parent.mkdir(parents=True)
    note.write_text("written on the mac\n")
    os.utime(note, (4_000_000_000, 4_000_000_000))
    _, out = _run(hosts)
    assert note.read_text() == "written on the mac\n"
    assert "kept the newer" in out and "memory/MEMORY.md" in out


def test_a_failed_way_back_without_a_repository_is_just_said(hosts, monkeypatch):
    _run(hosts)
    real = T._pull

    def pull(cfg, host, src, dst, **kw):
        if kw["is_dir"]:
            raise CctError("cut", 1)
        real(cfg, host, src, dst, **kw)

    monkeypatch.setattr(T, "_pull", pull)
    with pytest.raises(CctError, match="cut"):
        _back(hosts)
    assert mapping.load(hosts.cfg, hosts.name) is None


@pytest.mark.parametrize("boom", [OSError("disk"), KeyboardInterrupt()])
def test_any_failure_after_the_kill_resumes_the_source(hosts, monkeypatch, boom):
    calls = []
    monkeypatch.setattr(T.monitor, "classify", lambda *a: "idle")
    monkeypatch.setattr(move, "remote_kill", lambda *a: 0)
    monkeypatch.setattr(move, "resume_source", lambda c, n: calls.append("resume") or 0)
    monkeypatch.setattr(World, "has_live", lambda self, n: True)
    monkeypatch.setattr(hosts.world.tmux, "has_human_client", lambda n: False)

    def broken(*a):
        raise boom

    monkeypatch.setattr(T, "_copy", broken)
    with pytest.raises(type(boom)):
        _run(hosts)
    assert calls == ["resume"]


@pytest.mark.parametrize("held", [2, 99])
def test_the_archive_is_tried_again_while_the_pane_is_still_held(hosts, monkeypatch, held):
    real, tries = archive.run, []

    def stale(*a, **k):
        tries.append(1)
        if len(tries) <= held:
            raise CctError("pty-held", EXIT_BLOCKED)
        return real(*a, **k)

    monkeypatch.setattr(archive, "run", stale)
    monkeypatch.setattr(T.time, "sleep", lambda s: None)
    if held == 2:
        _run(hosts)
        assert len(tries) == 3 and mapping.load(hosts.cfg, hosts.name) is None
    else:
        with pytest.raises(CctError, match="pty-held"):
            _run(hosts)
        assert not os.path.exists(T._record_path(hosts.cfg, hosts.name))


def test_back_gives_the_mapping_the_session_that_travelled_and_keeps_the_old_one(hosts):
    other = str(uuid_mod.uuid4())
    named = hosts.project / f"{other}.jsonl"
    named.write_text("another talk of mine\n")
    _old(named)
    (hosts.app / f"{hosts.desk}.json").unlink()
    _run(hosts, session=other)  # not the mapping's own session
    _back(hosts)
    m = mapping.load(hosts.cfg, hosts.name)
    assert m["uuid"] == other
    assert hosts.uuid in [h["uuid"] for h in m["history"]]


@pytest.mark.parametrize("made_git", [True, False])
def test_back_never_leaves_half_a_repository(hosts, monkeypatch, made_git):
    _git(hosts.cwd)
    _run(hosts)
    _git(hosts.mac_cwd, ref="2\n")
    real = T._pull

    def pull(cfg, host, src, dst, **kw):
        if not kw["is_dir"]:
            return real(cfg, host, src, dst, **kw)
        if made_git:
            (hosts.cwd / ".git").mkdir()
            (hosts.cwd / ".git" / "HEAD").write_text("half")
        raise KeyboardInterrupt

    monkeypatch.setattr(T, "_pull", pull)
    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        T.back(hosts.cfg, hosts.world, hosts.name, apply=True, out=out)
    assert (hosts.cwd / ".git" / "refs" / "heads" / "main").read_text() == "1\n"
    halves = list(hosts.cwd.parent.glob("voice.git.teleport-*.partial"))
    assert len(halves) == int(made_git)
    assert not halves or str(halves[0]) in out.getvalue()
    assert "as it was" in out.getvalue()


def test_back_checks_the_transcript_before_the_folder_is_touched(hosts, monkeypatch):
    _run(hosts)
    (hosts.mac_cwd / "new.md").write_text("new")
    real = T._pull

    def pull(cfg, host, src, dst, **kw):
        real(cfg, host, src, dst, **kw)
        Path(dst).write_text("damaged")

    monkeypatch.setattr(T, "_pull", pull)
    with pytest.raises(CctError, match="changed while"):
        _back(hosts)
    assert not (hosts.cwd / "new.md").exists()


def test_the_dry_run_says_how_many_env_files_travel(hosts):
    assert ".env files: 1 travel" in _run(hosts, apply=False)[1]
    assert ".env files: 0 travel" in _run(hosts, apply=False, no_cwd=True)[1]


# -- a desktop session without a mapping ------------------------------------------------------


@pytest.fixture
def bare(hosts, monkeypatch):
    """The same session, but cct has no mapping for it: named by the app entry and its folder."""
    os.unlink(hosts.iso.mapping_path(hosts.name))
    hosts.name = hosts.iso.name("unmapped")
    monkeypatch.setattr(T.orgs, "folders", lambda c: ["voiceorg"])
    cwd = Path(hosts.cfg.agent_root) / "voiceorg" / "voice"
    shutil.copytree(hosts.cwd, cwd)
    project = Path(hosts.cfg.projects_dir) / encode(str(cwd))
    shutil.copytree(hosts.project, project)
    shutil.rmtree(hosts.project)
    entry = hosts.app / f"{hosts.desk}.json"
    entry.write_text(
        json.dumps({**json.loads(entry.read_text()), "cwd": str(cwd), "originCwd": str(cwd)})
    )
    hosts.cwd, hosts.project, hosts.jf = cwd, project, project / f"{hosts.uuid}.jsonl"
    _old(hosts.jf)
    mac = hosts.remote / "there"
    hosts.kw = {"session": hosts.desk, "cwd": str(cwd), "to_cwd": str(mac)}
    hosts.mac_cwd = mac
    hosts.mac_project = hosts.remote / ".claude" / "projects" / T.project_key(str(mac))
    hosts.mac_jf = hosts.mac_project / f"{hosts.uuid}.jsonl"
    return hosts


def _bare_refused(h, match, **kw):
    with pytest.raises(CctError, match=match):
        _run(h, **{**h.kw, **kw})
    assert not os.path.exists(T._record_path(h.cfg, h.name))
    assert not h.mac_jf.exists()


def test_without_a_mapping_the_whole_way_there_and_back(bare):
    _, out = _run(bare, apply=False, **bare.kw)
    assert bare.desk in out and '"Voice", last turn ' in out and "recorded (no mapping)" in out
    _run(bare, **bare.kw)
    record = json.loads(Path(T._record_path(bare.cfg, bare.name)).read_text())
    assert record["mapped"] is False
    assert mapping.load_archived(bare.cfg, bare.name) is None
    assert bare.mac_jf.read_bytes() == bare.jf.read_bytes()
    with open(bare.mac_jf, "a") as fh:
        fh.write("on the mac\n")
    out = _back(bare)
    assert "open it in the app" in out and "`cct " not in out.split("is home;")[1]
    assert bare.jf.read_bytes() == bare.mac_jf.read_bytes()
    assert mapping.load(bare.cfg, bare.name) is None


@pytest.mark.parametrize(
    "why", ["no-session", "no-cwd", "relative", "no-entry", "two", "other-folder", "force", "live"]
)
def test_without_a_mapping_each_thing_that_must_be_there(bare, monkeypatch, why):
    match, kw = "no saved mapping", {}
    if why == "no-session":
        kw = {"session": ""}
    elif why == "no-cwd":
        kw = {"cwd": ""}
    elif why == "relative":
        match, kw = "absolute path", {"cwd": "voice"}
    elif why in ("no-entry", "two", "other-folder"):
        match = "exactly one entry"
        entry = bare.app / f"{bare.desk}.json"
        if why == "no-entry":
            entry.unlink()
        elif why == "two":
            shutil.copy(entry, bare.app / "local_twin.json")
            kw = {"session": bare.uuid}
        else:
            entry.write_text(json.dumps({**json.loads(entry.read_text()), "cwd": "/elsewhere"}))
    elif why == "force":
        match, kw = "no --force", {"force": True}
    else:
        match = "no --force"
        monkeypatch.setattr(World, "has_live", lambda self, n: True)
    _bare_refused(bare, match, **kw)


def test_without_a_mapping_the_label_and_the_session_must_be_free(bare):
    bare.iso.write_mapping(bare.name, uuid=str(uuid_mod.uuid4()))
    with pytest.raises(CctError, match="--cwd is for a session without a mapping"):
        _run(bare, **bare.kw)
    archive.run(bare.cfg, bare.world, [bare.name], out=io.StringIO())
    _bare_refused(bare, "no saved mapping")
    bare.name = bare.iso.name("fresh")
    bare.iso.write_mapping(
        bare.iso.name("owner"), uuid="", history=[{"uuid": bare.uuid, "size_hint": 1}]
    )
    _bare_refused(bare, "another agent's mapping")


def test_without_a_mapping_a_folder_of_no_org_sends_no_folder(bare, monkeypatch):
    monkeypatch.setattr(T.orgs, "folders", lambda c: [])
    _bare_refused(bare, "only --no-cwd")
    _run(bare, no_cwd=True, **bare.kw)
    assert bare.mac_jf.exists() and not (bare.mac_cwd / "notes").exists()


def test_without_a_mapping_the_org_of_the_folder_answers_for_it(bare, monkeypatch):
    monkeypatch.setattr(privacy, "private_fleets", lambda c: frozenset({"quiet", "lost"}))
    monkeypatch.setattr(T.orgs, "org_of_fleet", lambda c, f: "Org" if f == "quiet" else None)
    monkeypatch.setattr(T.orgs, "folder_of", lambda c, o: "voiceorg")
    _bare_refused(bare, "private", no_cwd=True)
    monkeypatch.setattr(T.orgs, "folder_of", lambda c, o: "otherorg")
    _run(bare, **bare.kw)


def test_without_a_mapping_a_lost_private_list_refuses_by_the_org(bare, monkeypatch):
    # a lost list names no fleet: the folder's org then counts as private, never as open
    monkeypatch.setattr(privacy, "undecided", lambda c: True)
    monkeypatch.setattr(privacy, "private_fleets", lambda c: frozenset())
    assert T._org_has_private(bare.cfg, "voiceorg")


def test_without_a_mapping_the_way_back_asks_again(bare, monkeypatch):
    _run(bare, **bare.kw)
    bare.iso.write_mapping(bare.iso.name("owner"), uuid=bare.uuid)
    with pytest.raises(CctError, match="another agent's mapping"):
        _back(bare)
    path = Path(T._record_path(bare.cfg, bare.name))
    record = json.loads(path.read_text())
    del record["mapped"]
    path.write_text(json.dumps(record))
    with pytest.raises(CctError, match="does not say"):
        _back(bare)


# -- follow-up: no fleet names in the output, each line once, the closing lines, NOW.md ---------


def test_the_empty_fleet_line_names_no_fleet_and_comes_once_per_run(unplaced, capsys):
    h = unplaced
    _work_in(h, h.sibling)
    _, out = _run(h, apply=False, no_cwd=True)
    dry = capsys.readouterr()
    assert dry.err.count("an isolated fleet has no agent and no folder on this host") == 1
    _, out2 = _run(h, no_cwd=True)  # --apply asks privacy twice (plan, and again before the copy)
    both = capsys.readouterr().err + out + out2
    assert "lonely" not in both
    assert both.count("an isolated fleet has no agent and no folder") == 1


def test_the_unreadable_mapping_line_names_no_fleet_and_comes_once(second, capsys):
    h = second
    (h.other / f"{h.iso.name('broken')}.json").write_text("{not json")
    _work_in(h, h.sibling)
    with pytest.raises(CctError, match="private"):
        _run(h, no_cwd=True)
    err = capsys.readouterr().err
    assert "lonely" not in err and err.count("cannot read the mapping(s)") == 1


def test_the_report_ends_with_the_app_restart_and_the_call_voice(hosts):
    _, dry = _run(hosts, apply=False)
    assert "After --apply: quit and reopen the Claude app on mac to see it" in dry
    assert "only at start" in dry and "set the call voice once in the app on mac" in dry
    _, done = _run(hosts)
    tail = done.split("Back again")[1]
    assert "Now: quit and reopen the Claude app on mac to see it" in tail
    assert "set the call voice once in the app on mac (an app setting; it does not travel)" in tail


def test_now_md_travels_even_without_the_folder_and_is_listed_in_the_dry_run(hosts):
    (hosts.cwd / "NOW.md").write_text("where we are\n")
    dry = _run(hosts, apply=False, no_cwd=True)[1]
    assert f"NOW.md:     {hosts.cwd}/NOW.md travels (kept if the one there is newer)" in dry
    assert "not copied (--no-cwd), only its NOW.md" in dry
    _, out = _run(hosts, no_cwd=True)
    assert (hosts.mac_cwd / "NOW.md").read_text() == "where we are\n"
    assert not (hosts.mac_cwd / "notes").exists()
    assert "NOW.md sent to" in out
    assert not list(hosts.mac_cwd.glob("*.teleport-*"))


def test_now_md_is_not_sent_when_there_is_none_or_a_newer_one_is_there(hosts):
    assert "none in the folder" in _run(hosts, apply=False, no_cwd=True)[1]
    (hosts.cwd / "NOW.md").write_text("old\n")
    _old(hosts.cwd / "NOW.md")
    hosts.mac_cwd.mkdir(parents=True)
    newer = hosts.mac_cwd / "NOW.md"
    newer.write_text("written on the mac\n")
    _, out = _run(hosts, no_cwd=True)
    assert newer.read_text() == "written on the mac\n" and "kept the newer" in out


def test_now_md_replaces_an_older_one_and_keeps_it_aside(hosts):
    (hosts.cwd / "NOW.md").write_text("new here\n")
    hosts.mac_cwd.mkdir(parents=True)
    (hosts.mac_cwd / "NOW.md").write_text("old there\n")
    _old(hosts.mac_cwd / "NOW.md")
    _run(hosts, no_cwd=True)
    assert (hosts.mac_cwd / "NOW.md").read_text() == "new here\n"
    kept = list((hosts.remote / ".cct-teleport").glob("*/NOW.md"))
    assert [k.read_text() for k in kept] == ["old there\n"]


def test_now_md_that_is_a_link_there_or_here_is_not_followed(hosts, tmp_path):
    (tmp_path / "secret").write_text("private\n")
    (hosts.cwd / "NOW.md").symlink_to(tmp_path / "secret")
    _, out = _run(hosts, apply=False, no_cwd=True)
    assert "none in the folder" in out
    (hosts.cwd / "NOW.md").unlink()
    (hosts.cwd / "NOW.md").write_text("mine\n")
    hosts.mac_cwd.mkdir(parents=True)
    (hosts.mac_cwd / "NOW.md").symlink_to(tmp_path / "secret")
    _, out = _run(hosts, no_cwd=True)
    assert "is a link: NOW.md not sent" in out
    assert (tmp_path / "secret").read_text() == "private\n"


def test_now_md_with_the_folder_goes_with_the_folder_not_twice(hosts):
    (hosts.cwd / "NOW.md").write_text("with the folder\n")
    _, out = _run(hosts)
    assert (hosts.mac_cwd / "NOW.md").read_text() == "with the folder\n"
    assert "NOW.md sent" not in out


def test_now_md_comes_home_with_the_session_after_no_cwd(hosts):
    (hosts.cwd / "NOW.md").write_text("start\n")
    _run(hosts, no_cwd=True)
    (hosts.mac_cwd / "NOW.md").write_text("start\nmore on the mac\n")
    dry = _back(hosts, apply=False)
    assert "NOW.md would come home" in dry
    assert (hosts.cwd / "NOW.md").read_text() == "start\n"
    assert "NOW.md comes home" in _back(hosts)
    assert (hosts.cwd / "NOW.md").read_text() == "start\nmore on the mac\n"
    assert [p.read_text() for p in (hosts.home / ".cct-teleport").glob("*/NOW.md")] == ["start\n"]


@pytest.mark.parametrize("why", ["none-there", "newer-here", "link-there", "link-here"])
def test_now_md_stays_where_it_is_when_it_must(hosts, tmp_path, why):
    (hosts.cwd / "NOW.md").write_text("start\n")
    _run(hosts, no_cwd=True)
    there, here = hosts.mac_cwd / "NOW.md", hosts.cwd / "NOW.md"
    if why == "none-there":
        there.unlink()
    elif why == "newer-here":
        there.write_text("older there\n")
        _old(there)
        here.write_text("newer here\n")
    elif why == "link-there":
        (tmp_path / "x").write_text("x\n")
        there.unlink()
        there.symlink_to(tmp_path / "x")
    else:
        here.unlink()
        here.symlink_to(tmp_path / "elsewhere")
    before = os.path.lexists(here) and (here.is_symlink() or here.read_text())
    _back(hosts)
    after = os.path.lexists(here) and (here.is_symlink() or here.read_text())
    assert after == before


def test_now_md_that_arrives_damaged_or_changes_on_the_way_home_stops_the_teleport(
    hosts, monkeypatch
):
    (hosts.cwd / "NOW.md").write_text("start\n")
    real = T._push

    def push(cfg, host, src, dst, **kw):
        real(cfg, host, src, dst, **kw)
        Path(dst).write_text("damaged")

    monkeypatch.setattr(T, "_push", push)
    with pytest.raises(CctError, match=r"NOW\.md arrived damaged"):
        _run(hosts, no_cwd=True)
    assert mapping.load(hosts.cfg, hosts.name) is not None
    monkeypatch.setattr(T, "_push", real)
    _old(hosts.jf)
    _run(hosts, no_cwd=True)
    (hosts.mac_cwd / "NOW.md").write_text("more\n")
    real_pull = T._pull

    def pull(cfg, host, src, dst, **kw):
        real_pull(cfg, host, src, dst, **kw)
        if src.endswith("NOW.md"):
            Path(dst).write_text("other")

    monkeypatch.setattr(T, "_pull", pull)
    with pytest.raises(CctError, match=r"NOW\.md changed while"):
        _back(hosts)


def test_now_md_coming_home_over_none_here_keeps_nothing_aside(hosts):
    (hosts.cwd / "NOW.md").write_text("start\n")
    _run(hosts, no_cwd=True)
    (hosts.cwd / "NOW.md").unlink()
    _back(hosts)
    assert (hosts.cwd / "NOW.md").read_text() == "start\n"


def test_a_now_md_that_cannot_be_kept_aside_is_not_overwritten(hosts, monkeypatch):
    (hosts.cwd / "NOW.md").write_text("new here\n")
    hosts.mac_cwd.mkdir(parents=True)
    (hosts.mac_cwd / "NOW.md").write_text("old there\n")
    _old(hosts.mac_cwd / "NOW.md")
    _script(hosts.fakebin / "cp", "#!/bin/sh\nexit 1\n")  # the folder for the copy is not writable
    with pytest.raises(CctError, match="a command on 'mac' failed"):
        _run(hosts, no_cwd=True)
    assert (hosts.mac_cwd / "NOW.md").read_text() == "old there\n"
    assert mapping.load(hosts.cfg, hosts.name) is not None
    assert not os.path.exists(T._record_path(hosts.cfg, hosts.name))


def test_the_private_refusal_says_what_no_cwd_still_sends(hosts, monkeypatch):
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == "other")
    other = hosts.iso.name("secret")
    hosts.iso.write_mapping(other, cwd=str(hosts.cwd / "sub"), uuid=str(uuid_mod.uuid4()))
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == other)
    (hosts.cwd / "sub").mkdir()
    err = _refused(hosts, "private")
    assert "its NOW.md" in str(err)


# -- private agents in another view of the host -------------------------------------------------


@pytest.mark.parametrize("where", ["there", "inside", "above"])
def test_a_private_agent_only_in_a_second_view_closes_its_folder(second, monkeypatch, where):
    h = second
    secret = h.iso.name("secret")
    theirs = {"there": h.cell, "inside": h.cell / "sub", "above": h.cell.parent}[where]
    _record(h.other, secret, cwd=str(theirs), fleet="quiet")
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == secret)
    _work_in(h, h.cell if where != "above" else h.cell / "sub")
    # without the folder only the same folder counts; copying it, anything inside or above does
    _refused(h, "private", no_cwd=where == "there")


def test_a_private_agent_in_a_second_view_leaves_a_sibling_folder_alone(second, monkeypatch):
    h = second
    secret = h.iso.name("secret")
    _record(h.other, secret, cwd=str(h.cell), fleet="quiet")
    monkeypatch.setattr(privacy, "is_private", lambda c, n: n == secret)
    _work_in(h, h.sibling)
    _run(h)
    assert h.mac_project.parent.exists()


def _really_private(h, fleet="quiet"):
    """The setting `cct org set-private` writes; nothing about who is private is stubbed."""
    settings.set_value(h.cfg, "fleet", fleet, "private", {"on": True})
    privacy.reset()


@pytest.mark.parametrize("view", ["callers", "second"])
@pytest.mark.parametrize("sub_of", ["there", "sibling"])
def test_an_archived_private_agent_closes_its_folder_by_its_fleet(second, view, sub_of):
    h = second
    secret = h.iso.name("secret")
    if view == "callers":
        h.iso.write_mapping(secret, cwd=str(h.cell), uuid="", fleet="quiet")
        archive.run(h.cfg, h.world, [secret], out=io.StringIO())
    else:
        _record(h.other, secret, cwd=str(h.cell), fleet="quiet")
        archive.run(h.view, h.world, [secret], out=io.StringIO())
    _really_private(h)
    assert not privacy.is_private(h.cfg, secret)  # by name it is nobody: the fleet says it
    if sub_of == "there":
        _work_in(h, h.cell)
        _refused(h, "private", no_cwd=True)
    else:
        _work_in(h, h.sibling)
        _run(h)
        assert h.mac_project.parent.exists()


def test_an_unreadable_second_view_refuses_when_something_is_private_and_is_named_once(
    second, capsys
):
    h = second
    _really_private(h)
    h.other.rmdir()
    h.other.write_text("not a folder")
    _work_in(h, h.sibling)
    with pytest.raises(CctError, match="private"):
        _run(h, no_cwd=True)
    p = {"name": h.name, "uuid": h.uuid, "cwd": str(h.sibling), "m": {}, "no_cwd": True}
    p["mapped"] = True
    capsys.readouterr()
    for _ in range(2):  # privacy is asked again right before the copy: the line comes once
        with pytest.raises(CctError, match="private"):
            T._refuse_private(h.cfg, p)
    assert capsys.readouterr().err.count(": refused") == 1


def test_a_broken_mapping_on_a_host_with_nothing_private_stops_nothing(second, monkeypatch):
    h = second
    monkeypatch.setattr(T.isolation, "load", lambda c: {})  # no isolated fleet either
    (h.other / f"{h.iso.name('broken')}.json").write_text("{not json")
    _work_in(h, h.sibling)
    _run(h, no_cwd=True)
    assert h.mac_project.parent.exists()


# -- the app's permission modes -------------------------------------------------------------

AUTO = "auto"
SKIP = "skip_all_permission_checks"
BOTH = {"permissionMode": AUTO, "chromePermissionMode": SKIP}
_KEYS = tuple(BOTH)


def _entry(h, name=None, **modes):
    """(Re)write a source entry of this talk; without `name` the fixture's own, modes replaced."""
    base = json.loads((h.app / f"{h.desk}.json").read_text())
    for key in _KEYS:
        base.pop(key, None)
    name = name or h.desk
    (h.app / f"{name}.json").write_text(json.dumps({**base, "sessionId": name, **modes}))


@pytest.fixture
def human(monkeypatch):
    monkeypatch.setattr(T.isolation, "_not_human", lambda cfg: "")


def _there(h, name=None):
    got = json.loads((h.mac_app / f"{name or h.desk}.json").read_text())
    return {k: got[k] for k in _KEYS if k in got}


def _noted(h):
    return json.loads(Path(T._record_path(h.cfg, h.name)).read_text())["permissions"]


def test_the_humans_modes_are_carried_said_and_recorded(hosts, human):
    h = hosts
    _entry(h, **BOTH)
    _, dry = _run(h, apply=False)
    line = next(x for x in dry.splitlines() if x.startswith("  permissions:"))
    assert "on mac: auto (tools run there without asking)" in line
    assert "browser checks SKIPPED" in line and line.endswith("will be carried")
    _, out = _run(h)
    assert line in out.splitlines() and "permissions carried: auto" in out
    assert _there(h) == _noted(h) == BOTH


@pytest.mark.parametrize("mode", ["default", "acceptEdits", "plan"])
def test_each_allowed_mode_is_copied_exactly_and_no_other_key_appears(hosts, human, mode):
    h = hosts
    _entry(h, permissionMode=mode)
    _run(h)
    assert _there(h) == _noted(h) == {"permissionMode": mode}


@pytest.mark.parametrize("value", ["bypassPermissions", "somethingNew", 1, ["auto"], None])
def test_a_value_off_the_list_is_named_and_never_carried(hosts, human, value):
    h = hosts
    _entry(h, permissionMode=value, chromePermissionMode="ask")
    _, out = _run(h)
    assert "permissionMode, chromePermissionMode not carried (a value cct never carries" in out
    assert _there(h) == _noted(h) == {}
    assert "somethingNew" not in out and "bypass" not in out


def test_a_source_without_modes_gains_none(hosts):
    h = hosts
    _entry(h)
    _, out = _run(h)
    assert "permissions: none set here" in out and "permissions carried" not in out
    assert _there(h) == _noted(h) == {}


@pytest.mark.parametrize("older", [{}, {"permissionMode": "default"}])
def test_entries_of_one_talk_must_agree(hosts, human, older):
    h = hosts
    _entry(h, "local_-older", chromePermissionMode=SKIP, **older)
    _entry(h, **BOTH)
    _run(h)
    assert _there(h) == {"chromePermissionMode": SKIP}


@pytest.mark.parametrize("who", ["an agent runtime marker is in the environment", None])
def test_an_agent_run_teleport_carries_nothing(hosts, monkeypatch, who):
    h = hosts

    def check(cfg):
        if who is None:
            raise OSError("no /proc")
        return who

    monkeypatch.setattr(T.isolation, "_not_human", check)
    _entry(h, **BOTH)
    _, out = _run(h)
    assert "plain terminal or ssh login, outside tmux; a Mac source cannot" in out
    assert "permissions carried" not in out and "will be carried" not in out
    assert _there(h) == _noted(h) == {}


@pytest.mark.parametrize("strict", [False, True])
def test_the_human_check_is_the_shared_one_without_the_relay_rule(hosts, monkeypatch, strict):
    from cct import humanproof, modelswitch

    h, asked = hosts, []
    h.cfg = dataclasses.replace(h.cfg, env={**h.cfg.env, "CCT_ROUTED": "1"})
    monkeypatch.setattr(humanproof, "strict", lambda: strict)
    monkeypatch.setattr(humanproof, "check", lambda cfg: "no proof")
    monkeypatch.setattr(
        modelswitch,
        "_not_human",
        lambda cfg, world: "relayed" if "CCT_ROUTED" in cfg.env else asked.append(1) or "",
    )
    _entry(h, **BOTH)
    _run(h)
    assert _there(h) == ({} if strict else BOTH)
    assert bool(asked) is not strict


@pytest.mark.parametrize("field", ["cliSessionId", "sessionId"])
def test_a_talk_the_target_already_knows_keeps_its_own_settings(hosts, human, field):
    h = hosts
    _entry(h, **BOTH)
    other = h.mac_app.parent.parent / "acct-2" / "org 2"
    other.mkdir(parents=True)
    old = other / "local_other.json"
    old.write_text(
        json.dumps({field: h.uuid if field == "cliSessionId" else h.desk, "permissionMode": "plan"})
    )
    before = old.read_bytes()
    _, dry = _run(h, apply=False)
    assert "not carried (mac already knows this talk" in dry and "will be carried" not in dry
    _, out = _run(h)
    assert "not carried (mac already knows this talk" in out
    assert _there(h) == _noted(h) == {} and old.read_bytes() == before


def test_another_talk_on_the_target_does_not_stop_the_modes(hosts, human):
    h = hosts
    _entry(h, **BOTH)
    (h.mac_app / "local_else.json").write_text('{"cliSessionId": "0"}')
    _run(h)
    assert _there(h) == BOTH


@pytest.mark.parametrize("how", ["ssh", "unreadable"])
def test_a_search_that_fails_carries_nothing(hosts, human, monkeypatch, how):
    h = hosts
    _entry(h, **BOTH)
    real = T._ssh

    def ssh(cfg, host, command):
        if "find -L" in command:
            raise T.failed("boom")
        return real(cfg, host, command)

    if how == "ssh":
        monkeypatch.setattr(T, "_ssh", ssh)
    else:
        (h.mac_app / "local_broken.json").symlink_to("nowhere")
    _run(h)
    assert _there(h) == _noted(h) == {}


def test_the_talk_is_looked_for_again_right_before_the_write(hosts, human, monkeypatch):
    h = hosts
    _entry(h, **BOTH)
    asked = iter([False, True])
    monkeypatch.setattr(T, "_target_knows", lambda *a: next(asked))
    _, out = _run(h)
    assert "will be carried" in out and "permissions carried" not in out
    assert _there(h) == _noted(h) == {}


@pytest.mark.parametrize("where", ["", ".ssh", ".."])
def test_no_modes_onto_a_home_or_settings_folder(hosts, human, where):
    h = hosts
    _entry(h, **BOTH)
    _, out = _run(h, no_cwd=True, to_cwd=os.path.normpath(os.path.join(h.remote, where)))
    assert "is a home, system or settings folder" in out
    assert _there(h) == _noted(h) == {}


@pytest.mark.parametrize("case", ["kept", "no folder"])
def test_an_entry_not_written_never_says_carried(hosts, human, case):
    h = hosts
    _entry(h, **BOTH)
    if case == "kept":
        (h.mac_app / f"{h.desk}.json").write_text("{}")
    else:
        h.mac_app.rmdir()
    _, out = _run(h)
    assert "permissions carried" not in out and "permissions not carried (" in out
    assert _noted(h) == {}
