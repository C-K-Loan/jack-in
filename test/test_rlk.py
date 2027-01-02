"""ROOT-LOCK (RLK): ~/Agent is chmod a-w and holds ONLY org folders (USER, 2026-11-09).

Every path decision that used to land on the bare root must now name an org folder or refuse,
and the first component under the root changed meaning: it is the ORG for a moved project and
still the PROJECT for a legacy depth-1 one.
"""

from __future__ import annotations

import dataclasses
import json
import os
import types

import pytest

from cct import adopt, lifecycle, names, orgs, registry, resolve
from cct.errors import CctError

# Mirrors the live registry's shape, including the three orgs a slug rule gets WRONG and one
# org with NO explicit folder, which the slug rule must carry on its own.
ORGS = [
    {"org": "CCT", "folder": "cct", "fleets": ["swarm-dashboard", "cct"]},
    {"org": "ACME", "folder": "acme", "fleets": ["acme-benching"]},
    {"org": "Alpha-Org", "folder": "alpha", "fleets": ["user-alpha-site"]},
    {"org": "Beta&Co", "folder": "beta", "fleets": ["beta-project"]},
    {"org": "USER-Gamma", "folder": "gamma", "fleets": ["ml-gamma"]},
    {"org": "Delta", "fleets": ["delta-development"]},
]


def _registry(iso, rows=None):
    """Write an orgs.json into the SANDBOX cct dir and create the org folders it names.

    Never the real ~/Agent: `iso.agent_root` is the X-07 sandbox and the gate in `Iso.__init__`
    refuses an env that points anywhere else.
    """
    rows = ORGS if rows is None else rows
    os.makedirs(iso.cct_dir, exist_ok=True)
    with open(os.path.join(iso.cct_dir, "orgs.json"), "w") as fh:
        json.dump({"v": 1, "orgs": rows}, fh)
    for row in rows:
        os.makedirs(
            os.path.join(iso.agent_root, row.get("folder") or names.slug(row["org"])),
            exist_ok=True,
        )
    return iso.cfg


def test_rlk_01_infer_project_reads_the_project_not_the_org(iso):
    """THE TABLE, over the layouts that actually exist on the box after the reorg.

    Before the fix the first component under the root was taken as the project, which the move
    turned into the ORG for everything nested: measured on the live tree,
    `cct/swarm-dashboard` read as 'cct' and `acme/acme-benching` as 'acme', collapsing every
    project in an org onto one name on the bus, in task rows and in registry keys.

    FIX-REVERT: let `infer_project` ignore `org_folders` -> the three nested rows return their
    org and this arm goes RED on them (the legacy and global rows stay green; they are the
    control, not the claim).
    """
    cfg = _registry(iso)
    r = cfg.agent_root
    table = [
        (f"{r}/cct/swarm-dashboard", "swarm-dashboard"),
        (f"{r}/acme/acme-benching", "acme-benching"),
        (f"{r}/alpha/user-alpha-site", "user-alpha-site"),
        (f"{r}/cct/swarm-dashboard/deep/sub", "swarm-dashboard"),
        (f"{r}/cct-prod", "cct-prod"),
        (f"{r}/cct-prod/sub", "cct-prod"),
        (f"{r}/cct", "global"),
        (r, "global"),
        ("/some/where/else", "global"),
    ]
    for cwd, want in table:
        assert orgs.project_of_cwd(cfg, cwd) == want, cwd

    # The discriminator IS the fix: with no org set this is the pre-lock answer, which is also
    # what keeps a legacy depth-1 path reading as itself.
    assert names.infer_project(f"{r}/cct/swarm-dashboard", r) == "cct"
    assert names.infer_project(f"{r}/cct-prod", r) == "cct-prod"


def test_rlk_02_the_org_folder_is_a_mapping_not_a_slug(iso):
    """Explicit `folder` first, slug only when it is ALREADY an org directory.

    Measured over the live registry: 8 of 11 orgs slug to their folder and 3 do not, so a rule
    cannot stand in for the mapping.
    """
    cfg = _registry(iso)
    assert orgs.folder_of(cfg, "Alpha-Org") == "alpha"
    assert orgs.folder_of(cfg, "Beta&Co") == "beta"
    assert orgs.folder_of(cfg, "USER-Gamma") == "gamma"
    for org in ("Alpha-Org", "Beta&Co", "USER-Gamma"):
        assert names.slug(org) != orgs.folder_of(cfg, org), org

    # an org with no explicit folder rides the slug rule, BECAUSE the directory exists
    assert orgs.folder_of(cfg, "Delta") == "delta"
    # and a slug that is not an org directory can never invent one
    assert orgs.folder_of(cfg, "No-Such-Org") is None
    assert orgs.folders(cfg) == frozenset({"cct", "acme", "alpha", "beta", "gamma", "delta"})


def test_rlk_03_an_unknown_org_refuses_instead_of_using_the_locked_root(iso):
    """A PATH refuses loudly; it never falls back to the bare root, which is now a-w."""
    cfg = _registry(iso)
    assert orgs.project_dir(cfg, "swarm-board", fleet="swarm-dashboard") == os.path.join(
        cfg.agent_root, "cct", "swarm-board"
    )
    assert orgs.org_dir(cfg, fleet="acme-benching") == os.path.join(cfg.agent_root, "acme")

    for call in (
        lambda: orgs.project_dir(cfg, "anything", fleet="nobody-owns-me"),
        lambda: orgs.org_dir(cfg, fleet="nobody-owns-me"),
    ):
        with pytest.raises(CctError) as e:
            call()
        assert "cct org add-fleet" in str(e.value)  # the refusal names the fix, house style


def test_rlk_04_a_project_resolves_by_the_one_org_folder_that_holds_it(iso):
    """A project is not a registry concept, so it resolves the only way it can be measured."""
    cfg = _registry(iso)
    os.makedirs(os.path.join(cfg.agent_root, "acme", "orphan-proj"))
    assert orgs.org_folder_for(cfg, project="orphan-proj") == "acme"

    # two orgs holding the same name is an AMBIGUITY, and guessing is how work lands in the
    # wrong org, so it answers None and the caller refuses.
    os.makedirs(os.path.join(cfg.agent_root, "cct", "orphan-proj"))
    assert orgs.org_folder_for(cfg, project="orphan-proj") is None
    with pytest.raises(CctError, match="cannot place project 'orphan-proj'"):
        orgs.project_dir(cfg, "orphan-proj")


def test_rlk_05_a_folderless_registry_degrades_names_but_refuses_paths(iso):
    """An org whose folder nothing records: names bend, paths break.

    The reason this shape exists moved under us. It used to be that `db.orgs_doc` exported
    org/mission/fleets/agent_prefixes only, so turning the DB on and exporting dropped every
    `folder`; #153 gave the table a `folder` column and `cct org set-folder` to fill it, so the
    shape is now an org nobody has run that on yet, plus the directory-moved case below. Either
    way it must not take the bus down (a project NAME falls back to the pre-lock reading) and
    must not be guessed at either (a cwd REFUSES).
    """
    cfg = _registry(iso, rows=[{"org": "Zed-Org", "fleets": ["zed-fleet"]}])
    r = cfg.agent_root
    assert orgs.folders(cfg) == frozenset({"zed-org"})  # slug, and the dir was created
    assert orgs.project_of_cwd(cfg, f"{r}/zed-org/proj") == "proj"

    # now the same registry with the folder's directory absent: nothing resolves
    os.rename(os.path.join(r, "zed-org"), os.path.join(r, "zed-org-moved"))
    orgs._DOC_CACHE.clear()
    assert orgs.folders(cfg) == frozenset()
    assert orgs.project_of_cwd(cfg, f"{r}/zed-org/proj") == "zed-org"  # pre-lock answer
    with pytest.raises(CctError, match="has no folder"):
        orgs.org_dir(cfg, fleet="zed-fleet")


def _reg(cfg, directory, *agent_names):
    """Write a minimal v4 registry holding these agent names."""
    os.makedirs(directory, exist_ok=True)
    p = os.path.join(directory, cfg.registry_file)
    with open(p, "w") as fh:
        json.dump({"v": 4, "agents": {n: {"name": n} for n in agent_names}}, fh)
    return p


def test_rlk_06_registry_discovery_sees_both_depths_and_dedupes_the_symlink(iso):
    """THE 60/37 SPLIT, in fixture form.

    Measured on the live tree 2026-11-09 before the fix: 60 registry files at depth 1 and 104
    at depth 2, of which 40 inodes were reachable at BOTH depths through the compat symlinks the
    reorg left behind -- so 37 registries, carrying 73 agent names, were genuinely invisible to
    a depth-1 glob. `_caller_role` in fleetreport answered '' for every one of them.
    """
    cfg = _registry(iso)
    r = cfg.agent_root
    legacy = _reg(cfg, os.path.join(r, "cct-prod"), "prod-dev")  # depth 1, pre-reorg
    nested = _reg(cfg, os.path.join(r, "cct", "swarm-dashboard"), "swarm-dev")  # depth 2, new
    # the reorg's compat symlink: the SAME file reachable at depth 1 as well
    os.symlink(os.path.join(r, "cct", "swarm-dashboard"), os.path.join(r, "swarm-dashboard"))

    found = registry.all_paths(cfg)
    assert legacy in found
    # exactly ONE spelling of the symlinked file, and it is the depth-1 one (nothing that was
    # listed before the lock changes its name here)
    same = [p for p in found if os.path.realpath(p) == os.path.realpath(nested)]
    assert len(same) == 1, same
    assert same[0] == os.path.join(r, "swarm-dashboard", cfg.registry_file)
    # and a nested project with NO compat symlink is visible on its own
    only_nested = _reg(cfg, os.path.join(r, "acme", "acme-benching"), "acme-dev")
    assert only_nested in registry.all_paths(cfg)

    assert registry.all_agent_names(cfg) == {"prod-dev", "swarm-dev", "acme-dev"}


def test_rlk_07_a_repos_registry_lands_under_its_org_when_depth_1_is_gone(iso):
    """`repo_dir` is where a registry file goes: legacy if it is there, else the org folder."""
    cfg = _registry(iso)
    r = cfg.agent_root
    os.makedirs(os.path.join(r, "cct-prod"))
    assert registry.repo_dir(cfg, "cct-prod") == os.path.join(r, "cct-prod")  # legacy wins

    os.makedirs(os.path.join(r, "cct", "swarm-board"))
    assert registry.repo_dir(cfg, "swarm-board") == os.path.join(r, "cct", "swarm-board")
    assert registry.path(cfg, "swarm-board") == os.path.join(
        r, "cct", "swarm-board", cfg.registry_file
    )

    # no org knows it and it is not at depth 1: a READ path must not raise, so the depth-1
    # spelling comes back unchanged. The refusal belongs where a cwd is chosen.
    assert registry.repo_dir(cfg, "nobody-knows-me") == os.path.join(r, "nobody-knows-me")


def test_rlk_08_a_write_locked_root_refuses_as_a_cwd_but_a_writable_one_does_not(iso):
    """THE PERMISSION DECIDES. `~/Agent` is chmod a-w, and a session cannot work there.

    Before this, a spawn with no project signal returned the root, launched the engine, and
    then died on the first `os.makedirs` -- with the pane already up. Keyed on `os.access` so an
    unlocked host, and this sandbox, keep the pre-lock answer byte for byte.
    """
    cfg = _registry(iso)
    assert resolve._root_cwd(cfg) == cfg.agent_root  # writable: unchanged

    os.chmod(cfg.agent_root, 0o555)
    try:
        with pytest.raises(CctError) as e:
            resolve._root_cwd(cfg)
        assert "write-locked" in str(e.value)
        assert "--project" in str(e.value) and "--cwd" in str(e.value)  # names the fix
    finally:
        os.chmod(cfg.agent_root, 0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to a 0555 directory")
def test_rlk_08b_a_missing_root_uses_the_shell_cwd_not_a_lock_text(iso, tmp_path, monkeypatch):
    """A fresh install has no `~/Agent`: the shell's cwd is the project, and no false lock text."""
    cfg = _registry(iso)
    gone = str(tmp_path / "no-such-root")
    cfg = dataclasses.replace(cfg, agent_root=gone)
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    assert resolve._root_cwd(cfg) == str(proj)
    os.chmod(proj, 0o555)
    try:
        with pytest.raises(CctError) as e:
            resolve._root_cwd(cfg)
        assert "write-locked" not in str(e.value) and "--cwd" in str(e.value)
    finally:
        os.chmod(proj, 0o755)


def test_rlk_09_a_gone_cwd_falls_back_to_the_org_folder_not_the_root(iso):
    """Item 2: the session's fleet names its org, and that is a real directory."""
    cfg = _registry(iso)
    gone = os.path.join(cfg.agent_root, "cct", "vanished")

    # the fleet is known, so the org folder answers
    assert lifecycle._replacement_cwd(cfg, gone, "swarm-dashboard", "") == os.path.join(
        cfg.agent_root, "cct"
    )
    # no org knows the fleet, but the root is writable here: the pre-lock answer survives
    assert lifecycle._replacement_cwd(cfg, gone, "nobody-owns-me", "") == cfg.agent_root

    # locked root AND no org: refuse rather than revive into a directory nothing can write
    os.chmod(cfg.agent_root, 0o555)
    try:
        with pytest.raises(CctError) as e:
            lifecycle._replacement_cwd(cfg, gone, "nobody-owns-me", "")
        assert "refusing to launch" in str(e.value)
        assert "cct org add-fleet" in str(e.value)
    finally:
        os.chmod(cfg.agent_root, 0o755)


def test_rlk_10_a_fresh_repo_dir_is_created_under_its_org_and_the_registry_follows(iso):
    """Item 1: the project directory, and the registry file in it, land under the org folder."""
    cfg = _registry(iso)
    made = lifecycle._ensure_repo_dir(cfg, "swarm-board", "swarm-dashboard")
    assert made == os.path.join(cfg.agent_root, "cct", "swarm-board")
    assert os.path.isdir(made)
    # and the registry file now resolves BESIDE the project, not into the root
    assert registry.path(cfg, "swarm-board") == os.path.join(made, cfg.registry_file)

    # a repo already at depth 1 is left exactly where it is (the compat symlinks still work)
    os.makedirs(os.path.join(cfg.agent_root, "cct-prod"))
    assert lifecycle._ensure_repo_dir(cfg, "cct-prod", "cct") == os.path.join(
        cfg.agent_root, "cct-prod"
    )


def test_rlk_11_an_uncreatable_project_dir_refuses_before_the_engine_starts(iso):
    """The EACCES this unit exists for, turned into a refusal that names the fix.

    `_ensure_repo_dir` is called BEFORE `_launch_pane` now, so this refusal lands while there
    is still no pane to clean up.
    """
    cfg = _registry(iso)
    os.chmod(cfg.agent_root, 0o555)
    try:
        with pytest.raises(CctError) as e:
            lifecycle._ensure_repo_dir(cfg, "brand-new-repo", "nobody-owns-me")
        assert "cannot create the project directory" in str(e.value)
        assert "cct org add-fleet" in str(e.value)
    finally:
        os.chmod(cfg.agent_root, 0o755)


def test_rlk_12_cct_ls_scope_reaches_a_project_inside_an_org_folder(iso):
    """Item E, cct's half: CONTRACT-2a was root+1lvl, which the reorg pushed every project out of.

    The rule realpaths first, so even the compat symlinks still sitting at the root resolve to
    the deeper path and fell out of scope with it. That is what flagged 62 sessions [broken] in
    the standalone audit.
    """
    cfg = _registry(iso)
    r = os.path.realpath(cfg.agent_root)
    nested = os.path.join(r, "cct", "swarm-dashboard")
    os.makedirs(nested)

    assert adopt._in_scope(cfg, r)  # the root itself, unchanged
    legacy = os.path.join(r, "cct-prod")
    os.makedirs(legacy)
    assert adopt._in_scope(cfg, legacy)  # immediate child, unchanged
    assert adopt._in_scope(cfg, nested)  # NEW: a project inside an org folder

    # a compat symlink at the root resolves to the nested path and is in scope through it
    link = os.path.join(r, "swarm-dashboard")
    os.symlink(nested, link)
    assert adopt._in_scope(cfg, link)

    # NOT "root plus two levels": the extra level needs an ORG folder as its parent
    stray = os.path.join(r, "cct-prod", "vendored-checkout")
    os.makedirs(stray)
    assert not adopt._in_scope(cfg, stray)
    deeper = os.path.join(nested, "sub")
    os.makedirs(deeper)
    assert not adopt._in_scope(cfg, deeper)
    assert not adopt._in_scope(cfg, "")


def test_rlk_13_the_root_is_substituted_at_the_launch_not_only_when_the_cwd_is_gone(
    iso, monkeypatch, capsys
):
    """Item D's CHOKE POINT, and why the fallback list in my report changes nothing else.

    Seven `or cfg.agent_root` fallbacks in resolve.py and lifecycle.py hand out the bare root
    when a record or mapping carries no cwd, each as a `Resolution.cwd` that reaches
    `create_session`. The root IS a directory, so the pre-existing missing-dir check walks
    straight past every one and launches the engine where it cannot write. Rather than patch
    seven sites, the guard fires on the root itself -- keyed on the permission, so an unlocked
    host keeps all seven answers byte for byte.

    DRIVEN THROUGH `create_session`, not through the helper: a mutation that drops
    `or _is_locked_root(...)` from the guard leaves both helpers correct and only this drive
    goes red.
    """
    from cct.resolve import Resolution, SpawnArgs

    cfg = _registry(iso)
    assert not lifecycle._is_locked_root(cfg, cfg.agent_root)  # writable: not locked

    class _T:
        def __init__(self):
            self.live = set()

        def new_session_detached(self, name, cwd, cmd, env_pass=None):
            self.live.add(name)  # the launch happened: the confirm reads a live session (P0)

        def set_options(self, *a):
            pass

        def run(self, *a):  # who asks (a new agent is judged by its spawner): no server, no agent
            return types.SimpleNamespace(returncode=1, stdout="", stderr="no server running")

    _tmux = _T()

    class _W:
        tmux = _tmux
        cfg = iso.cfg

        def live_names(self):
            return []

        def has_live(self, name):
            return name in _tmux.live

        def mapping(self, name):
            return None

    monkeypatch.setattr(lifecycle, "_spawn_detached", lambda *a, **k: None)
    os.chmod(cfg.agent_root, 0o555)
    try:
        assert lifecycle._is_locked_root(cfg, cfg.agent_root)
        assert not lifecycle._is_locked_root(cfg, os.path.join(cfg.agent_root, "cct"))
        m = lifecycle.create_session(
            cfg,
            _W(),
            # exactly what the ten fallbacks produce: an existing directory, and unusable
            Resolution(name=iso.name("rlk13"), mode="resume", uuid="u-rlk13", cwd=cfg.agent_root),
            SpawnArgs(engine="dummy", fleet="swarm-dashboard"),
        )
    finally:
        os.chmod(cfg.agent_root, 0o755)
    assert m["cwd"] == os.path.join(cfg.agent_root, "cct"), m["cwd"]
    # and the operator is TOLD, in words that fit this case: an existing directory it cannot
    # write is not "gone", which is the pre-lock wording test_cov_life still pins for that one.
    err = capsys.readouterr().err
    assert "is write-locked; using" in err and "is gone" not in err, err


def test_rlk_14_an_in_place_account_switch_is_a_launch_and_takes_the_same_gate(iso, monkeypatch):
    """The ONE launch that never calls `create_session`, and it was still taking the bare root.

    `cct switch` respawns the pane in place for an attached session, so the choke point inside
    `create_session` does not cover it: it reads `m.get("cwd") or cfg.agent_root` directly and
    hands that to `respawn-pane`. Of 743 real mappings exactly one carries no cwd, so this is a
    narrow path -- but `respawn_pane(cwd=...)` is the most literal "a real cwd for a session"
    there is, and the pre-trust beside it would grant the root as a trusted directory too.

    Both respawn sites and the pre-trust read ONE resolved value, so they cannot disagree --
    and BOTH are driven here, because only one of them was (reviewer F8). `switch` branches on
    self vs non-self and respawns in a different ORDER on each side; reverting the self site
    alone to `m.get("cwd") or cfg.agent_root` left the whole suite green, so the branch a session
    takes when it switches its OWN account was executed by nothing that looked at its cwd.
    """
    from cct import lifecycle as lifecycle_mod

    cfg = _registry(iso)
    name = iso.name("rlk14")
    seen = {}

    class _Tmux:
        def has_session(self, _n):
            return True

        def set_session_env(self, _n, _k, _v):
            pass

        def set_option(self, *_a):
            pass

        def respawn_pane(self, _n, _cmd, cwd=""):
            seen["cwd"] = cwd

        def display(self, _n, _fmt):
            return "claude"  # its start command: no sandbox, no scope

    class _World:
        tmux = _Tmux()

        def mapping(self, _n):
            # the one real shape that reaches the fallback: a mapping with NO cwd of its own
            return {"engine": "claude", "uuid": "u-rlk14", "fleet": "swarm-dashboard"}

        def live_names(self):
            return []

    _World.cfg = cfg
    monkeypatch.setattr(lifecycle_mod, "_wait_ready_marker", lambda *_a: None)
    monkeypatch.setattr(lifecycle_mod.mapping, "set_fields", lambda *_a, **_k: None)
    org = os.path.join(cfg.agent_root, "cct")
    # SELF and NON-SELF respawn in a different order on purpose, so each one is its own site.
    for who in ("someone-else", name):
        seen.clear()
        monkeypatch.setattr(
            lifecycle_mod, "self_session_id", lambda *_a, w=who: (w, lifecycle_mod.SELF_RESOLVED)
        )
        os.chmod(cfg.agent_root, 0o555)
        try:
            assert lifecycle_mod.switch(cfg, _World(), name, "a") == 0
        finally:
            os.chmod(cfg.agent_root, 0o755)
        assert seen["cwd"] == org, (who, seen)


def test_rlk_15_a_fork_inherits_an_org_folder_not_the_locked_root(iso):
    """`cct branch` is the third launch path, and the value it picks is also WRITTEN DOWN.

    `_branch_cwd` is the single producer of the fork's cwd: it is pre-trusted, launched in, and
    cloned into the fork's own transcript as its recorded cwd. So an ungated answer here does
    not just park one fork in an unwritable directory, it seeds the next resume with the locked
    root and the fallbacks hand it straight back.

    The gate runs on the EXPLICIT --cwd too, so `cct branch --cwd ~/Agent` and `cct <name> --cwd
    ~/Agent` cannot disagree about the same directory.
    """
    from cct import branch as branch_mod

    cfg = _registry(iso)
    parent = {"cwd": os.path.join(cfg.agent_root, "cct", "swarm-board"), "fleet": "swarm-dashboard"}
    os.makedirs(parent["cwd"])
    # the ordinary case is untouched: a live parent cwd is inherited verbatim
    assert branch_mod._branch_cwd(cfg, parent, "") == parent["cwd"]

    orphan = {"cwd": os.path.join(cfg.agent_root, "cct", "vanished"), "fleet": "swarm-dashboard"}
    org = os.path.join(cfg.agent_root, "cct")
    assert branch_mod._branch_cwd(cfg, orphan, "") == org  # not the root, the org folder

    os.chmod(cfg.agent_root, 0o555)
    try:
        # a parent with NO cwd at all: the fallback used to be the now-unwritable root
        assert branch_mod._branch_cwd(cfg, {"fleet": "swarm-dashboard"}, "") == org
        # and an explicit --cwd pointing AT the locked root takes the same answer
        assert branch_mod._branch_cwd(cfg, {"fleet": "swarm-dashboard"}, cfg.agent_root) == org
        # no org to name and the root unusable: refuse rather than fork into a dead end
        with pytest.raises(CctError) as e:
            branch_mod._branch_cwd(cfg, {"fleet": "nobody-owns-me"}, "")
        assert "refusing to launch" in str(e.value)
    finally:
        os.chmod(cfg.agent_root, 0o755)


def test_rlk_16_cct_up_lands_in_the_projects_own_directory_not_its_org(iso):
    """`cct up` picked the cwd from `agent_root/<project>`, which the reorg deleted.

    The launch gate would catch the root and substitute the ORG folder, so nothing broke -- and
    that is exactly why this is worth pinning: safe-but-shallow is the failure mode a gate
    creates, and every member of a moved fleet would have come up one directory above its own
    repo.
    """
    from cct import fleet as fleet_mod

    cfg = _registry(iso)
    proj = os.path.join(cfg.agent_root, "cct", "swarm-board")
    os.makedirs(proj)
    assert fleet_mod._wd(cfg, "swarm-board", "swarm-dashboard") == proj

    # a legacy depth-1 project is still found where it actually is
    legacy = os.path.join(cfg.agent_root, "cct-prod")
    os.makedirs(legacy)
    assert fleet_mod._wd(cfg, "cct-prod", "cct") == legacy

    # nothing on disk under any org: the pre-lock answer, which the launch gate then re-decides
    assert fleet_mod._wd(cfg, "not-made-yet", "swarm-dashboard") == cfg.agent_root


def test_rlk_17_a_malformed_registry_degrades_every_name_and_refuses_every_path(iso):
    """The split this unit is built on, exercised from the failure side.

    A NAME must survive an unreadable registry: a bus row whose project cannot be derived is
    still a bus row, and the pre-lock answer (the first component) is the right degrade. A PATH
    must refuse: the whole reason the engine was launched into a directory it cannot write is
    that something guessed instead of refusing.
    """
    cfg = _registry(iso)
    deep = os.path.join(cfg.agent_root, "cct", "swarm-board")
    assert orgs.project_of_cwd(cfg, deep) == "swarm-board"  # with the registry readable

    with open(os.path.join(iso.cct_dir, "orgs.json"), "w") as fh:
        fh.write("{ this is not json")

    # NAMES degrade, and `folder_of` still answers for an org whose slug IS a real directory:
    # the filesystem is the second source and it did not go away with the file.
    assert orgs.folder_of(cfg, "CCT") == "cct"
    assert orgs.folder_of(cfg, "Alpha-Org") is None  # needs the file's explicit mapping
    assert orgs.folders(cfg) == frozenset()
    assert orgs._org_of_fleet(cfg, "swarm-dashboard") is None
    assert orgs.project_of_cwd(cfg, deep) == "cct"  # the pre-lock answer, not a crash

    # PATHS refuse, naming the fix
    for call in (
        lambda: orgs.org_dir(cfg, fleet="swarm-dashboard"),
        lambda: orgs.project_dir(cfg, "swarm-board", fleet="swarm-dashboard"),
    ):
        with pytest.raises(CctError) as e:
            call()
        assert "cct org add-fleet" in str(e.value)


def test_rlk_18_a_junk_row_an_empty_org_and_an_empty_project_are_handled_not_crashed(iso):
    """One registry can hold a row that is not an org at all, and the resolver reads three.

    `_folder_map`, `folders` and `_org_of_fleet` each walk `doc["orgs"]` for their own reason, so
    each needs its own guard; a single one of them crashing takes out the send path.
    """
    rows = [
        {"org": "CCT", "folder": "cct", "fleets": ["swarm-dashboard"]},
        "not-a-dict-at-all",
        {"org": 7, "folder": "numeric-org"},
        {"fleets": ["orgless-fleet"]},
    ]
    cfg = _registry(iso, rows=[rows[0]])  # only the valid row gets a directory
    with open(os.path.join(iso.cct_dir, "orgs.json"), "w") as fh:
        json.dump({"v": 1, "orgs": rows}, fh)

    assert orgs.folder_of(cfg, "CCT") == "cct"
    assert orgs.folders(cfg) == frozenset({"cct"})
    assert orgs._org_of_fleet(cfg, "swarm-dashboard") == "CCT"
    assert orgs._org_of_fleet(cfg, "orgless-fleet") is None  # a row with no org names no org

    assert orgs.folder_of(cfg, "") is None  # nothing to resolve, and not an error
    # ONLY the empty string is empty: `names.slug` replaces spaces with dashes, so "   " slugs
    # to "---" and takes the no-org refusal instead. Measured, not assumed -- my first version of
    # this assertion used "   " and the refusal it got was the other one.
    with pytest.raises(CctError) as e:
        orgs.project_dir(cfg, "")
    assert "empty project name" in str(e.value)
    with pytest.raises(CctError) as e:
        orgs.project_dir(cfg, "   ")
    # E1: a project resolves by MEASUREMENT, so the refusal names the measurement and offers
    # no membership command -- `add-fleet` here would file a project name as a fleet.
    assert "no org folder holds a directory named '---'" in str(e.value)
    assert "add-fleet" not in str(e.value)


def test_rlk_19_a_project_signal_resolves_through_the_org_or_refuses_by_name(iso):
    """`--project` and a RECORDED project are different claims and resolve differently.

    `--project` is the operator saying "this one": if it does not exist that is a refusal naming
    the path, because creating it silently is how a typo becomes a new directory. A recorded
    project comes off a mapping and is best-effort by contract, so it falls through to the root
    rule instead of refusing a session that merely moved.
    """
    from cct.resolve import SpawnArgs, _fresh_cwd

    cfg = _registry(iso)

    # --project through the org registry, directory NOT created: refuse, naming the path
    with pytest.raises(CctError) as e:
        _fresh_cwd(cfg, None, SpawnArgs(project="brand-new", fleet="swarm-dashboard"), "")
    assert os.path.join(cfg.agent_root, "cct", "brand-new") in str(e.value)
    assert "does not exist" in str(e.value)

    # a RECORDED project that exists only at the org depth is found there
    rec = os.path.join(cfg.agent_root, "cct", "recorded-proj")
    os.makedirs(rec)
    assert _fresh_cwd(cfg, None, SpawnArgs(), "recorded-proj") == rec


def test_rlk_20_one_location_is_resolved_once_and_a_write_refuses_where_a_read_degrades(iso):
    """Reviewer F2: `_ensure_repo_dir` resolved the project dir WITH the fleet and created it,
    then `registry.upsert` re-resolved the same location WITHOUT one.

    For a project name that is a directory in two org folders `org_folder_for` answers None on
    purpose (guessing between two orgs is how work lands in the wrong one), `repo_dir` degrades
    to the depth-1 path so that no READER raises, and the write then tried to create a directory
    in the chmod a-w root. That arrived as a raw EACCES out of makedirs, after the pane was
    already up, which is the exact failure this unit exists to remove. Live today: `archive` is
    a directory in 3 org folders and `docs` in 2.
    """
    from cct import lifecycle as lifecycle_mod

    cfg = _registry(iso)
    for folder in ("cct", "acme"):
        os.makedirs(os.path.join(cfg.agent_root, folder, "docs"))  # the ambiguous name
    under_cct = os.path.join(cfg.agent_root, "cct", "docs")

    # the fleet names the org, so BOTH resolutions agree now
    assert lifecycle_mod._ensure_repo_dir(cfg, "docs", "swarm-dashboard") == under_cct
    assert registry.path(cfg, "docs", "swarm-dashboard") == os.path.join(
        under_cct, cfg.registry_file
    )
    # ... while a READ with no fleet still degrades to the depth-1 path instead of raising
    assert registry.path(cfg, "docs") == os.path.join(cfg.agent_root, "docs", cfg.registry_file)

    os.chmod(cfg.agent_root, 0o555)
    try:
        # the write that used to EACCES now lands where the launch gate put the project
        registry.upsert(cfg, "docs", "a-1", fleet="swarm-dashboard", session_id="s1")
        assert registry.load_path(registry.path(cfg, "docs", "swarm-dashboard"))["agents"]["s1"]
        # and with nothing naming an org it is a REFUSAL carrying the fix, not an OSError
        with pytest.raises(CctError) as e:
            registry.upsert(cfg, "docs", "a-2", session_id="s2")
        assert "refusing to create" in str(e.value)
        # REVIEWER G1 CHANGED WHAT THIS LEG PINS, and the old assertion was pinning the defect:
        # it required `cct org add-fleet <Org> docs`, i.e. filing the AMBIGUOUS PROJECT name as a
        # fleet, which does not end this refusal. `docs` is a directory in TWO org folders here,
        # so the fix is a human choosing one, and no command can make that choice.
        assert "more than one org folder holds a directory named 'docs'" in str(e.value)
        # it NAMES them, sorted, since picking is the operator's job (the export renames an org,
        # so the expected order is sorted here too, not written out)
        assert ", ".join(sorted(("cct", "acme"))) in str(e.value)
        assert "add-fleet" not in str(e.value)
    finally:
        os.chmod(cfg.agent_root, 0o755)


def test_rlk_21_rename_and_fleet_membership_reach_the_org_depth(iso):
    """Reviewer F3: the depth-1 scan `all_agent_names` was fixed from was still here 3 times.

    Measured on the live tree: rename reached 60 registry inodes of 103 and left 73 agents' rows
    untouched in the other 43, so `cct rename` renamed a session in some registries and not
    others, and `_fleet_members` under-reported the same set so `cct fleet rename` missed them.
    """
    from cct import rename as rename_mod

    cfg = _registry(iso)
    deep = os.path.join(cfg.agent_root, "acme", "deep-proj")
    os.makedirs(deep)
    registry.upsert(cfg, "deep-proj", "old-name", fleet="old-fleet", session_id="s-deep")
    assert os.path.isfile(os.path.join(deep, cfg.registry_file)), "the registry is at depth 2"

    assert rename_mod._fleet_members(cfg, "old-fleet") == ["old-name"]
    rename_mod._sync_registries(cfg, "old-name", "new-name")
    rename_mod._retag_fleet(cfg, "old-fleet", "new-fleet")
    row = registry.load_path(os.path.join(deep, cfg.registry_file))["agents"]["s-deep"]
    assert (row["name"], row["tmux"], row["fleet"]) == ("new-name", "new-name", "new-fleet")
    assert rename_mod._fleet_members(cfg, "new-fleet") == ["new-name"]


def test_rlk_22_a_cwd_less_transcripts_dir_decodes_at_the_org_depth(iso):
    """Reviewer F3's milder twin: the CANDIDATE UNIVERSE a transcript name is decoded against.

    With no cwd on the record, the encoded project-dir name is matched against real directories,
    and the depth-1 listing sees ORG FOLDERS after the reorg. A project that moved under one was
    not a candidate at all, so this refused with "pass --cwd" for a path it could decode. Only
    the org folders' children are added -- the `adopt._in_scope` rule -- and adding candidates is
    safe in this direction only: more of them can turn a refusal into the single match, and 2+
    still refuses rather than picking the newest.
    """
    from cct import transcripts

    cfg = _registry(iso)
    deep = os.path.join(cfg.agent_root, "acme", "deep-proj")
    os.makedirs(deep)
    _uuid, jf = iso.seed_transcript(deep)
    assert transcripts.derive_resume_cwd(cfg, jf, None) == deep


def test_rlk_23_the_two_hardcoded_refusals_now_read_the_single_source(iso):
    """REVIEWER G1: four sites refuse over a missing org folder and name a fix; two built their own.

    `folder_gap` tells a FLEET (resolved through MEMBERSHIP, so `add-fleet` ends its refusal) from
    a PROJECT (resolved by MEASUREMENT, so no membership command can end it). These two sites
    hardcoded `add-fleet <Org> {fleet or repo}`, which handed a project-only session a command that
    files the PROJECT as a FLEET and does NOT end the refusal: the reviewer drove it end to end, the
    command succeeds, `_org_of_fleet` then answers for a project name, and the identical call
    refuses identically. The advice returned the advice.

    FIX-REVERT: restore either hardcoded sentence -> the project legs here go RED.
    """
    cfg = _registry(iso)
    os.chmod(cfg.agent_root, 0o555)
    try:
        # SITE 1 -- lifecycle._ensure_repo_dir. A PROJECT-only failure names the measurable fact
        # and offers no membership command; `--cwd` stays because it works whichever name failed.
        with pytest.raises(CctError) as e:
            lifecycle._ensure_repo_dir(cfg, "p23-unplaced", "")
        assert "no org folder holds a directory named 'p23-unplaced'" in str(e.value)
        assert "add-fleet" not in str(e.value)
        assert "--cwd" in str(e.value)

        # the FLEET control: the command that DOES end this one is still offered
        with pytest.raises(CctError) as e:
            lifecycle._ensure_repo_dir(cfg, "p23-unplaced", "nobody-owns-me")
        assert "cct org add-fleet <Org> nobody-owns-me" in str(e.value)

        # SITE 2 -- registry.upsert, the WRITE refusal, which is the worse of the two: by its own
        # comment the CALL lands after the pane is already up, and it offers no `--cwd`.
        with pytest.raises(CctError) as e:
            registry.upsert(cfg, "p23-unplaced", "s23", fleet="")
        assert "no org folder holds a directory named 'p23-unplaced'" in str(e.value)
        assert "add-fleet" not in str(e.value)

        with pytest.raises(CctError) as e:
            registry.upsert(cfg, "p23-unplaced", "s23", fleet="nobody-owns-me")
        assert "cct org add-fleet <Org> nobody-owns-me" in str(e.value)

        # THE OTHER MEASUREMENT FAILURE, which my own E1 wording used to misname. `org_folder_for`
        # answers None for 0 holders AND for 2+, so a refusal that says "no org folder holds" is
        # false for an AMBIGUOUS name. Both sites must tell them apart, and neither offers a
        # command: nothing to pick, versus a choice only a human can make.
        for folder in ("cct", "acme"):
            os.makedirs(os.path.join(cfg.agent_root, folder, "p23-two-homes"), exist_ok=True)
        for raiser in (
            lambda: lifecycle._ensure_repo_dir(cfg, "p23-two-homes", ""),
            lambda: registry.upsert(cfg, "p23-two-homes", "s23b", fleet=""),
        ):
            with pytest.raises(CctError) as e:
                raiser()
            assert "more than one org folder holds a directory named 'p23-two-homes'" in str(
                e.value
            )
            assert ", ".join(sorted(("cct", "acme"))) in str(e.value)
            assert "add-fleet" not in str(e.value)

        # NO SIDE EFFECT BEFORE THE REFUSAL. Only the pure `path()` runs ahead of the guard, so
        # the makedirs and the registry write are both still unreached: nothing is left behind.
        # This is a statement about ORDER INSIDE upsert, not a claim that it is a pre-flight --
        # the call itself happens after the pane is up, which is exactly why the text must be right.
        assert not os.path.isdir(os.path.join(cfg.agent_root, "p23-unplaced"))
        assert not os.path.exists(os.path.join(cfg.agent_root, "p23-unplaced", cfg.registry_file))
    finally:
        os.chmod(cfg.agent_root, 0o755)
