"""RNI section — rename integrity (TEST_SPEC §37).

The worst bug class of the week, and the one that cost USER visible history.
`cct rename` moved tmux + mapping + registry and then TYPED `/rename` into the
pane WITHOUT ever checking it landed. When the inject was swallowed — busy pane,
queued-message race, a respawn restoring the old title — the transcript's
customTitle kept the OLD name. MON-08 read that title, decided the MAPPING had
drifted, and renamed every surface BACK. `cct <newname>` then matched nothing
and verbatim-created a blank session under the name, which is what USER attached
to when he found cloudco-config-deslop's chat "gone" (2026-08-19/20; three more
sessions needed /rename injected by hand and their customTitle checked).

Three arms, one per link in that chain:
  R1 rename PROVES the title landed (transcript-verified, one retry, else rc 3);
  R2 the healer never reverts a cct rename — it re-issues the /rename;
  R3 resolution refuses to verbatim-create over a name a record answers to.

FIX-REVERT (run, not assumed) per arm, and one integration case replaying the
whole chain end-to-end — see test/TRACEABILITY.md §37 for the measured results.
"""

import json
import os
import time

import pytest
from conftest import FakeWorld

from cct import mapping as mapping_mod
from cct import monitor, rename, resolve
from cct.errors import CctError
from cct.resolve import SpawnArgs

# ── unit tier: a pane that records what was typed into it ──────────────────


class _PaneTmux:
    """Records injections; serves a scripted pane text (idle unless told otherwise)."""

    def __init__(self, pane="❯ ", live=()):
        self.pane = pane
        self.typed = []
        self.enters = 0
        self.live = set(live)

    def run(self, *args, check=False):
        """No tmux server here — SND-ATTR-FALLBACK's ancestry walk reads the pane table
        through world.tmux, and a stub that records injections has no server to offer."""
        import subprocess as _sp

        return _sp.CompletedProcess(args, 1, stdout="", stderr="no server running on /dev/null\n")

    def capture_pane(self, _name):
        return self.pane

    def send_literal(self, name, text):
        self.typed.append((name, text))

    def send_enter(self, _name):
        self.enters += 1

    def rename_session(self, old, new):
        self.live.discard(old)
        self.live.add(new)
        return True

    def set_session_env(self, name, key, value):
        """SND-ORIGIN: rename moves CCT_SEND_ORIGIN in the same step as the tmux rename.

        RECORDED, not degraded. The CODEX-ID unit guarded its new world.tmux call because capture
        there is an OPTIMISATION — "we could not look" is a valid answer. This write is CORRECTNESS:
        the variable is rung 1 of the sender ladder, so skipping it leaves a session attributing to
        a name that no longer exists. Swallowing an AttributeError here would restore exactly the
        bug the call exists to prevent, so the double grows the method instead and the rename fails
        loudly on any double that cannot do it.
        """
        self.session_env = getattr(self, "session_env", {})
        self.session_env[(name, key)] = value


def _world(iso, *, pane="❯ ", live=()):
    w = FakeWorld(iso.cfg, live=live)
    w.tmux = _PaneTmux(pane=pane, live=live)
    return w


def _titled(iso, name, title, *, when=None):
    """A mapping + a transcript whose newest customTitle is `title`."""
    uuid, jf = iso.seed_transcript(iso.agent_root, title=title)
    iso.write_mapping(name, uuid=uuid, **({} if when is None else {"started_at": when}))
    return uuid, jf


def _retitle(iso, jf, title):
    with open(jf, "a") as fh:
        fh.write(json.dumps({"type": "custom-title", "customTitle": title}) + "\n")


# ── RNI-01 [U] — the verification itself ──────────────────────────────────
def test_rni_01_unlanded_title_raises_naming_the_risk(iso):
    # THE case: the inject is swallowed, so no customTitle record for the new
    # name ever appears -> loud rc-3 failure, never a silent success.
    name = iso.name("r01")
    uuid, _jf = _titled(iso, name, "old-title")
    w = _world(iso)
    cfg = iso.cfg
    object.__setattr__(cfg, "rename_verify_timeout", 0.2)
    with pytest.raises(CctError) as e:
        rename.set_title(cfg, w, name, "claude", uuid=uuid, verify=True, former="old-title")
    assert e.value.exit_code == 3
    msg = str(e.value)
    assert "did NOT land" in msg and "old-title" in msg and "re-issue" in msg
    assert len(w.tmux.typed) == 2  # the attempt AND the one verified-idle retry


def test_rni_01b_landed_title_is_silent_success(iso):
    name = iso.name("r01b")
    uuid, jf = _titled(iso, name, "stale")
    _retitle(iso, jf, name)  # the /rename DID land
    w = _world(iso)
    rename.set_title(iso.cfg, w, name, "claude", uuid=uuid, verify=True)
    assert w.tmux.typed == [(name, f"/rename {name}")] and w.tmux.enters == 1


def test_rni_01c_retry_is_skipped_on_a_busy_pane(iso):
    # NAM-08 holds INSIDE the fix: a pane that went busy between attempt and
    # verify must not be typed into a second time — refuse instead.
    name = iso.name("r01c")
    uuid, _jf = _titled(iso, name, "stale")
    w = _world(iso)
    cfg = iso.cfg
    object.__setattr__(cfg, "rename_verify_timeout", 0.2)
    calls = {"n": 0}
    real = rename._pane_takes_keys

    def busy_after_first(world, eng, nm):
        calls["n"] += 1
        return calls["n"] == 1  # ready for the first inject, busy at retry time

    rename._pane_takes_keys = busy_after_first
    try:
        with pytest.raises(CctError, match="the in-TUI title did NOT land"):
            rename.set_title(cfg, w, name, "claude", uuid=uuid, verify=True)
    finally:
        rename._pane_takes_keys = real
    assert len(w.tmux.typed) == 1  # exactly one inject, no retry into the busy pane


@pytest.mark.parametrize(
    "pane",
    [
        pytest.param("❯ \n· Cooking… (esc to interrupt)", id="cooking"),
        # Renaming a session that has not finished booting is ORDINARY: the keystrokes would land
        # nowhere, so the titler takes it, not a hard failure (no ready marker yet).
        pytest.param("starting up…", id="still-booting"),
    ],
)
def test_rni_01d_cooking_pane_defers_and_never_verifies(iso, pane):
    """A cooking OR still-booting pane defers the rename to the titler and types nothing."""
    name = iso.name("r01d")
    uuid, _jf = _titled(iso, name, "stale")
    w = _world(iso, pane=pane)
    seen = []
    real = rename._defer_rename
    rename._defer_rename = lambda cfg, nm: seen.append(nm)
    try:
        rename.set_title(iso.cfg, w, name, "claude", uuid=uuid, verify=True)
    finally:
        rename._defer_rename = real
    assert seen == [name] and w.tmux.typed == []


def test_rni_01e_engine_without_a_rename_line_is_inert(iso):
    name = iso.name("r01e")
    w = _world(iso)
    rename.set_title(iso.cfg, w, name, "codex", uuid="x", verify=True)
    assert w.tmux.typed == []


def test_rni_01f_no_uuid_means_nothing_to_verify(iso):
    # No conversation id -> no transcript to read back AND nothing MON-08 can
    # act on either (it returns early without a uuid), so fire-and-forget stays.
    name = iso.name("r01f")
    w = _world(iso)
    rename.set_title(iso.cfg, w, name, "claude", uuid="", verify=True)
    assert w.tmux.typed == [(name, f"/rename {name}")]


def test_rni_01g_unverified_mode_does_not_poll(iso):
    name = iso.name("r01g")
    uuid, _jf = _titled(iso, name, "stale")
    w = _world(iso)
    object.__setattr__(iso.cfg, "rename_verify_timeout", 30.0)
    t0 = time.monotonic()
    rename.set_title(iso.cfg, w, name, "claude", uuid=uuid)  # verify=False
    assert time.monotonic() - t0 < 5  # returned immediately, did not wait out the window


def test_rni_01h_title_landed_arms(iso):
    # missing transcript, present-but-wrong title, right title, and the deadline.
    uuid, jf = _titled(iso, iso.name("r01h"), "wrong")
    assert rename._title_landed(iso.cfg, "no-such-uuid", "x", time.monotonic() + 0.2) is False
    assert rename._title_landed(iso.cfg, uuid, "right", time.monotonic() - 1) is False
    _retitle(iso, jf, "right")
    assert rename._title_landed(iso.cfg, uuid, "right", time.monotonic() + 5) is True


# ── RNI-02 [U] — the healer reads rename INTENT ────────────────────────────
def test_rni_02_stale_title_reissues_and_keeps_the_mapping(iso):
    # THE revert that lost the history: mapping is NEW, title still says OLD.
    old, new = iso.name("r02-old"), iso.name("r02-new")
    uuid, _jf = _titled(iso, new, old)
    mapping_mod.set_fields(iso.cfg, new, former_name=old)
    w = _world(iso, live=[new])
    now = time.time()
    monitor.check_title_drift(iso.cfg, w, new, now)  # pass 1: observe
    monitor.check_title_drift(iso.cfg, w, new, now + 30)  # pass 2: act
    assert mapping_mod.exists(iso.cfg, new)  # the mapping is UNTOUCHED...
    assert not mapping_mod.exists(iso.cfg, old)  # ...and no revert happened
    assert w.tmux.typed == [(new, f"/rename {new}")]  # the TITLE got healed instead


def test_rni_02b_a_real_in_tui_rename_still_moves_the_mapping(iso):
    # The OTHER arm must be untouched: a title that is NOT the former name is a
    # genuine bare /rename, and MON-08 still reconciles the mapping to it.
    old, other = iso.name("r02b-old"), iso.name("r02b-other")
    uuid, _jf = _titled(iso, old, other)
    mapping_mod.set_fields(iso.cfg, old, former_name=iso.name("r02b-ancient"))
    w = _world(iso, live=[old])
    now = time.time()
    monitor.check_title_drift(iso.cfg, w, old, now)
    monitor.check_title_drift(iso.cfg, w, old, now + 30)
    assert mapping_mod.exists(iso.cfg, other) and not mapping_mod.exists(iso.cfg, old)


def test_rni_02c_rename_records_the_former_name_on_both_surfaces(iso):
    old, new = iso.name("r02c-old"), iso.name("r02c-new")
    iso.write_mapping(old, uuid="")
    m = mapping_mod.rename_mapping(iso.cfg, old, new)
    assert m["former_name"] == old
    assert list(m)[-1] == "cct_uuid"  # mirror contract: the pointer stays LAST
    assert iso.find_id_record(new)[0]["former_name"] == old
    assert iso.read_mapping(new)["former_name"] == old


def test_rni_02d_former_name_survives_a_respawn(iso):
    # upsert rebuilds the mapping from scratch; rename intent is IDENTITY and
    # must ride through, or a restart blinds the guard exactly when a restored
    # old title needs it.
    old, new = iso.name("r02d-old"), iso.name("r02d-new")
    iso.write_mapping(old, uuid="")
    mapping_mod.rename_mapping(iso.cfg, old, new)
    m = mapping_mod.upsert(iso.cfg, new, cwd=iso.agent_root, uuid="", engine="claude")
    assert m["former_name"] == old


def test_rni_02e_a_never_renamed_mapping_gains_no_field(iso):
    # C2 additive-keys rule: the field appears ONLY where a rename happened.
    name = iso.name("r02e")
    m = mapping_mod.upsert(iso.cfg, name, cwd=iso.agent_root, uuid="", engine="claude")
    assert "former_name" not in m


# ── RNI-03 [U] — the impostor guard ────────────────────────────────────────
def test_rni_03_former_name_refuses_the_verbatim_create(iso):
    old, new = iso.name("r03-old"), iso.name("r03-new")
    iso.write_mapping(new, uuid="", former_name=old)
    w = _world(iso)
    with pytest.raises(CctError) as e:
        resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[old]))
    assert e.value.exit_code == 2
    assert new in str(e.value) and "BLANK" in str(e.value)


def test_rni_03b_new_overrides_the_guard(iso):
    old, new = iso.name("r03b-old"), iso.name("r03b-new")
    iso.write_mapping(new, uuid="", former_name=old)
    w = _world(iso)
    res = resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[old], force_new=True))
    assert res.mode == "fresh" and res.name == old


def test_rni_03c_forced_id_also_bypasses_the_guard(iso):
    old, new = iso.name("r03c-old"), iso.name("r03c-new")
    iso.write_mapping(new, uuid="", former_name=old)
    w = _world(iso)
    res = resolve.resolve(
        iso.cfg, w, SpawnArgs(positionals=[old], id_uuid="11111111-1111-4111-8111-111111111111")
    )
    assert res.mode == "resume"


def test_rni_03d_unrelated_names_still_create(iso):
    # the guard must not become a wall: a mapping with SOME former name does not
    # block every fresh spawn.
    iso.write_mapping(iso.name("r03d-cur"), uuid="", former_name=iso.name("r03d-was"))
    w = _world(iso)
    res = resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[iso.name("r03d-fresh")]))
    assert res.mode == "fresh"


def test_rni_03e_live_titles_refuse_instead_of_forking(iso):
    # A bare in-TUI /rename cct has not reconciled: the transcript titled X
    # belongs to a session that is RUNNING. Resuming it as X forks it.
    live, want = iso.name("r03e-live"), iso.name("r03e-want")
    uuid, jf = iso.seed_transcript(iso.agent_root, title=want)
    iso.write_mapping(live, uuid=uuid)
    w = _world(iso, live=[live])
    w.titles = {want: [(0.0, uuid, iso.agent_root, jf)]}
    with pytest.raises(CctError) as e:
        resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[want]))
    assert e.value.exit_code == 3 and live in str(e.value) and "FORK" in str(e.value)


def test_rni_03f_a_dormant_title_still_resumes(iso):
    # RES-07 must survive: same shape, session NOT live -> title recovery works.
    dorm, want = iso.name("r03f-dorm"), iso.name("r03f-want")
    uuid, jf = iso.seed_transcript(iso.agent_root, title=want)
    iso.write_mapping(dorm, uuid=uuid)
    w = _world(iso)  # nothing live
    w.titles = {want: [(0.0, uuid, iso.agent_root, jf)]}
    res = resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[want]))
    assert res.mode == "resume" and res.uuid == uuid


def test_rni_03g_new_over_a_live_title_starts_empty_and_never_resumes_it(iso):
    live, want = iso.name("r03g-live"), iso.name("r03g-want")
    uuid, jf = iso.seed_transcript(iso.agent_root, title=want)
    iso.write_mapping(live, uuid=uuid)
    w = _world(iso, live=[live])
    w.titles = {want: [(0.0, uuid, iso.agent_root, jf)]}
    res = resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[want], force_new=True))
    assert (res.mode, res.uuid) == ("fresh", "")  # what the refusal promises: a NEW session


def test_rni_03h_the_synthesized_name_path_is_guarded_too(iso):
    # `cct <project> <role>` composes a name; it can land on a former name just
    # as easily as a typed one.
    proj, role = iso.name("r03h"), "dev"
    iso.write_mapping(iso.name("r03h-cur"), uuid="", former_name=f"{proj}-{role}")
    w = _world(iso)
    with pytest.raises(CctError) as e:
        resolve.resolve(iso.cfg, w, SpawnArgs(positionals=[proj, role]))
    assert e.value.exit_code == 2


def test_rni_03j_former_name_scan_arms(iso):
    # The scan is ONE RAW PASS (a per-name dual-read costs ~1s on USER's store —
    # see TRACEABILITY §37 PERF), so both surfaces need their own arm.
    from cct.config import Config

    off = Config.from_env(dict(iso.env, CCT_IDV2="off"))  # legacy: only the mirror carries it
    name = iso.name("r03j")
    iso.write_mapping(name, uuid="", former_name=iso.name("r03j-was"))
    assert resolve._former_name_owner(off, iso.name("r03j-was")) == name
    assert resolve._former_name_owner(off, iso.name("r03j-never")) is None
    # non-.json debris in the mapping dir is skipped, not parsed
    with open(os.path.join(iso.cfg.map_dir, "notes.txt"), "w") as fh:
        fh.write("not a mapping")
    assert resolve._former_name_owner(off, iso.name("r03j-was")) == name
    # no mapping dir at all (a first run) -> no claim, never a traceback
    empty = Config.from_env(dict(iso.env, CCT_DIR=os.path.join(iso.cct_dir, "nope")))
    assert resolve._former_name_owner(empty, iso.name("r03j-was")) is None


def test_rni_03i_live_owner_scan_arms(iso):
    # no live sessions; a live session that does NOT hold the uuid; the owner.
    name = iso.name("r03i")
    iso.write_mapping(name, uuid="held-uuid")
    assert resolve.live_owner_of_uuid(_world(iso), "held-uuid") is None
    assert resolve.live_owner_of_uuid(_world(iso, live=[name]), "other") is None
    assert resolve.live_owner_of_uuid(_world(iso, live=[name]), "held-uuid") == name


def test_cdx_02_an_idle_codex_pane_takes_keys_so_the_titler_can_rename_it(iso):
    """THE SECOND HALF of the codex marker fix, and it was a live bug of its own.

    `_pane_takes_keys` requires the engine's ready_marker in the pane, so with codex's marker set
    to 'Tip:' an IDLE codex pane — which carries no Tip row at all — could never take keys. The
    titler (rename_when_ready) and `cct rename` both gate on that predicate, so codex sessions
    were renameable only while a turn was RUNNING, which is exactly when typing into them is
    least safe. The prompt row is present in both states, which is what makes it the right marker.
    FIX-REVERT: ready_marker back to 'Tip:' -> this idle capture takes no keys -> RED.
    """
    import pathlib

    from cct import engines

    body = pathlib.Path(__file__).parent.joinpath("fixtures/codex-busy-misread.txt").read_text()
    idle = "\n".join(
        ln for ln in body.split("## IDLE")[1].split("\n##")[0].splitlines()[1:] if ln.strip()
    )
    w = _world(iso, pane=idle)
    assert rename._pane_takes_keys(w, engines.ENGINES["codex"], "anything") is True
