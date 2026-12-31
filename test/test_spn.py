"""SPN section — create_session / identity, F1 class (TEST_SPEC §2)."""

import json
import os
import subprocess
import time

import pytest
from conftest import CCT_BIN, DUMMY, wait_for

from cct import cli
from cct.errors import EXIT_USAGE, CctError
from cct.resolve import World

pytestmark = pytest.mark.integration

UUID_HEX = set("0123456789abcdef-")


def spawn(iso, name, *extra, env=None, check=0):
    return iso.run(name, "--detach", *extra, env=env, check=check)


def test_spn_01_uuid_upfront_mapping_before_launch(iso):
    name = iso.name("boot")
    spawn(iso, name, env={"SLOW_BOOT": "3"})
    m = iso.read_mapping(name)  # immediately after return
    assert m["uuid"] and set(m["uuid"]) <= UUID_HEX
    assert "❯" not in iso.pane_text(name)  # engine still booting
    map_mtime = os.path.getmtime(iso.mapping_path(name))
    launch = wait_for(lambda: iso.launch_or_none(m["uuid"]), desc="launch record")
    assert map_mtime <= launch["ts"] + 0.05  # mapping strictly first (F1)


def test_spn_02_engine_launched_with_session_id(iso):
    name = iso.name("argv")
    spawn(iso, name)
    uuid = iso.read_mapping(name)["uuid"]
    launch = wait_for(lambda: iso.launch_or_none(uuid), desc="launch record")
    i = launch["argv"].index("--session-id")
    assert launch["argv"][i + 1] == uuid


def test_spn_03_detached_spawn_has_uuid_immediately(iso):
    name = iso.name("detached")
    spawn(iso, name)  # never attached, 0-size pane
    assert iso.read_mapping(name)["uuid"]  # historical orphan case dead


def test_spn_04_kill_then_resume_same_uuid(iso):
    name = iso.name("roundtrip")
    spawn(iso, name)
    iso.wait_ready(name)
    uuid = iso.read_mapping(name)["uuid"]
    iso.tmux("kill-session", "-t", "=" + name)
    spawn(iso, name)
    launch = wait_for(
        lambda: (iso.launch_or_none(uuid) or {}).get("resumed") and iso.dummy_launch(uuid),
        desc="resume launch",
    )
    assert launch["sid"] == uuid
    m = iso.read_mapping(name)
    assert m["uuid"] == uuid and m["resume_status"] == "resumed"


def test_spn_05_spawn_twice_idempotent(iso):
    name = iso.name("twice")
    spawn(iso, name)
    iso.wait_ready(name)
    raw_before = open(iso.mapping_path(name), "rb").read()
    r = spawn(iso, name)
    assert "live" in r.stderr
    assert iso.live_sessions().count(name) == 1
    assert len(iso.live_sessions()) == 1
    assert open(iso.mapping_path(name), "rb").read() == raw_before


def test_spn_06_mapping_schema_exact(iso):
    name = iso.name("schema")
    spawn(iso, name)
    with open(iso.mapping_path(name)) as fh:
        m = json.load(fh)
    # CMP-03 contract: frozen FIELD_ORDER prefix; additive fields ride AFTER it.
    # #50-A: the v2 pointer is additive and stays the LAST key of the mirror.
    assert list(m.keys())[:11] == [
        "tmux_name",
        "cwd",
        "uuid",
        "engine",
        "model",
        "resume_status",
        "project",
        "fleet",
        "account",
        "started_at",
        "tags",
    ]
    assert list(m.keys())[-1] == "cct_uuid" and m["cct_uuid"]
    assert m["tmux_name"] == name
    assert m["uuid"] != ""  # claude-shaped: uuid at spawn
    assert isinstance(m["started_at"], int)
    assert m["resume_status"] == "none"
    assert m["tags"] == []
    # single line (CMP-03 byte shape)
    assert open(iso.mapping_path(name), "rb").read().count(b"\n") == 0


def test_spn_07_slow_tui_spawn_returns_uuid_at_t0(iso):
    name = iso.name("slow")
    t0 = time.monotonic()
    spawn(iso, name, env={"SLOW_BOOT": "30"})
    assert time.monotonic() - t0 < 10  # spawn does NOT wait for boot
    assert iso.read_mapping(name)["uuid"]
    assert name in iso.live_sessions()
    assert "/rename" not in iso.pane_text(name)  # rename deferred


def test_spn_08_engine_dies_during_boot(iso):
    name = iso.name("dies")
    spawn(iso, name, env={"EXIT_AFTER": "1"})
    uuid = iso.read_mapping(name)["uuid"]
    wait_for(
        lambda: name not in iso.live_sessions(), timeout=8, desc="session gone after engine death"
    )
    assert iso.live_sessions() == []  # no zombie tmux session
    m = iso.read_mapping(name)  # mapping remains, resumable
    assert m["uuid"] == uuid
    spawn(iso, name)  # EXIT_AFTER gone: fresh server env
    launch = wait_for(
        lambda: (iso.launch_or_none(uuid) or {}).get("resumed") and iso.dummy_launch(uuid),
        desc="resume after death",
    )
    assert launch["sid"] == uuid


def test_spn_09_never_ready_titler_gives_up(iso):
    name = iso.name("neverready")
    spawn(iso, name, env={"NEVER_READY": "1", "CCT_READY_TIMEOUT": "2"})
    assert iso.read_mapping(name)["uuid"]  # uuid recorded regardless
    time.sleep(3.5)  # titler timeout + margin
    assert name in iso.live_sessions()  # no crash, no infinite loop
    assert "/rename" not in iso.pane_text(name)  # never typed into blank TUI


def test_spn_10_window_size_latest_every_engine(iso):
    name = iso.name("wsz")
    spawn(iso, name)
    out = iso.tmux("show-options", "-w", "-t", name, "window-size").stdout
    assert "latest" in out


def test_spn_11_parallel_spawns_no_cross_contamination(iso):
    # clearly distinct names — near-miss names would (correctly) trip the
    # RES-16 typo guard against already-spawned siblings
    words = ["alpha", "bravo", "charli", "delta", "echox", "foxtrot", "golfx", "hotelx"]
    names = [iso.name(w) for w in words]
    procs = [
        subprocess.Popen(
            [CCT_BIN, n, "--detach"],
            env=iso.env,
            cwd=iso.agent_root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for n in names
    ]
    assert [p.wait(timeout=30) for p in procs] == [0] * 8
    assert sorted(iso.live_sessions()) == sorted(names)
    uuids = {}
    for n in names:
        m = iso.read_mapping(n)
        assert m["tmux_name"] == n
        uuids[n] = m["uuid"]
    assert len(set(uuids.values())) == 8  # 8 distinct uuids
    for n in names:  # dummy got exactly its uuid
        launch = wait_for(lambda n=n: iso.launch_or_none(uuids[n]), desc=f"launch record {n}")
        assert launch["sid"] == uuids[n]


def test_spn_12_recovery_from_crash_mid_spawn(iso):
    # State a SIGKILLed cct leaves behind: mapping written (F1: first), tmux
    # session launched, no cosmetics. Re-running must attach, never duplicate.
    name = iso.name("crashed")
    repo = iso.repo("crashed-repo")
    uuid, _ = iso.seed_transcript(repo)
    iso.write_mapping(name, uuid=uuid, cwd=repo)
    iso.raw_session(name, f"{DUMMY} --session-id {uuid}")
    r = spawn(iso, name)
    assert "live" in r.stderr
    assert iso.live_sessions() == [name]  # attached, not duplicated
    iso.tmux("kill-session", "-t", "=" + name)
    spawn(iso, name)  # and resumes, never forks
    launch = wait_for(
        lambda: (iso.launch_or_none(uuid) or {}).get("resumed") and iso.dummy_launch(uuid),
        desc="post-crash resume",
    )
    assert launch["sid"] == uuid
    assert iso.read_mapping(name)["uuid"] == uuid


def test_spn_13_yolo_flag_and_forever_state(iso, human_caller):
    flag = "--dangerously-skip-permissions"
    plain, yolo = iso.name("plain"), iso.name("yolo")
    spawn(iso, plain)
    spawn(iso, yolo, "--yolo")
    u_plain = iso.read_mapping(plain)["uuid"]
    u_yolo = iso.read_mapping(yolo)["uuid"]
    assert flag not in wait_for(lambda: iso.launch_or_none(u_plain), desc="l1")["argv"]
    assert flag in wait_for(lambda: iso.launch_or_none(u_yolo), desc="l2")["argv"]

    assert cli.cmd_yolo(iso.cfg, ["forever"]) == 0
    assert os.path.isfile(os.path.join(iso.cct_dir, "yolo"))
    assert iso.run("yolo", "status", check=0).stdout.strip() == "forever"
    forever = iso.name("forever")
    spawn(iso, forever)
    u_f = iso.read_mapping(forever)["uuid"]
    assert flag in wait_for(lambda: iso.launch_or_none(u_f), desc="l3")["argv"]
    iso.run("yolo", "off", check=0)
    assert iso.run("yolo", "status", check=0).stdout.strip() == "off"


def test_spn_14_fleet_preregisters_and_sets_tmux_option(iso):
    fleet = iso.name("fl")
    name = iso.name("fl-dev")
    spawn(iso, name, "--fleet", fleet)
    reg_path = os.path.join(iso.agent_root, fleet, "cct-agents.json")
    with open(reg_path) as fh:
        reg = json.load(fh)
    assert reg["version"] == 4
    uuid = iso.read_mapping(name)["uuid"]
    entry = reg["agents"][uuid]
    assert entry["name"] == name and entry["fleet"] == fleet
    assert entry["session_id"] == uuid
    assert fleet in iso.tmux("show-options", "-t", name, "@fleet").stdout
    assert "@org" in iso.tmux("show-options", "-t", name, "@org").stdout  # footer Org: is set too
    assert iso.read_mapping(name)["fleet"] == fleet


def test_spn_15_uuid_collision_refused(iso):
    from cct import mapping
    from cct.errors import CctError

    cfg = iso.cfg
    cfg.ensure_dirs()
    u = "33333333-3333-4333-8333-333333333333"
    mapping.upsert(cfg, iso.name("owner"), cwd=iso.agent_root, uuid=u, engine="claude")
    with pytest.raises(CctError) as e:
        mapping.upsert(cfg, iso.name("thief"), cwd=iso.agent_root, uuid=u, engine="claude")
    assert e.value.exit_code == 3
    assert iso.name("owner") in str(e.value)


def test_spn_16_recorded_cwd_matches_pane_cwd(iso):
    name = iso.name("cwdrec")
    repo = iso.repo("cwdrepo")
    spawn(iso, name, "--cwd", repo)
    m = iso.read_mapping(name)
    assert m["cwd"] == repo
    pane = iso.tmux(
        "display-message", "-p", "-t", f"={name}:", "#{pane_current_path}"
    ).stdout.strip()
    assert os.path.realpath(pane) == os.path.realpath(repo)


# ── TMX — tmux hosting UX parity (§22c, flip-parity) ─────────────────────────
def _show_opt(iso, name, opt):
    return iso.tmux("show-options", "-v", "-t", f"={name}:", opt).stdout.strip()


def test_tmx_01_spawn_sets_mouse_and_window_size(iso):
    # TMX-01: every spawned session gets `mouse on` (scrollwheel scrolls the pane) + `window-size
    # latest` (attaching clients reflow) — USER's ~/.tmux.conf expects them the instant we flip.
    name = iso.name("tmx1")
    spawn(iso, name)
    assert _show_opt(iso, name, "mouse") == "on"
    assert _show_opt(iso, name, "window-size") == "latest"


def test_tmx_02_04_account_pill_reflects_the_account(iso):
    # TMX-02/04: @acct is the status-bar account pill — unset (empty) for the DEFAULT account, the
    # account label for a non-default. switch routes through the SAME create_session @acct set, so
    # a switched-to-SGR session shows the SGR pill (this proves the shared @acct-from-account path).
    default = iso.name("tmx-def")
    spawn(iso, default)
    assert _show_opt(iso, default, "@acct") == ""  # default account -> no pill
    iso.setup_account("b")
    acct = iso.name("tmx-b")
    spawn(iso, acct, "--account", "b")
    assert _show_opt(iso, acct, "@acct") == "b"  # non-default -> the pill shows the account


# ── TIL-01 — the spawn titler must not type into a modal ─────────────────────
def test_til_01_the_titler_never_types_into_a_dialog(iso):
    """THE HAZARD, and the product already knew it on the OTHER path.

    claude's `ready_marker` IS the prompt glyph, and a dialog paints that same glyph on its
    selected row — the dummy's DIALOG mode is modelled on exactly that. So "the marker is on
    screen" is NOT "safe to send keys", and the titler, which runs on EVERY spawn, used the marker
    alone: it typed `/rename <name>` + ENTER into a modal, where that Enter CONFIRMS whatever row
    is selected. `cct rename` has had `_pane_takes_keys` since RNI-01 and its docstring names this
    case ("the resume picker's lossy default; its selection glyph IS the ready marker"); the
    titler did not.
    Measured symptom before the fix: `test_eao_04` reddened ~1 run in 6 at load 30+ because the
    titler's `/rename` appeared in a pane that case had snapshotted — same rate on prod 94c3720
    and on the brf-race branch, so it was never range-specific.

    THE WAIT IS THE TEST HERE (direction-of-assertion): "no keys arrived" has nothing to poll for,
    so the 3 s window stays, and it is ten of the titler's own 0.3 s poll cycles.
    FIX-REVERT: gate the titler on `eng.ready_marker in pane` again -> it types into the dialog.
    """
    name = iso.name("til1")
    iso.run(name, "--detach", "--new", env={"DIALOG": "1"}, check=0)
    # the dialog's LAST line, not its first: the dummy paints three lines over three writes
    wait_for(lambda: "tell Claude what to do differently" in iso.pane_text(name), desc="dialog up")

    time.sleep(3)

    pane = iso.pane_text(name)
    assert "/rename" not in pane, f"the titler typed into a modal:\n{pane[-500:]}"
    assert "Do you want to proceed?" in pane  # the dialog is still up, unanswered
    assert "tell Claude what to do differently" in pane


def test_til_01b_a_busy_pane_is_waited_out_not_abandoned(iso):
    """The gate must DEFER, never give up: the deadline was already the giving-up condition.

    A pane that is merely mid-turn becomes idle on its own, so the titler has to keep polling
    through the busy window and land its rename afterwards. Without this, "do not type into a
    non-idle pane" would silently become "never rename a session that booted busy".
    """
    name = iso.name("til1b")
    iso.run(name, "--detach", "--new", env={"BUSY_SECONDS": "4"}, check=0)
    wait_for(
        lambda: "Renamed to:" in iso.pane_text(name),
        timeout=40,
        desc="the titler waits out the busy window and then renames",
        diag=lambda: f"pane tail: {iso.pane_text(name)[-300:]!r}",
    )


def _spawn_fleeted(iso, suffix, fleet):
    """A live, READY session carrying `fleet` — the spawner side of the inheritance cases.

    Built on this file's own `spawn()` rather than a second launcher, so the flag path these
    cases lean on is the same one every other SPN case exercises.
    """
    name = iso.name(suffix)
    spawn(iso, name, "--new", "--fleet", fleet)
    iso.wait_ready(name)
    return name


def test_spn_17_a_fresh_spawn_inherits_only_an_established_spawners_fleet(iso, monkeypatch):
    """SPN-17 [U] the new rung: inherit the SPAWNER's fleet, and only on proven identity.

    WHY THE RUNG EXISTS (USER ruling 2026-10-23): an agent spawning a helper had to repeat
    `--fleet <its own fleet>` or the child landed in "(no fleet)" and fell off the dashboard's
    fleet view. The spawner already knows its own fleet.

    THE GATE IS PROVENANCE, NOT ENGINE NAME, and that is the whole security argument.
    `ESTABLISHED` is the ancestry-derived rung -- the only one a caller does not control.
    Accepting ENV_ASSERTED / BRIDGED / CLAIMED would let anyone choose their child's fleet by
    exporting one variable: a claim laundered into a stored attribute, the forged-TMUX_PANE
    shape. Driving every provenance value is the point of this case, because the ONE that
    inherits and the four that do not are indistinguishable from the call site.

    IT IS ALSO HOW THE CODEX EXCLUSION FALLS OUT -- by property, not by special case. A codex
    spawner cannot prove identity by tmux ancestry today, so it never reaches ESTABLISHED and
    never inherits, with nothing to remember to delete when the bridging unit lands.
    """
    from cct import lifecycle, messaging
    from cct.provenance import BRIDGED, CLAIMED, ENV_ASSERTED, ESTABLISHED, UNKNOWN

    parent = iso.name("spn17-parent")
    iso.write_mapping(parent, uuid="00000000-0000-4000-8000-0000000000aa", fleet="orbit")
    world = World(iso.cfg)

    def _as(name, prov):
        monkeypatch.setattr(
            messaging, "resolved_sender_prov", lambda c, w, o="", _n=name, _p=prov: (_n, _p)
        )

    _as(parent, ESTABLISHED)
    assert lifecycle._spawner_fleet(iso.cfg, world) == "orbit", "the rung does not fire at all"
    for prov in (ENV_ASSERTED, BRIDGED, CLAIMED, UNKNOWN):
        _as(parent, prov)
        assert lifecycle._spawner_fleet(iso.cfg, world) == "", (
            f"{prov} conferred a fleet: a caller-controlled identity became a stored attribute"
        )

    # a spawner cct does not know, and a spawner with no fleet of its own, both yield nothing
    _as(iso.name("spn17-ghost"), ESTABLISHED)
    assert lifecycle._spawner_fleet(iso.cfg, world) == ""
    fleetless = iso.name("spn17-fleetless")
    iso.write_mapping(fleetless, uuid="00000000-0000-4000-8000-0000000000bb")
    _as(fleetless, ESTABLISHED)
    assert lifecycle._spawner_fleet(iso.cfg, world) == ""

    # AND A SPAWN IS NEVER FAILED OVER THIS. An unusable origin claim raises out of the
    # resolver; inheritance is a convenience and must not take a spawn down with it.
    def _boom(*a, **k):
        raise CctError("cct: invalid send origin 'x@@y'", EXIT_USAGE)

    monkeypatch.setattr(messaging, "resolved_sender_prov", _boom)
    assert lifecycle._spawner_fleet(iso.cfg, world) == ""


def test_spn_18_a_forged_env_pane_cannot_confer_a_fleet(iso):
    """SPN-18 [I] end to end: TMUX_PANE is a CLAIM, and a claim does not carry a fleet across.

    The in-process case (SPN-17) drives provenance values directly; this one goes through a real
    `cct` subprocess with TMUX/TMUX_PANE set to a fleeted session, which is exactly the shape a
    caller can forge. The child must come out fleetless. Asserted on the stored mapping rather
    than on an exit code, because the wrong behaviour here succeeds quietly.
    """
    parent = _spawn_fleeted(iso, "spn18-parent", "orbit")
    child = iso.name("spn18-child")
    iso.run(child, "--new", "--detach", env=iso.pane_env(parent), check=0)
    iso.wait_ready(child)
    got = json.loads(open(iso.mapping_path(child)).read())
    assert got.get("fleet", "") == "", (
        f"a forged TMUX_PANE conferred fleet {got.get('fleet')!r} on the child -- an env claim "
        f"became a stored attribute"
    )
    # POSITIVE CONTROL: the explicit flag still lands, so the empty value above is the GATE
    # refusing a claim and not fleet-writing being broken.
    flagged = iso.name("spn18-flagged")
    iso.run(flagged, "--new", "--detach", "--fleet", "orbit", env=iso.pane_env(parent), check=0)
    iso.wait_ready(flagged)
    assert json.loads(open(iso.mapping_path(flagged)).read()).get("fleet") == "orbit"


def test_spn_19_effort_is_validated_refused_and_replayed(iso):
    """SPN-19 [U] `--effort`: validated, REFUSED where unsupported, and replayed on codex resume.

    MEASURED AGAINST codex-cli 0.163.0 RATHER THAN ASSUMED, because the whole feature depends on
    one fact about an external CLI: `-m` and `-c` are GLOBAL flags, and a global placed BEFORE
    the subcommand is SEMANTICALLY APPLIED, not merely tolerated -- `codex -m gpt-5 doctor`
    reports gpt-5 against a gpt-6-astra baseline. The control matters as much: an unknown global
    in the same position is REJECTED (rc 2, "unexpected argument"), so the acceptance is earned
    rather than a parser that swallows anything. What is NOT verified, and is therefore not
    claimed: `doctor` does not surface reasoning effort, so `-c model_reasoning_effort=` is
    proven to PARSE on that path and inferred -- not measured -- to apply.

    POSITION IS THE ASSERTION. Both globals must land BETWEEN the binary and `resume`; after the
    subcommand they are resume's own arguments and mean something else entirely.

    AND THE REFUSAL IS THE POINT OF THE CAPABILITY FLAG. An engine with no reasoning-effort
    concept REFUSES rather than dropping the flag: an effort request that silently vanishes
    leaves the operator believing they changed how the model thinks, with nothing on screen
    saying otherwise. Gated on `supports_effort`, never on an engine-name list, so a future
    engine that gains one is a one-line change instead of a condition nobody updates.
    """
    from cct.cli import EFFORT_VALUES, parse_spawn_args
    from cct.engines import ENGINES

    # VALIDATED AT PARSE TIME, and the error names the whole set
    for good in EFFORT_VALUES:
        assert parse_spawn_args(["x", "--effort", good]).effort == good
    with pytest.raises(CctError) as e:
        parse_spawn_args(["x", "--effort", "insane"])
    assert "insane" in str(e.value)
    for v in EFFORT_VALUES:
        assert v in str(e.value), f"the refusal must name {v}"
    assert e.value.exit_code == EXIT_USAGE

    codex, claude = ENGINES["codex"], ENGINES["claude"]
    assert codex.supports_effort and not claude.supports_effort

    # LAUNCH: codex carries the global config flag
    launch = codex.launch_argv(iso.cfg, model="gpt-5", effort="high")
    assert "-c" in launch and "model_reasoning_effort=high" in launch
    assert launch[launch.index("-c") + 1] == "model_reasoning_effort=high"

    # RESUME: BOTH replayed, and BEFORE the subcommand. `model` was dropped entirely on this
    # path before this unit, so a resumed codex session reverted to the configured default.
    res = codex.resume_argv(iso.cfg, model="gpt-5", effort="xhigh", session_id="")
    assert res is not None
    assert "resume" in res, res
    sub = res.index("resume")
    # COUNT FIRST, THEN POSITION. `index()` returns the FIRST hit, so a build that emitted the
    # globals twice -- once correctly and once after the subcommand -- would satisfy a
    # position-only check. My own arm did exactly that before this line existed, which is how
    # the gap was found: it survived while looking armed.
    assert res.count("-m") == 1 and res.count("-c") == 1, res
    assert res.index("-m") < sub and res.index("-c") < sub, res
    assert res[res.index("-m") + 1] == "gpt-5"
    assert res[res.index("-c") + 1] == "model_reasoning_effort=xhigh"

    # REFUSED, not dropped, on an engine with no such concept -- both argv paths
    for build in (claude.launch_argv, claude.resume_argv):
        with pytest.raises(CctError) as e2:
            build(iso.cfg, effort="high", session_id="s")
        assert "--effort" in str(e2.value) and "claude" in str(e2.value)
    # and with NO effort the same engine is untouched
    assert claude.launch_argv(iso.cfg, model="sonnet") == claude.launch_argv(
        iso.cfg, model="sonnet", effort=""
    )


def test_spn_20_effort_persists_in_the_mapping_and_is_inherited(iso):
    """SPN-20 [I] effort lands in the mapping row and a resume inherits it with no flag.

    APPENDED LAST in FIELD_ORDER, never grouped beside `model`: C52 pins the first ten mapping
    keys as a PREFIX, and the bus row taught this one unit ago when a field placed beside its
    semantic sibling broke an ordered tail assertion. Append is the convention because other
    builds read these rows.
    """
    name = iso.name("spn20")
    spawn(iso, name, "--new", "--engine", "dummy")
    iso.wait_ready(name)
    m = iso.read_mapping(name)
    assert "effort" in m, list(m)
    base = [
        "tmux_name",
        "cwd",
        "uuid",
        "engine",
        "model",
        "resume_status",
        "project",
        "fleet",
        "account",
        "started_at",
    ]
    assert list(m)[: len(base)] == base, list(m)
    assert list(m).index("effort") >= len(base), f"effort must follow the pinned prefix: {list(m)}"

    # a codex row carrying an effort is INHERITED by a resume that passes no flag (RSM-01 shape)
    from cct import mapping as mapping_mod

    mapping_mod.set_fields(iso.cfg, name, effort="xhigh")
    assert iso.read_mapping(name).get("effort") == "xhigh"
    again = mapping_mod.upsert(
        iso.cfg, name, cwd=iso.agent_root, engine="dummy", resume_status="resumed"
    )
    assert again.get("effort") == "xhigh", "a resume passing no --effort lost the stored value"


def test_spn_21_effort_reaches_the_mapping_through_the_ladder(iso, monkeypatch):
    """SPN-21 [U] a spawn WITH --effort records it: cli ladder -> argv -> mapping row.

    IN-PROCESS ON PURPOSE, and the first version of this case was wrong for an instructive
    reason. codex is the only engine with a reasoning-effort concept and cannot be launched
    here, while `dummy` must REFUSE by the same rule this unit implements -- so the capability is
    granted to dummy for this case via `dataclasses.replace` on a FROZEN Engine. That override
    lives in THIS process, and my first attempt spawned `cct` as a SUBPROCESS, which has its own
    ENGINES dict and refused exactly as it should. monkeypatch does not cross a process boundary.

    WHAT IT COVERS THAT THE OTHERS CANNOT: the lifecycle ladder's TRUTHY arm. SPN-19 exercises
    parsing and argv building; SPN-20 spawns with no flag, so `sa.effort or (prev...)` only ever
    took its empty path. A flag that parses, validates and builds argv correctly and then never
    reaches the row would pass both.
    """
    import dataclasses
    import types

    from cct import engines as engines_mod
    from cct import lifecycle as lifecycle_mod
    from cct.resolve import Resolution, SpawnArgs

    monkeypatch.setitem(
        engines_mod.ENGINES,
        "dummy",
        dataclasses.replace(engines_mod.ENGINES["dummy"], supports_effort=True),
    )

    class _T:
        # the launch happened: the stub records the name so the post-launch confirm
        # (P0 revive check) reads a LIVE session, exactly what a real tmux would answer
        def __init__(self):
            self.live = set()

        def new_session_detached(self, name, cwd, cmd, env_pass=None):
            self.live.add(name)

        def set_options(self, *a):
            pass

        def run(self, *a):
            return types.SimpleNamespace(returncode=1, stderr="no server running")

    _tmux = _T()

    class _W:
        tmux = _tmux

        def has_live(self, name):
            return name in _tmux.live

        def mapping(self, name):
            return None

        # NO cwd(): `create_session` never calls it -- zero `.cwd()` calls anywhere in
        # lifecycle.py, verified by AST. Mirroring the real World's protocol (resolve.py) felt
        # right and left an unreachable line, which is the SECOND time in two units that a fake
        # grew a method the path under test never reaches (the SND-25 fake's `blind` flag and
        # has_human_client were the first). Removing beats contriving a call.

    monkeypatch.setattr(lifecycle_mod, "_spawn_detached", lambda *a, **k: None)
    name = iso.name("spn21")
    m = lifecycle_mod.create_session(
        iso.cfg,
        _W(),
        Resolution(name=name, mode="fresh", cwd=iso.agent_root),
        SpawnArgs(engine="dummy", effort="xhigh"),
    )
    assert m.get("effort") == "xhigh", m
    assert list(m).index("effort") >= 10, list(m)


def test_spn_21_mcp_opt_in_hands_the_claude_session_cct_tools_and_replays_on_resume(iso):
    """#101 Unit B: `--mcp` = `--mcp-config <cct_dir>/mcp/cct.json` on the NEW session only; the
    file is cct's (no human config written); the opt-in rides the mapping and replays on resume;
    a non-claude engine refuses it instead of dropping it."""
    import json

    from cct import mcp as mcp_mod
    from cct.errors import EXIT_USAGE

    cfg_path = os.path.join(iso.cct_dir, "mcp", "cct.json")
    plain, tooled = iso.name("plain"), iso.name("tooled")
    spawn(iso, plain)
    u_plain = iso.read_mapping(plain)["uuid"]
    argv = wait_for(lambda: iso.launch_or_none(u_plain), desc="plain launch")["argv"]
    assert "--mcp-config" not in argv and "mcp" not in iso.read_mapping(plain)
    assert not os.path.exists(cfg_path)  # nothing is written until someone opts in
    spawn(iso, tooled, "--mcp")
    m = iso.read_mapping(tooled)
    assert m["mcp"] is True and m["uuid"]
    argv = wait_for(lambda: iso.launch_or_none(m["uuid"]), desc="tooled launch")["argv"]
    assert argv[argv.index("--mcp-config") + 1] == cfg_path
    assert json.load(open(cfg_path)) == {
        "mcpServers": {"cct": {"type": "stdio", "command": CCT_BIN, "args": ["mcp"]}}
    }
    assert os.listdir(os.path.join(iso.cct_dir, "mcp")) == ["cct.json"]
    # idempotent: a second ensure does not rewrite an identical file
    mt = os.path.getmtime(cfg_path)
    assert mcp_mod.ensure_config(iso.cfg) == cfg_path and os.path.getmtime(cfg_path) == mt
    # the mapping mirrors through the v2 record (a rider), so a listing read sees it too
    assert iso.run("ls", "--json", check=0).returncode == 0
    # RESUME replays the opt-in with no flag: kill the host, `cct <name>` again
    iso.tmux("kill-session", "-t", "=" + tooled)
    spawn(iso, tooled)
    launch = wait_for(
        lambda: (
            (iso.launch_or_none(m["uuid"]) or {}).get("resumed") and iso.dummy_launch(m["uuid"])
        ),
        desc="mcp resume",
    )
    assert launch["argv"][launch["argv"].index("--mcp-config") + 1] == cfg_path
    assert iso.read_mapping(tooled)["mcp"] is True
    # an engine with no way to take the server: refused (nothing written, no session), named fix
    nope = iso.name("agy-mcp")
    r = iso.run(nope, "--detach", "--engine", "agy", "--mcp", check=None)
    assert r.returncode == EXIT_USAGE and "claude and codex engines only" in r.stderr
    assert "cct mcp install" in r.stderr
    assert not os.path.exists(iso.mapping_path(nope)) and nope not in iso.live_sessions()


def test_spn_30_pty_opt_in_wraps_the_launch_in_the_face_and_replays_on_resume(iso):
    """SPN-30 [I] (#112 PR-2) `--pty`: the pane runs the FACE (`cct pty-host --ident <ident>
    --launch <token> -- <engine argv>`), the engine's own argv is unchanged, the holder's record
    names a live engine, the face answers from inside the pane; the mapping records `pty: true`
    and a resume with no flag replays the wrap (a NEW token); under an off host default a
    plain spawn records false without a wrap or `pty/` dir; a FRESH spawn over the mapping
    without the flag (`--new` over a broken record) records false and launches bare."""
    from cct import mapping, ptyhost

    plain, penned = iso.name("plain"), iso.name("penned")
    spawn(iso, plain)
    m0 = iso.read_mapping(plain)
    wait_for(lambda: iso.launch_or_none(m0["uuid"]), desc="plain launch")
    assert m0["pty"] is False and not os.path.exists(iso.cfg.pty_dir)
    cmd = iso.tmux("display-message", "-p", "-t", f"={plain}:", "#{pane_start_command}").stdout
    assert "pty-host" not in cmd

    spawn(iso, penned, "--pty")
    m = iso.read_mapping(penned)
    assert m["pty"] is True and m["uuid"]
    ident = mapping.session_ident(m, penned)
    launch = wait_for(lambda: iso.launch_or_none(m["uuid"]), desc="penned launch")
    assert "pty-host" not in launch["argv"]  # the ENGINE sees its own argv: the wrap is the pane's
    rec = wait_for(
        lambda: (r := ptyhost.read_record(iso.cfg, ident)) and r.get("state") == "attached" and r,
        desc="pen record",
    )
    argv = rec["engine_argv"]
    assert argv[0] == DUMMY and argv[argv.index("--session-id") + 1] == m["uuid"]
    token1, engine1 = rec["launch"], rec["engine_pid"]
    assert ptyhost.engine_pid(iso.cfg, ident) == engine1
    cmd = iso.tmux("display-message", "-p", "-t", f"={penned}:", "#{pane_start_command}").stdout
    assert f"--ident {ident} --launch {token1} --" in cmd and "pty-host" in cmd
    # the face answers from INSIDE the pane: socket_for verifies uid, ident and pid ∈ pane tree
    sock = wait_for(
        lambda: ptyhost.socket_for(iso.cfg, World(iso.cfg), penned, ident), desc="verified sock"
    )
    assert ptyhost.hello(sock)["engine_pid"] == engine1

    # RESUME replays the rider with no flag: kill the host, `cct <name>` again -> wrapped, new token
    iso.tmux("kill-session", "-t", "=" + penned)
    wait_for(
        lambda: penned not in iso.live_sessions() and ptyhost.engine_pid(iso.cfg, ident) is None,
        desc="pair down",
    )
    spawn(iso, penned)
    wait_for(
        lambda: (ln := iso.launch_or_none(m["uuid"])) and ln.get("resumed") and ln,
        desc="pty resume",
    )
    rec2 = wait_for(
        lambda: (
            (r := ptyhost.read_record(iso.cfg, ident))
            and r.get("state") == "attached"
            and r["engine_pid"] != engine1
            and r
        ),
        desc="resumed pen",
    )
    assert rec2["launch"] != token1 and "--resume" in rec2["engine_argv"]
    assert iso.read_mapping(penned)["pty"] is True

    # a FRESH spawn over the mapping with the host default off records false. The sanctioned
    # fresh-over-existing path is `--new` over a BROKEN record (#44 rot: transcript gone); measured
    # on the way here: `--new` on a HEALTHY dormant mapping resumes, and a broken one without --new
    # is refused rc 3 naming --new as the fix (the control).
    iso.tmux("kill-session", "-t", "=" + penned)
    wait_for(
        lambda: penned not in iso.live_sessions() and ptyhost.engine_pid(iso.cfg, ident) is None,
        desc="pair down again",
    )
    os.unlink(iso.transcript_path(iso.agent_root, m["uuid"]))
    r = spawn(iso, penned, check=None)
    assert r.returncode == 3 and f"cct {penned} --new" in r.stderr
    assert iso.read_mapping(penned)["pty"] is True  # a refusal changes nothing
    spawn(iso, penned, "--new")
    m3 = iso.read_mapping(penned)
    assert m3["pty"] is False and m3["uuid"] and m3["uuid"] != m["uuid"]
    launch = wait_for(lambda: iso.launch_or_none(m3["uuid"]), desc="fresh launch")
    assert not launch["resumed"] and "pty-host" not in launch["argv"]
    cmd = iso.tmux("display-message", "-p", "-t", f"={penned}:", "#{pane_start_command}").stdout
    assert "pty-host" not in cmd
    assert ptyhost.read_record(iso.cfg, mapping.session_ident(m3, penned)) is None


def test_spn_31_a_resume_waits_for_the_old_pty_engine_and_warns_at_the_bound(
    iso, monkeypatch, capsys
):
    """SPN-31 [U] (#112 PR-2) `cct <name>` seconds after a kill of a `--pty` session: the resume
    waits for the previous launch's recorded engine (the holder unlinks its record LAST, after
    the engine is dead) before the new face launches, keyed by the session's stable ident; at
    the bound it WARNs and resumes ANYWAY rather than refusing; a non-pty resume never waits."""
    from cct import lifecycle as lifecycle_mod
    from cct import mapping
    from cct.resolve import Resolution, SpawnArgs

    launched: list[str] = []
    waited: list[str] = []

    class _T:
        def __init__(self):
            self.live = False

        def new_session_detached(self, name, cwd, cmd, env_pass=None):
            launched.append(cmd)
            self.live = True  # the post-launch confirm reads a live session (P0 revive check)

        def set_options(self, *a):
            pass

        # NO run(): a RESUME never walks the spawner-fleet ladder (that is the fresh path), so
        # `list-panes` is never asked for -- the SPN-21 lesson, a fake must not grow a method
        # the path under test cannot reach.

    prev = {"uuid": "u-spn31", "engine": "dummy", "pty": True, "cwd": iso.agent_root}
    # a session that HAS run: its transcript exists, so this is a real resume (a transcript-less
    # uuid is a never-started agent, which now starts fresh instead; see test_neverstarted.py)
    jf = iso.transcript_path(iso.agent_root, "u-spn31")
    os.makedirs(os.path.dirname(jf), exist_ok=True)
    open(jf, "w").close()

    _tmux = _T()

    class _W:
        tmux = _tmux
        cfg = iso.cfg

        def live_names(self):
            return []

        def has_live(self, name):
            return _tmux.live

        def mapping(self, name):
            return prev

    def still_recorded(cfg, ident, timeout=10.0):
        waited.append(ident)
        return False  # the bound: the old engine is STILL recorded live when the wait gives up

    monkeypatch.setattr(lifecycle_mod, "_spawn_detached", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle_mod, "_wait_pty_engine_gone", still_recorded)
    name = iso.name("spn31")
    res = Resolution(name=name, mode="resume", uuid="u-spn31", cwd=iso.agent_root)
    m = lifecycle_mod.create_session(iso.cfg, _W(), res, SpawnArgs())
    err = capsys.readouterr().err
    assert m["pty"] is True and waited == [mapping.session_ident(m, name)]
    assert f"the previous pty-host engine of '{name}' is still exiting; resuming anyway" in err
    assert len(launched) == 1 and f"pty-host --ident {waited[0]} --launch " in launched[0]
    assert "--resume" in launched[0] and "u-spn31" in launched[0]  # resumed, not refused
    # control: a resume of a session that never opted in reads no pen and launches bare
    prev.pop("pty")
    waited.clear()
    launched.clear()
    _tmux.live = False  # the old pane is gone before the second launch, as a kill would leave it
    m2 = lifecycle_mod.create_session(iso.cfg, _W(), res, SpawnArgs())
    assert m2["pty"] is False and waited == [] and "pty-host" not in launched[0]
    assert "still exiting" not in capsys.readouterr().err


def test_spn_21b_mcp_is_on_by_default_for_fresh_claude_spawns_only(iso):
    """cct-5: with CCT_MCP_DEFAULT=on a FRESH claude spawn gets `--mcp-config` and records it; a
    session recorded without the opt-in keeps launching bare on resume; =off restores the old
    behaviour; a bad value is refused."""
    import json

    from cct.config import Config
    from cct.errors import CctError

    on = {"CCT_MCP_DEFAULT": "on"}
    cfg_path = os.path.join(iso.cct_dir, "mcp", "cct.json")
    fresh, old = iso.name("dflt"), iso.name("olddflt")
    spawn(iso, old)  # recorded WITHOUT the opt-in (harness default is off)
    spawn(iso, fresh, env=on)
    m = iso.read_mapping(fresh)
    assert m["mcp"] is True
    argv = wait_for(lambda: iso.launch_or_none(m["uuid"]), desc="default launch")["argv"]
    assert argv[argv.index("--mcp-config") + 1] == cfg_path
    assert json.load(open(cfg_path))["mcpServers"]["cct"]["args"] == ["mcp"]
    uuid_old = iso.read_mapping(old)["uuid"]
    iso.tmux("kill-session", "-t", "=" + old)
    spawn(iso, old, env=on)  # a RESUME: the default must not retrofit the old session
    wait_for(lambda: (iso.launch_or_none(uuid_old) or {}).get("resumed"), desc="old resume")
    assert "--mcp-config" not in iso.dummy_launch(uuid_old)["argv"]
    assert "mcp" not in iso.read_mapping(old)
    assert Config.from_env({**iso.env, "CCT_MCP_DEFAULT": "off"}).mcp_default is False
    with pytest.raises(CctError, match="CCT_MCP_DEFAULT"):
        Config.from_env({**iso.env, "CCT_MCP_DEFAULT": "maybe"})


def test_spn_21c_opencode_gets_its_mcp_config_through_the_environment(iso, monkeypatch):
    """cct-5: opencode has no `--mcp-config`; a fresh spawn rides OPENCODE_CONFIG -> a cct-owned
    file (default-on and explicit --mcp alike), and the argv is untouched."""
    import json

    from cct import lifecycle
    from cct.config import Config
    from cct.resolve import Resolution, SpawnArgs, World

    kd = iso.cfg.key_dir
    os.makedirs(kd, exist_ok=True)
    with open(os.path.join(kd, iso.name("ocm") + ".key"), "w") as fh:
        fh.write("sk-or-v1-OCM")
    seen: list[dict] = []
    real = lifecycle._with_clip_shim
    monkeypatch.setattr(
        lifecycle, "_with_clip_shim", lambda cfg, env: (seen.append(dict(env)), real(cfg, env))[1]
    )
    name = iso.name("ocm-dev")
    res = Resolution(name=name, mode="fresh", cwd=iso.repo("ocm"), explicit_project=iso.name("ocm"))
    cfg = Config.from_env({**iso.env, "CCT_MCP_DEFAULT": "on", "CCT_ENGINE_CMD_OPENCODE": DUMMY})
    lifecycle.create_session(
        cfg, World(cfg), res, SpawnArgs(detach=True, engine="opencode", fleet=iso.name("ocm"))
    )
    path = os.path.join(iso.cct_dir, "mcp", "opencode.json")
    assert seen[-1]["OPENCODE_CONFIG"] == path
    entry = json.load(open(path))["mcp"]["cct"]
    assert entry["type"] == "local" and entry["command"][1:] == ["mcp"] and entry["enabled"]
    assert iso.read_mapping(name)["mcp"] is True


def test_spn_set_options_is_one_tmux_call_and_a_semicolon_value_goes_one_by_one(iso, monkeypatch):
    # HERDR-SPEED: a spawn used to fork+exec tmux once per pill/option (4x on the path to ready).
    name = iso.name("opts")
    iso.raw_session(name)
    from cct.resolve import World

    tmux = World(iso.cfg).tmux
    calls = []
    real = tmux.run
    monkeypatch.setattr(tmux, "run", lambda *a, **k: (calls.append(a), real(*a, **k))[1])
    tmux.set_options(name, [("window-size", "latest"), ("mouse", "on"), ("@fleet", "f1")])
    assert len(calls) == 1 and calls[0].count(";") == 2  # one process, three set-option
    assert _show_opt(iso, name, "mouse") == "on" and _show_opt(iso, name, "@fleet") == "f1"
    calls.clear()
    tmux.set_options(name, [("@acct", "odd;"), ("mouse", "off")])  # ';' would split a command
    assert len(calls) == 1  # still one process: the value's own ';' is escaped (test_tmuxsafe)
    assert _show_opt(iso, name, "mouse") == "off" and _show_opt(iso, name, "@acct") == "odd;"
    tmux.set_options(name, [])
    assert len(calls) == 1


def test_spn_a_spawn_sets_its_session_options_in_one_tmux_process(iso, tmp_path):
    # HERDR-SPEED pin: window-size, mouse and the pills ride ONE `set-option ; set-option` call.
    import shutil

    log = tmp_path / "tmux.log"
    shim = tmp_path / "bin" / "tmux"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\necho "$*" >> {log}\nexec {shutil.which("tmux")} "$@"\n')
    shim.chmod(0o755)
    name = iso.name("onecall")
    r = iso.run(
        name,
        "--detach",
        "--new",
        "--fleet",
        "pinfleet",
        env={"PATH": f"{shim.parent}:{iso.env['PATH']}"},
    )
    assert r.returncode == 0, r.stderr
    # the global window-title and server hyperlinks calls are separate, not session options
    sets = [
        ln
        for ln in log.read_text().splitlines()
        if "set-option" in ln and "set-titles" not in ln and "terminal-features" not in ln
    ]
    assert len(sets) == 1, sets
    for opt in ("window-size latest", "mouse on", "@fleet pinfleet"):
        assert opt in sets[0]
    assert _show_opt(iso, name, "mouse") == "on" and _show_opt(iso, name, "@fleet") == "pinfleet"
