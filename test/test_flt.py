"""FLT section — fleets / registry / who / ls / up / grid / keys (TEST_SPEC §13)."""

import io
import json
import os
import time

import pytest
from conftest import DUMMY, wait_for

pytestmark = pytest.mark.integration


def spawn(iso, suffix, fleet=None, repo="grove", engine=None, **env):
    name = iso.name(suffix)
    iso.repo(repo)
    args = [name, "--detach", "--new"]
    if fleet:
        args += ["--fleet", fleet]
    if engine:
        args += ["--engine", engine, "--project", iso.name(repo)]
    e = dict(env)
    if engine == "opencode":
        e["CCT_ENGINE_CMD_OPENCODE"] = DUMMY
    iso.run(*args, env=e or None, check=0)
    iso.wait_ready(name)
    if engine != "opencode":  # opencode has no in-TUI /rename
        wait_for(lambda: "Renamed to:" in iso.pane_text(name), desc="titler")
    return name


def reg(iso, repo):
    from cct import registry

    return registry.load(iso.cfg, iso.name(repo))


def test_flt_01_register_self_detects_v4_refuses_root(iso):
    name = spawn(iso, "grove-dev")
    r = iso.run_in(name, "register", "checkout v2", "--project", iso.name("grove"), check=0)
    d = reg(iso, "grove")
    assert d["version"] == 4 and d["project"] == iso.name("grove")
    uuid = iso.read_mapping(name)["uuid"]
    entry = d["agents"][uuid]
    assert entry["name"] == name and entry["session_id"] == uuid
    assert entry["working_on"] == "checkout v2"
    assert list(entry.keys())[:10] == [
        "name",
        "session_id",
        "role",
        "fleet",
        "engine",
        "model",
        "cwd",
        "tmux",
        "working_on",
        "updated_at",
    ]
    # refuse from ~Agent root (cwd = agent_root -> project 'global') without --project
    r2 = iso.run_in(name, "register", "no project", cwd=iso.agent_root)
    assert r2.returncode != 0 and "which repo" in r2.stderr


def test_flt_02_desc_is_not_a_name(iso):
    name = spawn(iso, "grove-dev")
    iso.run_in(name, "register", "build the payment API", "--project", iso.name("grove"), check=0)
    d = reg(iso, "grove")
    entry = next(v for v in d["agents"].values() if v["name"] == name)
    assert entry["working_on"] == "build the payment API"
    assert entry["name"] == name  # first arg never became the name


def test_flt_03_reregister_preserves_fleet_engine_model(iso):
    name = spawn(iso, "grove-dev", fleet=iso.name("grove"))
    iso.run_in(
        name,
        "register",
        "v1",
        "--project",
        iso.name("grove"),
        "--fleet",
        iso.name("grove"),
        "-m",
        "sonnet-x",
        check=0,
    )
    # bare re-register with NO --fleet / --model
    iso.run_in(name, "register", "v2", "--project", iso.name("grove"), check=0)
    entry = next(v for v in reg(iso, "grove")["agents"].values() if v["name"] == name)
    assert entry["fleet"] == iso.name("grove")  # preserved
    assert entry["model"] == "sonnet-x"  # preserved (F6 class)
    assert entry["working_on"] == "v2"
    # exactly one entry for this name (stale dup dropped)
    assert sum(1 for v in reg(iso, "grove")["agents"].values() if v["name"] == name) == 1


def test_flt_04_registry_atomic_write(iso):
    name = spawn(iso, "grove-dev")
    iso.run_in(name, "register", "x", "--project", iso.name("grove"), check=0)
    p = os.path.join(iso.agent_root, iso.name("grove"), "cct-agents.json")
    # a valid JSON file exists and no leftover .tmp
    json.load(open(p))
    assert not os.path.exists(p + ".tmp")
    assert os.path.exists(p + ".lock")  # flock file present


def test_flt_05_who_union_dedup_live_dormant(iso):
    live = spawn(iso, "grove-dev", fleet=iso.name("grove"))
    iso.run_in(
        live,
        "register",
        "working",
        "--project",
        iso.name("grove"),
        "--fleet",
        iso.name("grove"),
        check=0,
    )
    # a dormant member registered in a DIFFERENT repo but same fleet
    from cct import registry

    dormant = iso.name("grove-test")
    iso.repo("otherrepo")
    registry.upsert(
        iso.cfg,
        iso.name("otherrepo"),
        dormant,
        fleet=iso.name("grove"),
        session_id="",
        working_on="ran tests",
    )
    out = iso.run("who", iso.name("grove"), check=0).stdout
    assert live in out and dormant in out
    assert "●live" in out and "○dormant" in out
    # dedup: live appears once
    assert out.count(live) == 1


def test_flt_06_who_corrupt_registry_skips(iso):
    live = spawn(iso, "grove-dev", fleet=iso.name("grove"))
    iso.run_in(
        live,
        "register",
        "ok",
        "--project",
        iso.name("grove"),
        "--fleet",
        iso.name("grove"),
        check=0,
    )
    # corrupt a DIFFERENT repo's registry
    bad_repo = iso.repo("badrepo")
    with open(os.path.join(bad_repo, "cct-agents.json"), "w") as fh:
        fh.write("{ NOT JSON >>>")
    r = iso.run("who", iso.name("grove"), check=0)
    assert live in r.stdout  # good repo still listed


def test_flt_06_register_without_fleet_skips_a_bad_registry_entry(iso):
    proj = iso.name("grove")
    repo = iso.repo(proj)
    live = spawn(iso, "grove-dev", fleet=proj)
    with open(os.path.join(repo, "cct-agents.json"), "w") as fh:
        json.dump({"agents": {"junk": "no object"}}, fh)
    r = iso.run_in(live, "register", "ok", "--project", proj, check=0)
    assert "entry 'junk' is not an object" in r.stdout + r.stderr


def test_flt_07_up_starts_fleet_skips_live(iso):
    iso.repo("grove")
    r = iso.run("up", iso.name("grove"), "dev", "test", check=0)
    assert iso.name("grove") + "-dev" in iso.live_sessions()
    assert iso.name("grove") + "-test" in iso.live_sessions()
    # re-run: existing members skipped
    r2 = iso.run("up", iso.name("grove"), "dev", check=0)
    assert "already live" in r2.stderr


def test_flt_07b_up_flags_not_swallowed_as_roles(iso):
    # D-E2E-1: `cct up proj --fleet f dev` must tag the fleet, NOT spawn
    # 'proj---fleet' / 'proj-f'. --fleet is supported (default = project).
    iso.repo("grove")
    fleet = iso.name("myfleet")
    r = iso.run("up", iso.name("grove"), "--fleet", fleet, "dev", "ops", check=0)
    exp = [iso.name("grove") + "-dev", iso.name("grove") + "-ops"]
    for n in exp:
        assert n in iso.live_sessions()
        assert iso.read_mapping(n)["fleet"] == fleet  # tagged, not the project
    # no garbage sessions from a swallowed flag
    assert not any(
        "--fleet" in s or (s.endswith("-myfleet") and s != fleet) for s in iso.live_sessions()
    )
    # an UNKNOWN flag is rejected, not spawned (RES-20/UX-01)
    r2 = iso.run("up", iso.name("grove"), "--frobnicate", "dev")
    assert r2.returncode != 0 and "unknown flag" in r2.stderr


def test_flt_07c_up_composed_name_validated(iso):
    # D-E2E-2: the composed <project>-<role> goes through the RES-23 allowlist —
    # a hostile role can't bypass validation via composition
    iso.repo("grove")
    r = iso.run("up", iso.name("grove"), "bad--role")
    assert r.returncode != 0  # double-hyphen rejected
    assert iso.live_sessions() == []


def test_flt_07c_one_validator_choke_point_grep_proof():
    # architect (16eda38): the RES-23 regex literal must live in EXACTLY ONE
    # source location — per-path patching is FORBIDDEN, so a second literal
    # would signal a bypass lane. grep-proof over cct/*.py.
    import glob
    import re

    from conftest import REPO

    pat = re.compile(r"\[a-z0-9\]\[a-z0-9-\]\*")
    hits = []
    for f in glob.glob(os.path.join(REPO, "cct", "*.py")):
        for i, line in enumerate(open(f), 1):
            if pat.search(line):
                hits.append(f"{os.path.basename(f)}:{i}")
    assert len(hits) == 1, f"RES-23 regex must be in ONE place, found: {hits}"


def test_flt_07c_property_all_spawn_paths_reject_hostile(iso):
    # property: every spawn-capable entry rejects a hostile composed/explicit
    # name through the SAME validator (no bypass lane).
    iso.repo("grove")
    hostile_role = "bad--role"  # double hyphen
    # up (composition)
    assert iso.run("up", iso.name("grove"), hostile_role).returncode != 0
    # direct spawn (two-arg composition project+role)
    assert iso.run(iso.name("grove"), hostile_role, "--new").returncode != 0
    # rename target
    live = iso.name("valid")
    iso.run(live, "--detach", "--new", check=0)
    assert iso.run("rename", live, "bad--target").returncode != 0
    assert iso.live_sessions() == [live]  # nothing hostile created


def test_flt_08_up_brief_injected_once_after_ready(iso):
    iso.repo("grove")
    iso.run(
        "up",
        iso.name("grove"),
        "dev",
        "--brief",
        "your base brief here",
        env={"SLOW_BOOT": "2"},
        check=0,
    )
    name = iso.name("grove") + "-dev"
    uuid = iso.read_mapping(name)["uuid"]
    recs = wait_for(
        lambda: [x for x in iso.dummy_received(uuid) if "base brief" in x["text"]],
        timeout=12,
        desc="brief delivered after ready",
    )
    assert len(recs) == 1  # exactly once, event-driven


def test_flt_09_ls_live_and_adoptable(iso):
    live = spawn(iso, "grove-dev")
    # a NAMED unmanaged transcript with an existing cwd -> shown in the default view
    uuid, _ = iso.seed_transcript(iso.agent_root, title="Adopt Me")
    out = iso.run("ls", check=0).stdout
    assert live in out
    assert "Adopt Me" in out  # adoptable, shown BY NAME (#36 default view: no uuid)
    assert uuid[:8] not in out  # the uuid is absent from the default view (#36)
    # a MAPPED uuid is excluded from adoptable (and no uuids print in the default view)
    managed_uuid = iso.read_mapping(live)["uuid"]
    assert managed_uuid not in out


def _adoptable_block(out):
    """The text after the '# adoptable' header (the ○ rows)."""
    return out.split("# adoptable", 1)[-1]


def _live_header(out):
    return next((ln for ln in out.splitlines() if ln.startswith("# live")), "")


def test_flt_09b_default_adoptable_render_name_age_cwd_no_uuid(iso):
    """#36: default adoptable rows are name/age/cwd with NO uuid column (restore
    BY NAME — the uuid "confused" USER), under a recency-VISIBLE header."""
    titled, tp = iso.seed_transcript(iso.agent_root, title="Grove Roadmap")
    # Pin a synthetic mtime 2.5 days in the past -> deterministic '2d' bucket
    # (12h margin before it would tick to '3d'); no sleep, pure synthetic drive.
    past = time.time() - (2 * 86400 + 43200)
    os.utime(tp, (past, past))
    out = iso.run("ls", check=0).stdout
    assert "# adoptable (1) — most recent first" in out  # recency-sort made VISIBLE
    block = _adoptable_block(out)
    row = next(ln for ln in block.splitlines() if "Grove Roadmap" in ln)
    assert row.lstrip().startswith("○ Grove Roadmap")
    assert "2d" in row  # age column derived from the pinned mtime
    assert iso.agent_root in row  # cwd retained
    assert titled[:8] not in row and titled not in out  # NO uuid in the default view


def test_flt_09c_reboot_hint_when_server_down_with_adoptable(iso):
    """#30 Q2: live==0 AND adoptable>=1 -> tentative reboot hint + recovery path."""
    iso.seed_transcript(iso.agent_root, title="Recoverable")
    out = iso.run("ls", check=0).stdout  # no session spawned -> live 0
    hdr = _live_header(out)
    assert hdr.startswith("# live (0)")
    assert "tmux server not running (reboot?)" in hdr
    assert "restorable with cct <name>" in hdr


def test_flt_09d_plain_live_zero_when_nothing_adoptable(iso):
    """#30 Q2 negative branch: nothing adoptable -> plain '# live (0)', no hint."""
    out = iso.run("ls", check=0).stdout  # no session, no transcript
    hdr = _live_header(out)
    assert hdr.startswith("# live (0)")
    assert "reboot?" not in hdr


def test_flt_09e_host_badge_in_live_header(iso):
    """#30 Q4: single per-host badge folded into the '# live' header, local-only."""
    from cct import fleet

    badge = fleet._host_badge()
    assert badge in ("🐧", "🍎")
    out = iso.run("ls", check=0).stdout
    assert badge in _live_header(out)


def test_flt_09f_default_hides_untitled_and_cwd_gone_with_footer(iso):
    """#36: the default view hides untitled + cwd-gone (test-debris) behind a
    collapsed footer; only named + cwd-existing rows show. Revert the filter and
    the hidden rows reappear (count 1 -> 3, Ghost visible) -> RED."""
    iso.seed_transcript(iso.agent_root, title="Keep Me")  # named + cwd exists -> shown
    iso.seed_transcript(iso.agent_root, title="")  # untitled -> hidden
    # named but cwd gone -> hidden. IN-SCOPE (a 1-level child of ~/Agent that no
    # longer exists) so #45-A scope keeps it in the set; the cwd-exists filter is
    # what hides it. An out-of-scope cwd would be dropped by scope, not "hidden".
    iso.seed_transcript(os.path.join(iso.agent_root, "gone-child"), title="Ghost")
    out = iso.run("ls", check=0).stdout  # no session spawned -> live 0
    assert "# adoptable (1) — most recent first" in out  # only "Keep Me"
    assert "Keep Me" in out
    assert "Ghost" not in out  # cwd-gone row filtered out of the default view
    assert "+ 2 hidden (untitled/test-debris) — cct ls --all" in out
    # #36 pairing (manager): with live==0 the reboot hint counts the SHOWN set
    # (1), NOT the noisy total — and the footer separately surfaces the hidden 2.
    assert "1 session(s) restorable with cct <name>" in _live_header(out)


def test_flt_09g_all_flag_shows_everything_with_uuid(iso):
    """#36: `cct ls --all` restores the full list — untitled rows + the uuid[:8]
    column (adopt-by-uuid) + cwd-gone — and drops the collapsed footer."""
    named, _ = iso.seed_transcript(iso.agent_root, title="Named One")
    untitled, _ = iso.seed_transcript(iso.agent_root, title="")
    # in-scope (1-level child) but cwd-gone -> --all reveals it (#45-A keeps it in
    # scope; only --unscoped would be needed for a truly out-of-scope cwd).
    ghost, _ = iso.seed_transcript(os.path.join(iso.agent_root, "gone-child"), title="Ghost")
    out = iso.run("ls", "--all", check=0).stdout
    assert "Named One" in out and "Ghost" in out  # cwd-gone shown under --all
    assert untitled[:8] in out  # uuid[:8] present in --all (adopt-by-uuid)
    assert "(untitled)" in out  # untitled row shown in --all
    assert "hidden" not in out  # no collapsed footer under --all


def test_flt_09h_live_sorted_by_recency_not_alpha(iso):
    """#36: live sessions order most-recently-USED first (transcript mtime), not
    alphabetically. The DUMMY engine writes no claude transcript, so a seeded one
    at each session's uuid is authoritative -> deterministic. Revert to the alpha
    sort and the order flips (zzz no longer leads aaa) -> RED."""
    a = spawn(iso, "aaa-dev")
    b = spawn(iso, "zzz-dev")
    ma, mb = iso.read_mapping(a), iso.read_mapping(b)
    _, pa = iso.seed_transcript(ma["cwd"], uuid=ma["uuid"], title="")
    _, pb = iso.seed_transcript(mb["cwd"], uuid=mb["uuid"], title="")
    now = time.time()
    os.utime(pa, (now - 10000, now - 10000))  # aaa older
    os.utime(pb, (now - 10, now - 10))  # zzz newer -> must sort BEFORE aaa
    out = iso.run("ls", check=0).stdout
    live_lines = [ln for ln in out.splitlines() if ln.lstrip().startswith("●")]
    ia = next(i for i, ln in enumerate(live_lines) if a in ln)
    iz = next(i for i, ln in enumerate(live_lines) if b in ln)
    assert iz < ia  # zzz (more recent) leads aaa, inverting alphabetical order


def test_flt_09i_live_recency_fallbacks(monkeypatch):
    """#36 _live_recency: every fallback arm — no uuid / no transcript /
    unreadable transcript all fall back to started_at (then 0 for a
    non-numeric/absent one). LA: the transcript arm reads last_activity_epoch,
    NOT the file mtime (see test_la.py) — an unreadable one scores 0.0 there,
    which is what keeps this fall-through alive."""
    from cct import fleet

    # No uuid -> started_at (find_transcript never consulted; cfg unused).
    assert fleet._live_recency(None, {"started_at": 123}) == 123.0
    assert fleet._live_recency(None, {"started_at": "bad"}) == 0.0  # non-numeric -> 0
    assert fleet._live_recency(None, {}) == 0.0  # nothing at all -> 0
    # uuid + transcript found + activity readable -> the activity epoch.
    monkeypatch.setattr(fleet.transcripts, "find_transcript", lambda _c, _u: "/jf")
    monkeypatch.setattr(fleet.transcripts, "last_activity_epoch", lambda _p: 42.0)
    assert fleet._live_recency(None, {"uuid": "u"}) == 42.0
    # uuid + transcript found but unreadable (0.0) -> fall back to started_at.
    monkeypatch.setattr(fleet.transcripts, "last_activity_epoch", lambda _p: 0.0)
    assert fleet._live_recency(None, {"uuid": "u", "started_at": 7}) == 7.0
    # uuid but NO transcript -> started_at.
    monkeypatch.setattr(fleet.transcripts, "find_transcript", lambda _c, _u: None)
    assert fleet._live_recency(None, {"uuid": "u", "started_at": 9}) == 9.0


def _raise_oserror(_p):
    raise OSError


def test_flt_09j_reboot_hint_when_all_restorable_are_untitled(iso):
    """#36 edge (architect): live==0 with adoptable>=1 but shown==0 (every
    restorable session untitled/test-debris) must NOT dead-end at a bare
    '# live (0)' — the hint points at --all. Revert to the shown-only trigger and
    the hint vanishes -> RED."""
    iso.seed_transcript(iso.agent_root, title="")  # untitled -> hidden, not shown
    iso.seed_transcript(iso.agent_root, title="")  # a 2nd untitled -> hidden count 2
    out = iso.run("ls", check=0).stdout  # no session -> live 0, shown 0, hidden 2
    hdr = _live_header(out)
    assert hdr.startswith("# live (0)")
    assert "tmux server not running (reboot?)" in hdr
    assert "0 named restorable; 2 hidden — cct ls --all" in hdr


def test_flt_09k_ls_excludes_grid_sessions(iso):
    """#36/MON-10: `cct ls` skips -grid monitor sessions (the grid-skip arm). A
    spawned fleet + its grid -> only the real session shows as live."""
    a = spawn(iso, "grove-dev", fleet=iso.name("grove"))
    iso.run("grid", iso.name("grove"), check=0)  # creates a <fleet>-grid session
    out = iso.run("ls", check=0).stdout
    live_lines = [ln for ln in out.splitlines() if ln.lstrip().startswith("●")]
    assert any(a in ln for ln in live_lines)  # the real session is listed
    assert not any("-grid" in ln for ln in live_lines)  # the grid session is skipped


def test_flt_10_grid_tiles_live_skips_dormant_excluded_from_monitor(iso):
    from cct.monitor import is_grid

    a = spawn(iso, "grove-dev", fleet=iso.name("grove"))
    iso.run_in(
        a, "register", "w", "--project", iso.name("grove"), "--fleet", iso.name("grove"), check=0
    )
    from cct import registry

    registry.upsert(
        iso.cfg, iso.name("grove"), iso.name("grove-test"), fleet=iso.name("grove")
    )  # dormant member
    r = iso.run("grid", iso.name("grove"), check=0)
    gname = iso.name("grove") + "-grid"
    assert gname in iso.live_sessions()
    assert "skipping" in r.stderr  # dormant skipped
    assert is_grid(gname)  # excluded from monitor/reap
    # replaces stale grid (re-run -> still exactly one grid session)
    iso.run("grid", iso.name("grove"), check=0)
    assert iso.live_sessions().count(gname) == 1


def test_flt_11_fleet_key_precedence_multihyphen(iso, tmp_path):
    from cct.errors import CctError
    from cct.fleet import resolve_fleet_key

    kd = iso.cfg.key_dir
    os.makedirs(kd, exist_ok=True)

    def mkkey(f):
        with open(os.path.join(kd, f + ".key"), "w") as fh:
            fh.write("sk-or-v1-test")

    # name-prefix walk, multi-hyphen: a-b-c-dev -> a-b-c
    mkkey("a-b-c")
    used, path = resolve_fleet_key(iso.cfg, "a-b-c-dev")
    assert used == "a-b-c"
    # --project wins over name-prefix
    mkkey("proj1")
    used2, _ = resolve_fleet_key(iso.cfg, "a-b-c-dev", project="proj1")
    assert used2 == "proj1"
    # --fleet beats prefix (but not project)
    mkkey("flt1")
    used3, _ = resolve_fleet_key(iso.cfg, "a-b-c-dev", fleet="flt1")
    assert used3 == "flt1"
    # miss -> refuse with the 3-option hint
    with pytest.raises(CctError) as e:
        resolve_fleet_key(iso.cfg, "no-key-here")
    assert "--project" in str(e.value) and "--fleet" in str(e.value)


def test_flt_12_opencode_per_session_xdg_isolation(iso):
    kd = iso.cfg.key_dir
    os.makedirs(kd, exist_ok=True)
    for f, key in [("grove", "sk-or-v1-GROVEKEY"), ("lunar", "sk-or-v1-LUNARKEY")]:
        iso.repo(f)
        with open(os.path.join(kd, iso.name(f) + ".key"), "w") as fh:
            fh.write(key)
    s = spawn(iso, "grove-oc", engine="opencode", repo="grove", fleet=iso.name("grove"))
    lname = iso.name("lunar-oc")
    iso.repo("lunar")
    iso.run(
        lname,
        "--detach",
        "--new",
        "--engine",
        "opencode",
        "--project",
        iso.name("lunar"),
        "--fleet",
        iso.name("lunar"),
        env={"CCT_ENGINE_CMD_OPENCODE": DUMMY},
        check=0,
    )
    iso.wait_ready(lname)
    # each has its OWN auth.json under an isolated (cct-owned) XDG_DATA_HOME
    xs = os.path.join(iso.cct_dir, "opencode-xdg", s, "opencode", "auth.json")
    xl = os.path.join(iso.cct_dir, "opencode-xdg", lname, "opencode", "auth.json")
    assert json.load(open(xs))["openrouter"]["key"] == "sk-or-v1-GROVEKEY"
    assert json.load(open(xl))["openrouter"]["key"] == "sk-or-v1-LUNARKEY"
    assert os.stat(xs).st_mode & 0o777 == 0o600  # mode 600


def test_flt_opencode_auth_json_is_born_0600_never_world_readable(iso, monkeypatch):
    """The key file used to be CREATED with the umask default and chmod'ed to 0600 only after the
    key was already in it — a window any same-host user could read. The file must be created
    with the restrictive mode in the open() itself; the final mode alone cannot prove that, so
    this records the mode the creating os.open was asked for."""
    kd = iso.cfg.key_dir
    os.makedirs(kd, exist_ok=True)
    iso.repo("born")
    with open(os.path.join(kd, iso.name("born") + ".key"), "w") as fh:
        fh.write("sk-or-v1-BORNKEY")
    opened = []
    real_open = os.open

    def recording_open(path, flags, mode=0o777, *a, **k):
        # a conditional expression, not an if: which OTHER files get opened in this window is
        # environment-dependent (keychain / devnull), and an untaken arm there is not a finding
        opened.extend([(flags & os.O_CREAT != 0, mode)] if path.endswith("auth.json") else [])
        return real_open(path, flags, mode, *a, **k)

    monkeypatch.setattr(os, "open", recording_open)
    from cct import lifecycle
    from cct.config import Config
    from cct.resolve import Resolution, SpawnArgs, World

    name = iso.name("born-oc")
    res = Resolution(
        name=name, mode="fresh", cwd=iso.repo("born"), explicit_project=iso.name("born")
    )
    cfg = Config.from_env({**iso.env, "CCT_ENGINE_CMD_OPENCODE": DUMMY})
    lifecycle.create_session(
        cfg, World(cfg), res, SpawnArgs(detach=True, engine="opencode", fleet=iso.name("born"))
    )
    assert opened == [(True, 0o600)]  # one creating open, and it asked for 0600 up front
    auth = os.path.join(iso.cct_dir, "opencode-xdg", name, "opencode", "auth.json")
    assert os.stat(auth).st_mode & 0o777 == 0o600
    assert json.load(open(auth))["openrouter"]["key"] == "sk-or-v1-BORNKEY"


# ── #44 dormant bucket / #43 scan-cache (TEST_SPEC §13, R1..R7) ───────────────
# dormant = mapping exists AND not live in tmux AND transcript exists for its
# uuid. It falls between live and adoptable (the middle state). Classification is
# STRUCTURAL (mapping present? / live? / transcript present?), never text-match.
def _dormant_block(out):
    """Text of the '# dormant' section (from its header up to '# adoptable').

    The '# dormant (N)' header is always printed (even N=0), so no guard needed.
    """
    return out.split("# dormant", 1)[-1].split("# adoptable", 1)[0]


def _broken_block(out):
    """Text of the '# broken' section (--all only; the diagnostic tail)."""
    if "# broken" not in out:
        return ""
    return out.split("# broken", 1)[-1]


def _mk_dormant(iso, suffix, title="Dormant One", cwd=None):
    """A dormant session: a mapping (not live) + a transcript at its uuid."""
    cwd = cwd if cwd is not None else iso.agent_root
    name = iso.name(suffix)
    uuid, _ = iso.seed_transcript(iso.agent_root, title=title)
    iso.write_mapping(name, uuid=uuid, cwd=cwd)
    return name, uuid


def test_flt_13_dormant_appears_when_not_live(iso):
    """R1: a NAMED mapping that is not live but whose transcript exists renders in
    the dormant bucket (name + cwd + the resume-by-name verb). Revert the bucket
    and the name vanishes from `cct ls` entirely -> RED."""
    name, _ = _mk_dormant(iso, "dorm-a", title="Dormant A")
    out = iso.run("ls", check=0).stdout
    block = _dormant_block(out)
    assert "resume: cct <name>" in out.split("# dormant", 1)[-1].splitlines()[0]
    row = next(ln for ln in block.splitlines() if name in ln)
    assert row.lstrip().startswith("○ " + name)  # name-first, resumable glyph
    assert iso.agent_root in row  # cwd column


def test_flt_14_dormant_absent_when_live(iso):
    """R2: a live session is NEVER dormant — it belongs to the live bucket. Spawn
    it and its name must appear under '# live', not '# dormant'."""
    live = spawn(iso, "grove-dev")
    # seed a transcript at the live session's uuid so it would qualify as dormant
    # by every criterion EXCEPT liveness — liveness must still win.
    m = iso.read_mapping(live)
    iso.seed_transcript(m["cwd"], uuid=m["uuid"], title="")
    out = iso.run("ls", check=0).stdout
    assert live in _live_header(out) or any(
        live in ln for ln in out.splitlines() if ln.lstrip().startswith("●")
    )
    assert live not in _dormant_block(out)  # not double-listed as dormant


def test_flt_15_broken_excluded_default_shown_in_all(iso):
    """R3+R4: a mapping whose transcript is MISSING (broken/rot) is excluded from
    the default view and shown ONLY under --all with a '!transcript missing'
    marker. Revert the exclusion and the broken name leaks into default -> RED."""
    name = iso.name("brk-a")
    iso.write_mapping(name, uuid="ffffffff-0000-0000-0000-000000000000", cwd=iso.agent_root)
    out = iso.run("ls", check=0).stdout
    assert name not in out  # excluded from the default view
    out_all = iso.run("ls", "--all", check=0).stdout
    brk = _broken_block(out_all)
    assert any(name in ln and "!transcript missing" in ln for ln in brk.splitlines())


def test_flt_16_dormant_missing_cwd_hidden_default_shown_all(iso):
    """R5: a dormant row whose cwd no longer exists is hidden by default (like the
    #36 adoptable filter) and revealed under --all."""
    name, _ = _mk_dormant(iso, "dorm-gone", title="Gone Dir", cwd="/tmp/cct-dorm-gone-xyz")
    out = iso.run("ls", check=0).stdout
    assert name not in _dormant_block(out)  # cwd gone -> hidden by default
    out_all = iso.run("ls", "--all", check=0).stdout
    assert name in _dormant_block(out_all)  # --all reveals it


def test_flt_17_adoptable_unmanaged_stays_adoptable_not_dormant(iso):
    """R6: an UNMANAGED transcript (no mapping) is adoptable, never dormant — the
    two buckets do not merge (resume verb differs: cct <name> vs adopt)."""
    iso.seed_transcript(iso.agent_root, title="Adopt Not Dormant")
    out = iso.run("ls", check=0).stdout
    assert "Adopt Not Dormant" in _adoptable_block(out)
    assert "Adopt Not Dormant" not in _dormant_block(out)


def test_flt_18_dormant_recency_capped_at_20(iso):
    """#44 addendum A: default caps dormant rows at 20 (recency-sorted) + a
    '… +N more' pointer; --all shows all with no cap. Revert the cap and the 21st
    row appears in the default view -> RED."""
    for i in range(22):
        name, _ = _mk_dormant(iso, f"cap-{i:02d}", title=f"Cap {i:02d}")
    out = iso.run("ls", check=0).stdout
    block = _dormant_block(out)
    rows = [ln for ln in block.splitlines() if ln.lstrip().startswith("○ ")]
    assert len(rows) == 20  # capped
    assert "… +2 more — cct ls --all shows all" in block
    out_all = iso.run("ls", "--all", check=0).stdout
    rows_all = [ln for ln in _dormant_block(out_all).splitlines() if ln.lstrip().startswith("○ ")]
    assert len(rows_all) == 22  # uncapped under --all
    assert "more — cct ls --all" not in _dormant_block(out_all)


def test_flt_19_dormant_recency_sorted(iso):
    """#44 addendum A: dormant rows are most-recently-used first (transcript
    mtime). Pin two synthetic mtimes; the newer must lead. Revert to name-sort and
    the order flips -> RED."""
    na, ua = _mk_dormant(iso, "rec-aaa", title="Rec AAA")
    nz, uz = _mk_dormant(iso, "rec-zzz", title="Rec ZZZ")
    from cct import transcripts

    pa = transcripts.find_transcript(iso.cfg, ua)
    pz = transcripts.find_transcript(iso.cfg, uz)
    now = time.time()
    os.utime(pa, (now - 10000, now - 10000))  # aaa older
    os.utime(pz, (now - 10, now - 10))  # zzz newer -> must lead
    block = _dormant_block(iso.run("ls", check=0).stdout)
    order = [ln for ln in block.splitlines() if ln.lstrip().startswith("○ ")]
    ia = next(i for i, ln in enumerate(order) if na in ln)
    iz = next(i for i, ln in enumerate(order) if nz in ln)
    assert iz < ia  # zzz (more recent) leads aaa, inverting name order


def test_flt_20_classification_structural_not_substring(iso):
    """#44 addendum B: buckets are classified by STRUCTURE (mapping/live/transcript
    presence), never by name/title substring. A dormant name that is a substring
    of an adoptable title (and vice versa) must not cross-contaminate."""
    # dormant name "ocr" that collides with an adoptable title "doc-bencher".
    dname, _ = _mk_dormant(iso, "ocr", title="unrelated dormant title")
    iso.seed_transcript(iso.agent_root, title=f"{dname}-bencher")  # unmanaged -> adoptable
    out = iso.run("ls", check=0).stdout
    # the collision title lands in adoptable; the mapping name lands in dormant.
    assert f"{dname}-bencher" in _adoptable_block(out)
    d_rows = [ln for ln in _dormant_block(out).splitlines() if ln.lstrip().startswith("○")]
    assert any(dname in ln for ln in d_rows)
    assert f"{dname}-bencher" not in _dormant_block(out)  # title not mistaken for a dormant row


def test_flt_21_ls_scan_is_per_invocation(iso):
    """R7 (#43): the mapping scan-cache lives for exactly ONE ls() call. A mapping
    written between two in-process invocations must show on the second. Lift the
    cache to module scope (persist across calls) and the 2nd call misses it -> RED."""
    import io

    from cct import fleet
    from cct.resolve import World

    world = World(iso.cfg)
    buf1 = io.StringIO()
    fleet.ls(iso.cfg, world, out=buf1)
    name, _ = _mk_dormant(iso, "late-dorm", title="Late Dormant")
    buf2 = io.StringIO()
    fleet.ls(iso.cfg, world, out=buf2)
    assert name not in buf1.getvalue()  # did not exist on the first call
    assert name in _dormant_block(buf2.getvalue())  # fresh scan sees it on the second


def test_flt_22_fixture_three_buckets_each_renders(iso):
    """#44 fixture gate (architect/manager): one isolated tree with exactly one
    dormant + one broken + one adoptable — assert each renders in ITS bucket
    (default surfaces dormant+adoptable; --all additionally surfaces broken)."""
    dorm, _ = _mk_dormant(iso, "fx-dorm", title="Fixture Dormant")
    broke = iso.name("fx-broken")
    iso.write_mapping(broke, uuid="aaaaaaaa-1111-2222-3333-444444444444", cwd=iso.agent_root)
    iso.seed_transcript(iso.agent_root, title="Fixture Adoptable")  # unmanaged -> adoptable
    out = iso.run("ls", check=0).stdout
    assert dorm in _dormant_block(out)
    assert "Fixture Adoptable" in _adoptable_block(out)
    assert broke not in out  # broken hidden by default
    assert _broken_block(out) == ""  # no '# broken' section in the default view
    out_all = iso.run("ls", "--all", check=0).stdout
    assert dorm in _dormant_block(out_all)
    assert "Fixture Adoptable" in _adoptable_block(out_all)
    brk = _broken_block(out_all).splitlines()
    assert any(broke in ln and "!transcript missing" in ln for ln in brk)


def test_flt_23_classify_dormant_arms(iso, monkeypatch):
    """#44 classify_dormant unit: every arm — transcript found (last activity),
    unreadable -> 0.0, empty-uuid -> broken, missing-transcript -> broken, a live
    mapping excluded, and a kind=call mapping -> the PANE-LESS bucket (CALLS: its own
    healthy state, never broken debris) — deterministically via monkeypatch (no FS
    timing). LA: the row's ``mtime`` KEY is unchanged; its VALUE is now last_activity_epoch."""
    from cct import fleet

    scan = {
        "d-ok": {"uuid": "u-ok", "cwd": "/x"},
        "d-mtimefail": {"uuid": "u-bad", "cwd": "/y"},
        "b-nouuid": {"uuid": "", "cwd": "/z"},  # flag-debris -> broken (u falsy)
        "b-notrans": {"uuid": "u-none", "cwd": "/w"},  # uuid but no transcript -> broken
        "live-one": {"uuid": "u-live", "cwd": "/l"},  # excluded: in live_set
        "call-one": {"uuid": "", "cwd": "", "kind": "call", "engine": "claude", "fleet": "f"},
    }
    monkeypatch.setattr(
        fleet.transcripts,
        "find_transcript",
        lambda _c, u: {"u-ok": "/jf-ok", "u-bad": "/jf-bad"}.get(u),
    )
    monkeypatch.setattr(
        fleet.transcripts,
        "last_activity_epoch",
        lambda p: 0.0 if p == "/jf-bad" else 55.0,  # unreadable -> 0.0
    )
    dormant, broken, paneless = fleet.classify_dormant(iso.cfg, scan, {"live-one"})
    by_name = {e["name"]: e for e in dormant}
    assert set(by_name) == {"d-ok", "d-mtimefail"}  # live-one excluded
    assert by_name["d-ok"]["mtime"] == 55.0
    assert by_name["d-mtimefail"]["mtime"] == 0.0  # unreadable -> 0.0
    assert {e["name"] for e in broken} == {"b-nouuid", "b-notrans"}
    assert paneless == [  # kind=call: its OWN bucket, not broken
        {"name": "call-one", "cwd": "", "engine": "claude", "fleet": "f"}
    ]


def _mk_paneless(iso, suffix, fleet="cct", engine="claude"):
    """A registered pane-less identity: a mapping with the kind=call rider, no uuid/cwd."""
    name = iso.name(suffix)
    iso.write_mapping(name, kind="call", uuid="", cwd="", fleet=fleet, engine=engine)
    return name


def test_flt_35_paneless_renders_as_its_own_healthy_state(iso):
    """CALLS r1 finding 3: `cct ls` must not paint the call master as broken debris that
    "cannot resume" (inviting cleanup) — it renders in its OWN bucket, default view,
    plain + table + json, and `archive --broken` can never select it."""
    name = _mk_paneless(iso, "call-a")
    out = iso.run("ls", check=0).stdout  # default view, no --all needed: it is healthy
    assert "# pane-less (1)" in out and name in out and "kind=call" in out
    assert "stores in its inbox" in out
    assert name not in _broken_block(out)
    assert _broken_block(iso.run("ls", "--all", check=0).stdout) == ""
    table = iso.run("ls", "--table", check=0).stdout
    assert "# pane-less (1)" in table and name in table
    d = json.loads(iso.run("ls", "--json", check=0).stdout)
    assert d["paneless"] == [{"name": name, "cwd": "", "engine": "claude", "fleet": "cct"}]
    from cct import archive
    from cct.resolve import World

    sel = archive.select(iso.cfg, World(iso.cfg), broken=True, unplaced=False, older_than=None)
    assert name not in sel


def test_flt_36_broadcast_wake_reaches_a_paneless_member(iso):
    """CALLS r1 finding 4: a kind=call member needs no uuid to revive — a --wake broadcast
    STORES into its inbox instead of silently dropping the one fleet member wake can't
    revive; without --wake the skip notice names it and says --wake stores (no resume)."""
    from cct import headless

    name = _mk_paneless(iso, "call-b")
    r = iso.run("broadcast", "--fleet", "cct", "--wake", "fleet check", check=None)
    assert r.returncode == 0 and "1 ok, 0 failed" in (r.stdout + r.stderr)
    rows = headless.messages(iso.cfg, name)
    assert [row["text"] for row in rows] == ["fleet check"]  # stored, nothing typed/woken
    r = iso.run("broadcast", "--fleet", "cct", "no wake", check=None)  # rc 3: no live targets
    assert r.returncode == 3
    assert "skipping 1 dormant member(s)" in (r.stdout + r.stderr)
    assert f"pane-less {name}: --wake STORES into its inbox" in (r.stdout + r.stderr)


def test_flt_37_who_marks_a_paneless_member(iso):
    """CALLS r1 finding 3 (related): `cct who <fleet>` shows the call master with its OWN
    mark — ◇pane-less, sends stored in its inbox — not a misleading "dormant"."""
    name = _mk_paneless(iso, "call-c")
    out = iso.run("who", "cct", check=0).stdout
    assert name in out and "◇pane-less" in out and "sends stored in its inbox" in out


# ── #45-A engine-parity: cross-engine adoptable + scope + --unscoped ─────────
# `cct ls --all` unifies claude/codex/opencode (agy = documented out-of-scope),
# each row engine-tagged, SCOPED to cct-root + 1 level unless --unscoped lifts it.
def test_flt_24_codex_adoptable_visible_in_all(iso):
    """#45-A: a codex rollout in-scope shows in `cct ls --all` — a title-less text
    row tagged [codex], and in --json with engine=codex, title=''. The measured
    defect (codex rollouts invisible) is closed. Revert the codex scanner -> RED."""
    cx, _ = iso.seed_codex(iso.agent_root)
    out = iso.run("ls", "--all", check=0).stdout
    row = next((ln for ln in out.splitlines() if cx[:8] in ln), "")
    assert "[codex]" in row and cx[:8] in row
    d = json.loads(iso.run("ls", "--all", "--json", check=0).stdout)
    hit = [r for r in d["adoptable"] if r["uuid"] == cx]
    assert hit and hit[0]["engine"] == "codex" and hit[0]["title"] == ""


def test_flt_25_opencode_adoptable_title_slug_fallback(iso):
    """#45-A: opencode sessions (fixture sqlite, copy-then-read) show adoptable
    with engine=opencode; title falls back title -> slug -> ''. Text row tagged
    [opencode]."""
    a, _ = iso.seed_opencode(iso.agent_root, title="OC Work", slug="ns")
    b, _ = iso.seed_opencode(iso.agent_root, title="", slug="slug-x")  # -> slug
    c, _ = iso.seed_opencode(iso.agent_root, title="", slug="")  # -> ''
    d = json.loads(iso.run("ls", "--all", "--json", check=0).stdout)
    byid = {r["uuid"]: r for r in d["adoptable"] if r["engine"] == "opencode"}
    assert byid[a]["title"] == "OC Work"
    assert byid[b]["title"] == "slug-x"
    assert byid[c]["title"] == ""
    out = iso.run("ls", "--all", check=0).stdout
    assert any("[opencode]" in ln and "OC Work" in ln for ln in out.splitlines())


def test_flt_26_scope_out_of_scope_hidden_revealed_by_unscoped(iso):
    """#45-A CONTRACT-2a: a cwd OUT of scope (2 levels deep) is absent from
    `cct ls --all`, reappearing only under `--all --unscoped` (the #36 full-list
    successor). Revert the scope filter and it leaks into --all -> RED."""
    deep = os.path.join(iso.agent_root, "proj", "nested")  # 2 levels -> out of scope
    iso.seed_transcript(deep, title="Deep One")
    assert "Deep One" not in iso.run("ls", "--all", check=0).stdout  # scoped out
    assert "Deep One" in iso.run("ls", "--all", "--unscoped", check=0).stdout  # lifted


def test_flt_27_unscoped_requires_all(iso):
    """#45-A: --unscoped is only valid with --all (guard) -> usage exit 1."""
    r = iso.run("ls", "--unscoped")
    assert r.returncode == 1
    assert "only valid with --all" in r.stderr


def test_flt_28_json_schema_envelope(iso):
    """#45-A CONTRACT-1 pin ii: --json is a versioned envelope {schema:1, live,
    dormant, adoptable, broken}; adoptable rows carry {engine,uuid,cwd,mtime,title}.
    `runs` (#55) and `paneless` (CALLS: the kind=call identities' own healthy bucket)
    joined ADDITIVELY, like every envelope key after schema 1."""
    u, _ = iso.seed_transcript(iso.agent_root, title="Env Row")
    d = json.loads(iso.run("ls", "--all", "--json", check=0).stdout)
    assert d["schema"] == 1
    assert set(d) == {
        "schema",
        "live",
        "dormant",
        "adoptable",
        "broken",
        "runs",  # runs: #55
        "paneless",  # CALLS: kind=call identities, their own healthy bucket
    }
    row = next(r for r in d["adoptable"] if r["uuid"] == u)
    assert set(row) == {"engine", "uuid", "cwd", "mtime", "title"}
    assert row["engine"] == "claude" and isinstance(row["mtime"], float)


def test_flt_29_managed_uuid_excluded_all_engines(iso):
    """#45-A: a uuid already held by a mapping is excluded from adoptable for EVERY
    engine (v2-aware). Map a codex rollout's uuid and it drops out of adoptable."""
    from cct import adopt

    cx, _ = iso.seed_codex(iso.agent_root)
    assert any(r["uuid"] == cx for r in adopt.unmanaged_all(iso.cfg))  # adoptable first
    iso.write_mapping(iso.name("cx-owner"), uuid=cx, engine="codex", cwd=iso.agent_root)
    assert not any(r["uuid"] == cx for r in adopt.unmanaged_all(iso.cfg))  # now excluded


def test_flt_30_idv2_off_degrades_exclusion_to_legacy(iso):
    """#45-A (architect pin): the v2-aware exclusion degrades cleanly under
    CCT_IDV2=off. A v2-ONLY record (no legacy mirror) holding a transcript's uuid
    excludes it in v2 mode; with CCT_IDV2=off the mirror IS the store, the v2-only
    record is invisible, and the transcript is adoptable again — deterministic
    degradation via the legacy path, never a crash."""
    from cct import adopt
    from cct.config import Config

    u, _ = iso.seed_transcript(iso.agent_root, title="V2 Only Owned")
    iso.write_id_record(iso.name("v2owner"), engine_uuid=u, mirror=False)  # v2-only
    assert not any(r["uuid"] == u for r in adopt.unmanaged_all(iso.cfg))  # v2 excludes
    env = dict(iso.env)
    env["CCT_IDV2"] = "off"
    cfg_off = Config.from_env(env)
    assert any(r["uuid"] == u for r in adopt.unmanaged_all(cfg_off))  # off -> legacy, adoptable


def test_flt_31_codex_head_skip_and_scope_arms(iso, monkeypatch):
    """#45-A: _codex_head skips malformed rollouts (bad json + no session_meta ->
    absent); _in_scope covers root / 1-level / 2-level-out / empty; codex getmtime
    OSError -> mtime 0.0."""
    from cct import adopt

    iso.seed_codex(iso.agent_root, malformed=True)  # no uuid -> skipped
    good, _ = iso.seed_codex(iso.agent_root)
    cx = [r for r in adopt.unmanaged_all(iso.cfg) if r["engine"] == "codex"]
    assert [r["uuid"] for r in cx] == [good]  # only the well-formed rollout
    assert adopt._in_scope(iso.cfg, iso.agent_root)  # root itself
    assert adopt._in_scope(iso.cfg, os.path.join(iso.agent_root, "child"))  # 1 level
    assert not adopt._in_scope(iso.cfg, os.path.join(iso.agent_root, "a", "b"))  # 2 levels
    assert not adopt._in_scope(iso.cfg, "")  # empty cwd
    monkeypatch.setattr(adopt.os.path, "getmtime", _raise_oserror)
    rows = adopt._codex_adoptable(iso.cfg)
    assert rows and all(r["mtime"] == 0.0 for r in rows)  # OSError -> 0.0


def test_flt_32_opencode_picker_filter_and_bad_db(iso):
    """#45-A: the opencode scanner honors the picker set (`opencode session list`):
    sub-sessions (parent_id) + archived rows + out-of-scope cwds are excluded;
    time_updated 0 -> mtime 0.0; a present-but-unreadable db -> [] (a read-only
    listing never crashes ls); a MISSING db -> [] (fresh iso)."""
    from cct import adopt

    assert adopt._opencode_adoptable(iso.cfg) == []  # missing db
    top, _ = iso.seed_opencode(iso.agent_root, title="Top", time_updated=0)
    iso.seed_opencode(iso.agent_root, title="Sub", parent_id="ses_parent")  # excluded
    iso.seed_opencode(iso.agent_root, title="Arch", archived=True)  # excluded
    iso.seed_opencode(os.path.join(iso.agent_root, "a", "b"), title="Deep")  # out of scope
    oc = [r for r in adopt.unmanaged_all(iso.cfg) if r["engine"] == "opencode"]
    assert [r["title"] for r in oc] == ["Top"] and oc[0]["mtime"] == 0.0
    with open(os.path.join(iso.env["CCT_OPENCODE_DIR"], "opencode.db"), "w") as fh:
        fh.write("not a sqlite database")  # corrupt -> sqlite3.Error -> []
    assert adopt._opencode_adoptable(iso.cfg) == []


def test_flt_33_codex_head_managed_and_guard_arms(iso, tmp_path):
    """#45-A coverage (in-process, subprocess-combine-independent): _codex_head
    OSError (unreadable path) + loop-exhaust (no session_meta in the scanned head)
    both -> ('',''); _managed_uuids skips a uuid-less mapping; the non-claude adopt
    guard raises for BOTH codex and opencode targets (opencode adds the TASK-156
    note)."""
    from cct import adopt
    from cct.errors import CctError

    assert adopt._codex_head(os.path.join(iso.agent_root, "nope.jsonl")) == ("", "")  # OSError
    f = tmp_path / "r.jsonl"
    f.write_text("".join(json.dumps({"type": "event_msg"}) + "\n" for _ in range(6)))
    assert adopt._codex_head(str(f)) == ("", "")  # loop exhausts, no session_meta
    iso.write_mapping(iso.name("no-uuid"), uuid="", cwd=iso.agent_root)  # _managed_uuids skip
    cx, _ = iso.seed_codex(iso.agent_root)
    assert any(r["uuid"] == cx for r in adopt.unmanaged_all(iso.cfg))  # uuid-less map ignored
    _uuid, _jf, eng, _cwd = adopt._resolve_target(iso.cfg, cx)  # #45-B: codex now RESOLVES
    assert eng == "codex" and _uuid == cx
    sid, _ = iso.seed_opencode(iso.agent_root, title="OC")
    with pytest.raises(CctError, match="opencode resume is unproven"):
        adopt._resolve_target(iso.cfg, sid)  # opencode STAYS refused (TASK-156)


# ── FLEET-FIELD (2026-08-02): the RECORD is authoritative for membership ────


def _fleet_of(iso, name):
    from cct import mapping as mapping_mod

    return (mapping_mod.load_listing(iso.cfg, name) or {}).get("fleet") or ""


def test_flt_ff_01_register_fleet_writes_the_record(iso):
    # THE BUG: `register --fleet` wrote the REGISTRY only, so `who` listed
    # members that broadcast/restore (record-only targeting) could not see —
    # the empty-set exit 3 that stranded home-project.
    # FIX-REVERT: drop the set_fields write -> the record stays empty -> RED.
    name = spawn(iso, "ff1")
    assert _fleet_of(iso, name) == ""  # spawned without --fleet
    iso.run_in(
        name, "register", "v1", "--project", iso.name("grove"), "--fleet", "papaflat", check=0
    )
    assert _fleet_of(iso, name) == "papaflat"  # RECORD now carries it


def test_flt_ff_02_registered_fleet_is_targetable(iso):
    # The end-to-end consequence: after registering into a fleet, the fleet is
    # a usable TARGET (broadcast resolves it), not just a roster row.
    name = spawn(iso, "ff2")
    iso.run_in(
        name, "register", "v1", "--project", iso.name("grove"), "--fleet", "papaflat", check=0
    )
    from cct.broadcast import _resolve_targets
    from cct.resolve import World

    picked, _dormant = _resolve_targets(iso.cfg, World(iso.cfg), fleet="papaflat")
    assert name in picked  # the roster and the target set finally agree
    r = iso.run("broadcast", "--fleet", "papaflat", "hello fleet", check=None)
    assert r.returncode != 3 or "no members" not in (r.stdout + r.stderr)


def test_flt_ff_03_reconcile_heals_pre_existing_members(iso):
    # THE HOME-PROJECT UN-BREAKER: agents that registered BEFORE the fix have a
    # fleet in the roster and nothing in the record; register-writes-record
    # alone would only help FUTURE registers. migrate-ids heals them.
    # FIX-REVERT: drop reconcile_fleet -> this heal arm goes RED.
    from cct import ids, registry

    name = spawn(iso, "ff3")
    registry.upsert(
        iso.cfg,
        iso.name("grove"),
        name,
        fleet="papaflat",
        engine="claude",
        cwd=iso.agent_root,
        project=iso.name("grove"),
        session_id=iso.read_mapping(name)["uuid"],
    )
    assert _fleet_of(iso, name) == ""  # the broken shape: roster yes, record no
    out = io.StringIO()
    assert ids.reconcile_fleet(iso.cfg, apply=False, out=out) == 1  # dry-run counts it
    assert "would heal" in out.getvalue() and _fleet_of(iso, name) == ""  # and changes NOTHING
    r = iso.run("migrate-ids", "--apply", check=0)
    assert "healed" in r.stdout + r.stderr
    assert _fleet_of(iso, name) == "papaflat"  # now targetable
    # idempotent: a second run heals nothing (and never clobbers)
    assert ids.reconcile_fleet(iso.cfg, apply=True, out=io.StringIO()) == 0


def _sole_roster_row(iso, name, fleet_repo):
    """Drop the spawn-created roster row so ONE registry row remains.

    `spawn(..., fleet=X)` self-registers into a repo named after the fleet, so a
    test that then upserts a different fleet elsewhere ends up with TWO rows
    written in the same second — which is the AMBIGUOUS shape (ff_09), not the
    ordinary drift these tests mean to exercise.
    """
    import os

    from cct import registry

    p = registry.path(iso.cfg, fleet_repo)
    # assert rather than tolerate: if the spawn ever stops self-registering,
    # these fixtures would silently go back to testing the ambiguous shape.
    assert os.path.exists(p), f"expected the spawn to self-register into '{fleet_repo}'"
    os.unlink(p)


def test_flt_ff_04_reconcile_never_clobbers_the_authoritative_side(iso):
    # The record is AUTHORITATIVE: reconcile only ever FILLS AN EMPTY field.
    # A stale roster row must never overwrite a record that names a fleet.
    from cct import ids, registry

    name = spawn(iso, "ff4", fleet="realfleet")
    _sole_roster_row(iso, name, "realfleet")
    registry.upsert(
        iso.cfg,
        iso.name("grove"),
        name,
        fleet="staleroster",
        engine="claude",
        cwd=iso.agent_root,
        project=iso.name("grove"),
        session_id=iso.read_mapping(name)["uuid"],  # UPDATE the agent's row, never a duplicate
    )
    assert ids.reconcile_fleet(iso.cfg, apply=True, out=io.StringIO()) == 0
    assert _fleet_of(iso, name) == "realfleet"  # untouched


def test_flt_ff_07_roster_view_edge_rows(iso):
    # The roster view is DERIVED metadata read off files other agents write, so
    # its edges must degrade quietly: a corrupt
    # registry is skipped (FLT-06), a nameless row is ignored, an empty fleet
    # is not a membership claim, and a registry row whose agent has no mapping
    # is roster history rather than drift.
    import json as _json

    from cct import ids, registry

    iso.repo("grove")
    iso.repo("other")
    with open(registry.path(iso.cfg, iso.name("grove")), "w") as fh:
        fh.write("{ not json at all")  # corrupt -> skipped
    with open(registry.path(iso.cfg, iso.name("other")), "w") as fh:
        _json.dump(
            {
                "agents": {
                    "k1": {"fleet": "f1"},  # NO name -> ignored
                    "k2": {"name": iso.name("nomap"), "fleet": ""},  # empty fleet
                    "k3": {"name": iso.name("ghost"), "fleet": "f2"},  # no mapping on disk
                }
            },
            fh,
        )
    view = registry.fleet_by_agent(iso.cfg)
    assert iso.name("nomap") in view and view[iso.name("nomap")] == ""
    assert not any(k for k in view if k == "")  # the nameless row never registers
    assert ids.reconcile_fleet(iso.cfg, apply=True, out=io.StringIO()) == 0  # nothing to heal


def test_flt_ff_08_roster_view_is_order_independent(iso):
    # DETERMINISM PIN (reviewer finding on 75710c4): ff_07 covers only EDGE rows,
    # so BOTH halves of the determinism fix could be reverted with every test
    # still green — a determinism regression would ship uncaught (the
    # coverage-corollary class, same as the SHV-10 union pin).
    #
    # The real hazard: ONE agent can hold SEVERAL registry rows — the registry
    # keys by uuid falling back to name, so a pre-uuid registration leaves a
    # name-keyed row beside the later uuid-keyed one — and same-second writes
    # TIE on updated_at. The winner must not depend on dict/filesystem order,
    # or the roster view flaps between runs on identical inputs.
    #
    # Falsifies BOTH halves: feeding the SAME tied rows in BOTH insertion
    # orders must yield the SAME winner. Drop the (updated_at, key) tiebreak ->
    # last-writer-wins -> the two orders disagree -> RED. Drop the sorted
    # iteration -> dict order decides -> the two orders disagree -> RED.
    import json as _json

    from cct import registry

    name = iso.name("tiedrows")
    tied = {
        "zzz-name-keyed": {"name": name, "fleet": "fleet-Z", "updated_at": "2026-08-02T12:00:00Z"},
        "aaa-uuid-keyed": {"name": name, "fleet": "fleet-A", "updated_at": "2026-08-02T12:00:00Z"},
    }
    winners = []
    for order in (list(tied), list(reversed(list(tied)))):
        iso.repo("ord")
        with open(registry.path(iso.cfg, iso.name("ord")), "w") as fh:
            _json.dump({"agents": {k: tied[k] for k in order}}, fh)  # SAME rows, both orders
        winners.append(registry.fleet_by_agent(iso.cfg)[name])
    assert winners[0] == winners[1], f"order-dependent roster: {winners}"
    assert winners[0] == "fleet-Z"  # (updated_at, key) max -> the 'zzz' key wins, always


def test_flt_ff_09_disagreeing_tie_is_refused_not_guessed(iso):
    # AMBIGUITY REFUSAL (measured in the live store 2026-08-02: 2 of 31
    # multi-row agents are in exactly this state — tracker-co-manager claimed
    # 'user-assistant' vs 'tracker', tracker claimed 'personal' vs 'tracker', each
    # pair written in the SAME second). The real shape is TWO UUID-KEYED rows
    # in DIFFERENT repo registries — there is no stale name-keyed row involved,
    # because upsert deletes those.
    #
    # A DERIVED store has no authority to break its own tie, and the heal would
    # make the guess PERMANENT in the authoritative record. So: heal SKIPS.
    # FIX-REVERT: let the heal resolve a disagreeing tie -> RED here.
    import json as _json

    from cct import ids, registry

    name = spawn(iso, "ff9")
    assert _fleet_of(iso, name) == ""  # record empty: the heal would otherwise fire
    stamp = "2026-08-02T12:00:00Z"
    for repo, fl in (("repoA", "fleet-alpha"), ("repoB", "fleet-beta")):
        iso.repo(repo)
        with open(registry.path(iso.cfg, iso.name(repo)), "w") as fh:
            _json.dump(
                {
                    "agents": {
                        f"uuid-of-{repo}": {
                            "name": name,
                            "fleet": fl,
                            "session_id": f"uuid-of-{repo}",
                            "updated_at": stamp,
                        }
                    }
                },
                fh,
            )
    assert registry.ambiguous_fleets(iso.cfg)[name] == ["fleet-alpha", "fleet-beta"]

    out = io.StringIO()
    assert ids.reconcile_fleet(iso.cfg, apply=True, out=out) == 0  # healed NOTHING
    assert "AMBIGUOUS roster" in out.getvalue() and "refusing to guess" in out.getvalue()
    assert _fleet_of(iso, name) == ""  # the authoritative record was NOT written


def test_flt_ff_10_later_read_rows_never_displace_the_winner(iso):
    # The other half of the deterministic-winner contract, and it is only
    # reachable ACROSS registries: sorting hides it within one file, but rows
    # live in different repo registries in the real store, so a LATER-READ row
    # can be older, or tied with a lower key. Neither may displace the winner.
    #   repoA (read first) holds the WINNER: newest stamp, higher key.
    #   repoB (read second) holds an OLDER row and a TIED-but-lower-key row.
    import json as _json

    from cct import registry

    name = iso.name("ff10")
    iso.repo("repoA")
    iso.repo("repoB")
    with open(registry.path(iso.cfg, iso.name("repoA")), "w") as fh:
        _json.dump(
            {
                "agents": {
                    "zzz-winner": {
                        "name": name,
                        "fleet": "fleet-WIN",
                        "updated_at": "2026-08-02T12:00:00Z",
                    }
                }
            },
            fh,
        )
    with open(registry.path(iso.cfg, iso.name("repoB")), "w") as fh:
        _json.dump(
            {
                "agents": {
                    "aaa-tied-lower-key": {
                        "name": name,
                        "fleet": "fleet-TIED",
                        "updated_at": "2026-08-02T12:00:00Z",
                    },  # tie, lower key
                    "mmm-older": {
                        "name": name,
                        "fleet": "fleet-OLD",
                        "updated_at": "2026-08-01T09:00:00Z",
                    },  # strictly older
                }
            },
            fh,
        )
    assert registry.fleet_by_agent(iso.cfg)[name] == "fleet-WIN"
    # the TIED row still counts as a contradictory claim; the strictly OLDER one does not
    assert registry.ambiguous_fleets(iso.cfg)[name] == ["fleet-TIED", "fleet-WIN"]


def test_flt_34_register_accepts_an_explicit_name_and_files_it_under_its_own_cwd(iso, tmp_path):
    """FLT-34 [I] `cct register --name <s>`: the escape hatch the identity ruling already named.

    THE GAP THIS CLOSES was real and had a hand-fixed casualty. The write-verb rule is "a
    resolvable pane OR an explicit --name", because an inherited origin cannot identify a writer
    -- and `set-task`/`agent-status` carried both halves while `register` carried only the first.
    So a CODEX agent, whose shells are daemon-parented and break pane ancestry, could not
    register at all: it failed "not inside a tmux session", and one live agent's fleet had to be
    set by hand with `mapping.set_fields`. A missing affordance is what hand-edited state is made
    of.

    THE CWD ASSERTION IS THE LOAD-BEARING ONE. Registering ANOTHER session must file it under
    ITS OWN cwd; the obvious one-line version keeps `world.cwd()` and files the target under
    whatever repo the operator happened to be standing in -- silently, at rc 0, which is how it
    would survive review.
    """
    target = spawn(iso, "flt34", repo="grove")
    own_cwd = iso.read_mapping(target).get("cwd")
    assert own_cwd, "fixture drifted: the target has no recorded cwd to compare against"

    # Run from a DIFFERENT directory than the target's, which is the whole point of the case.
    elsewhere = tmp_path / "somewhere-else"
    elsewhere.mkdir()
    # --project is passed because the target sits at the ~/Agent root, where cct correctly
    # REFUSES to guess a repo. That refusal is pre-existing FLT behaviour, not this unit's.
    iso.run(
        "register",
        "flt34 desc",
        "--name",
        target,
        "--fleet",
        "orbit",
        "--project",
        iso.name("grove"),
        cwd=str(elsewhere),
        check=0,
    )

    # ASSERTED ON THE REGISTRY, which is where register actually writes cwd
    # (registry.upsert(..., cwd=...)). My first version read the MAPPING's cwd -- a field
    # register never touches -- so it passed whatever the code did, and arm flt-34 SURVIVED and
    # said so. A test that reads the wrong store is indistinguishable from a working guard.
    row = next(v for v in reg(iso, "grove")["agents"].values() if v["name"] == target)
    assert row["cwd"] == own_cwd, (
        f"registering by --name filed the target under the CALLER's cwd: {row['cwd']!r} instead "
        f"of its own {own_cwd!r}"
    )
    assert iso.read_mapping(target).get("fleet") == "orbit", iso.read_mapping(target)

    # an unknown name is REFUSED rather than creating a phantom roster row
    bad = iso.run(
        "register",
        "x",
        "--name",
        iso.name("flt34-nope"),
        "--project",
        iso.name("grove"),
        check=None,
    )
    assert bad.returncode != 0, bad.stdout
    assert "no mapping" in (bad.stdout + bad.stderr), bad.stderr

    # and without --name, outside a pane, the refusal now NAMES the escape hatch
    bare = iso.run("register", "x", check=None)
    assert bare.returncode != 0
    assert "--name" in (bare.stdout + bare.stderr), (
        f"the refusal does not name the way out: {bare.stderr!r}"
    )


def test_flt_38_plain_register_name_never_rewrites_a_paneless_identity(iso):
    """CALLS r2 finding 1 (MUST): `cct register --name <call-identity>` is an ordinary fleet
    verb with no gate — it must refuse instead of rewriting the identity's roster row and
    mapping fleet (which is what broadcast/who target)."""
    name = _mk_paneless(iso, "call-d")
    iso.repo("grove")
    r = iso.run(
        "register",
        "EVIL desc",
        "--name",
        name,
        "--project",
        iso.name("grove"),
        "--fleet",
        "evilfleet",
        check=None,
    )
    assert r.returncode == 2 and "pane-less" in (r.stdout + r.stderr)
    from cct import mapping as mapping_mod

    assert mapping_mod.load(iso.cfg, name)["fleet"] == "cct"  # nothing rewritten
    assert "EVIL desc" not in iso.run("who", "cct", check=0).stdout


def test_flt_39_who_row_marks_every_arm():
    """gate train 322: the fresh-fallback warning moved into _who_row_marks — render every
    arm of the helper (the moved lines + the CALLS pane-less mark): engine from the mapping
    / the registry row / the default, the pty pill, the fresh-fallback warning from both
    sources, live/dormant marks, and the kind=call member's own mark."""
    from cct import fleet

    assert fleet._who_row_marks({"engine": "codex", "pty": True}, {}, True) == (
        "●live",
        " pty",
        "codex",
    )
    mark, extra, engine = fleet._who_row_marks(
        {"resume_status": "fresh-fallback"}, {"engine": "agy"}, False
    )
    assert (mark, engine) == ("○dormant", "agy") and "context dropped (fresh-fallback)" in extra
    mark, extra, engine = fleet._who_row_marks({}, {"resume_status": "fresh-fallback"}, False)
    assert mark == "○dormant" and "context dropped (fresh-fallback)" in extra  # the row source
    mark, extra, engine = fleet._who_row_marks({}, {}, False)
    assert (mark, extra, engine) == ("○dormant", "", "claude")  # defaults, no pills
    mark, extra, engine = fleet._who_row_marks({"kind": "call"}, {}, False)
    assert mark == "◇pane-less" and "sends stored in its inbox" in extra
    assert engine == "claude"


def test_flt_name_guard_skips_a_nameless_row_and_a_fleetless_broadcast_says_nothing(iso):
    from cct import broadcast, registry

    iso.repo("names")
    with open(registry.path(iso.cfg, iso.name("names")), "w") as fh:
        json.dump({"version": 4, "agents": {"a1": {"name": "a1"}, "a2": {"name": ""}}}, fh)
    assert registry.all_agent_names(iso.cfg) == {"a1"}
    assert broadcast._elsewhere(iso.cfg, None) == ""


def test_flt_40_who_takes_the_names_from_the_listing_it_already_read(iso, monkeypatch):
    from cct import fleet
    from cct import mapping as mapping_mod
    from cct.resolve import World

    mine, other, gone = iso.name("who-mine"), iso.name("who-other"), iso.name("who-gone")
    iso.write_mapping(mine, fleet="wf")
    iso.write_mapping(other, fleet="elsewhere")
    listing = mapping_mod.load_all_listing(iso.cfg)
    assert list(listing) == mapping_mod.all_names(iso.cfg)  # why the listing stands in for them
    before = io.StringIO()
    fleet.who(iso.cfg, World(iso.cfg), "wf", out=before)
    reads = []
    monkeypatch.setattr(
        mapping_mod, "load_all_listing", lambda c: reads.append("listing") or listing
    )
    monkeypatch.setattr(mapping_mod, "all_names", lambda *a, **k: reads.append("names") or [])
    monkeypatch.setattr(mapping_mod, "archived_names", lambda c: [mine, gone])
    after = io.StringIO()
    fleet.who(iso.cfg, World(iso.cfg), "wf", out=after)
    assert after.getvalue() == before.getvalue()  # an ACTIVE name is never hidden as archived
    assert mine in after.getvalue() and other not in after.getvalue()
    assert reads == ["listing"]
