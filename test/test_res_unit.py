"""RES section, [U] tier — resolver as pure logic (TEST_SPEC §1)."""

import pytest
from conftest import PREFIX, FakeWorld

from cct import names
from cct.config import VALID_ROLES
from cct.errors import CctError
from cct.resolve import SpawnArgs, resolve


def rr(iso, arg_list=(), at=None, live=(), titles=None, **sa_kw):
    cfg = iso.cfg
    world = FakeWorld(cfg, cwd=at, live=live, titles=titles)
    return resolve(cfg, world, SpawnArgs(positionals=list(arg_list), **sa_kw))


def _name_refusal(name: str) -> str:
    """The message of the one check in names.validate_name that must refuse `name`."""
    if not name:
        return "empty session name"
    if ":" in name:
        return "reserved for remote addressing"
    return "session name too long" if len(name) > 64 else "invalid session name"


class TestRoleResolution:
    # #50-B D2: role-word single-arg preemption is DELETED. A bare role word
    # REFUSES (exit 2) with the two-arg hint; synthesis survives only in
    # zero-arg / two-arg / `cct up`.
    def test_res_01_role_word_single_arg_refuses_with_hint(self, iso):
        repo = iso.repo("myapp")
        with pytest.raises(CctError) as e:
            rr(iso, ["dev"], at=repo)
        assert e.value.exit_code == 2
        assert "role word" in str(e.value) and "cct <project> dev" in str(e.value)

    def test_res_02_all_seven_roles_refuse_non_role_creates_verbatim(self, iso):
        repo = iso.repo("myapp")
        assert len(VALID_ROLES) == 7
        for role in VALID_ROLES:
            with pytest.raises(CctError) as e:
                rr(iso, [role], at=repo)
            assert e.value.exit_code == 2, role
        # 'reviewer' is NOT a role word: D2 creates it VERBATIM (no -dev synthesis)
        r = rr(iso, ["reviewer"], at=repo)
        assert r.name == "reviewer" and r.mode == "fresh"

    def test_res_03_zero_arg_synthesis_stays_pwd_dependent(self, iso):
        # the pwd-dependence contract MOVED to the zero-arg form (D2: the only
        # single-token spelling that still synthesizes <cwd-project>-dev)
        ra = rr(iso, [], at=iso.repo("aaa"))
        rb = rr(iso, [], at=iso.repo("bbb"))
        assert ra.name != rb.name
        assert ra.name.endswith("aaa-dev") and rb.name.endswith("bbb-dev")

    def test_res_04_live_dev_session_attaches_preemption_dead(self, iso):
        # a LIVE session literally named 'dev' is REACHABLE again: live wins
        # (tmux authoritative, D6.9) — the old preemption made it unreachable.
        repo = iso.repo("myapp")
        r = rr(iso, ["dev"], at=repo, live={"dev"})
        assert r.name == "dev" and r.mode == "attach"


class TestFreshNameRules:
    # #50-B D2: single-arg creates VERBATIM — the <X>-dev synthesis rules
    # (old 4a/4c) are DEAD. The my-app multi-hyphen trap dies here.
    def test_res_10_repo_name_creates_verbatim_with_hint(self, iso):
        repo_name = iso.name("my-app")
        iso.repo("my-app")
        r = rr(iso, [repo_name])
        assert r.name == repo_name and r.mode == "fresh"  # VERBATIM, not -dev
        assert any("did you mean" in n.lower() for n in r.notes)  # hint, not block
        assert r.cwd == iso.agent_root  # CWD rule unchanged

    def test_res_11_bare_and_hyphenated_new_names_verbatim(self, iso):
        r = rr(iso, ["gadget"])
        assert r.name == "gadget" and r.cwd == iso.agent_root  # no -dev synthesis
        r = rr(iso, ["acme-web"])
        assert r.name == "acme-web" and r.cwd == iso.agent_root

    def test_res_12_cwd_rule_every_fresh_branch_lands_on_cct_root(self, iso):
        repo = iso.repo("myapp")
        cases = [
            rr(iso, [], at=repo),  # zero-arg synthesis
            rr(iso, [iso.name("myapp")]),  # repo name -> verbatim (hint only)
            rr(iso, ["acme-web"]),  # hyphenated verbatim
            rr(iso, ["gadget"]),  # bare word verbatim
        ]
        for r in cases:
            assert r.mode == "fresh"
            assert r.cwd == iso.agent_root, r

    def test_res_13_project_and_cwd_flags_validated(self, iso):
        repo_name = iso.name("myapp")
        repo = iso.repo("myapp")
        r = rr(iso, ["gadget"], project=repo_name)
        assert r.cwd == repo
        with pytest.raises(CctError) as e:
            rr(iso, ["gadget"], project=iso.name("nope"))
        assert e.value.exit_code != 0
        r = rr(iso, ["gadget"], cwd=repo)
        assert r.cwd == repo
        with pytest.raises(CctError, match="--cwd must be an absolute path"):
            rr(iso, ["gadget"], cwd="relative/path")
        with pytest.raises(CctError, match="-missing' does not exist"):
            rr(iso, ["gadget"], cwd=repo + "-missing")

    def test_res_14_prefix_dir_inference_is_dead(self, iso):
        iso.repo("a")  # repo 'a' exists
        newname = iso.name("a") + "-b"  # new 'a-b'
        r = rr(iso, [newname])
        assert r.name == newname
        assert r.cwd == iso.agent_root  # NOT ~/Agent/a — tracker-faq corner dead

    def test_res_15_two_arg_form_is_explicit_project(self, iso):
        repo_name = iso.name("myapp")
        repo = iso.repo("myapp")
        r = rr(iso, [repo_name, "dev"])
        assert r.name == repo_name + "-dev"
        assert r.cwd == repo  # architect rec, pending USER veto


class TestTypoGuard:
    def test_res_16_distance_1_and_2_refuse_distance_3_spawns(self, iso):
        iso.write_mapping(iso.name("myapp-dev"))
        with pytest.raises(CctError) as e:
            rr(iso, [iso.name("myapp-dev2")])  # d=1
        assert "Did you mean" in str(e.value)
        assert iso.name("myapp-dev") in str(e.value)
        with pytest.raises(CctError, match=rf"Did you mean:\s+cct {iso.name('myapp-dev')}\b"):
            rr(iso, [iso.name("myapp-devab")])  # d=2
        r = rr(iso, [iso.name("myapp-devabc")])  # d=3 -> spawns
        assert r.mode == "fresh"

    def test_res_17_deliberate_sibling_blocked_new_overrides(self, iso):
        iso.write_mapping(iso.name("x-manager"))
        with pytest.raises(CctError, match=rf"Did you mean:\s+cct {iso.name('x-manager')}\b"):
            rr(iso, [iso.name("x-manager2")])
        r = rr(iso, [iso.name("x-manager2")], force_new=True)
        assert r.mode == "fresh" and r.name == iso.name("x-manager2")

    def test_res_18_candidates_from_live_mappings_registry(self, iso):
        from cct import registry

        # live tmux
        with pytest.raises(CctError, match=rf"Did you mean:\s+cct {iso.name('livename')}\b"):
            rr(iso, [iso.name("livename2")], live={iso.name("livename")})
        # mapping file
        iso.write_mapping(iso.name("mapname"))
        with pytest.raises(CctError, match=rf"Did you mean:\s+cct {iso.name('mapname')}\b"):
            rr(iso, [iso.name("mapname2")])
        # registry entry
        registry.upsert(iso.cfg, iso.name("repo1"), iso.name("regname"), fleet=iso.name("repo1"))
        with pytest.raises(CctError, match=rf"Did you mean:\s+cct {iso.name('regname')}\b"):
            rr(iso, [iso.name("regname2")])


class TestFlagSafety:
    def test_res_19_help_version_never_reach_resolver(self, iso):
        import os

        for flag in ("--help", "-h", "--version", "-V"):
            r = iso.run(flag, check=0)
            assert r.stdout.strip()
        assert not os.path.isdir(os.path.join(iso.cct_dir, "sessions"))
        assert iso.live_sessions() == []

    def test_res_20_unknown_flag_errors_no_spawn(self, iso):
        import os

        r = iso.run("--frobnicate")
        assert r.returncode == 1
        assert "unknown flag" in r.stderr
        assert not os.path.isdir(os.path.join(iso.cct_dir, "sessions"))
        assert iso.live_sessions() == []

    def test_res_24_id_forces_uuid(self, iso):
        name = iso.name("forced")
        iso.write_mapping(name, uuid="11111111-1111-4111-8111-111111111111")
        forced = "22222222-2222-4222-8222-222222222222"
        r = rr(iso, [name], id_uuid=forced)
        assert r.mode == "resume" and r.uuid == forced

    def test_res_25_id_malformed_uuid_refused(self, iso):
        with pytest.raises(CctError, match="is not a valid uuid"):
            rr(iso, [iso.name("x")], id_uuid="not-a-uuid")


class TestNameHygiene:
    def test_res_21_colon_word_rejected_as_local_name(self, iso):
        with pytest.raises(CctError) as e:
            rr(iso, ["somehost:agent"])
        assert "remote" in str(e.value)

    def test_res_22_slugging(self, iso):
        assert names.slug("MyApp Dev") == "myapp-dev"
        r1 = rr(iso, ["Acme-Web"])
        r2 = rr(iso, ["acme-web"])
        assert r1.name == r2.name == "acme-web"

    def test_res_23_strict_allowlist(self, iso):
        # architect ruling: ^[a-z0-9][a-z0-9-]*$, <=64, no trailing/double hyphen
        hostile = [
            "",
            ".",
            "..",
            "a/b",
            "a:b",
            "-leading",
            "x" * 65,
            "bad\nname",
            "bad\x01name",  # control chars
            "a\u200bb",
            "a\u200eb",
            "a\ufeffb",  # zero-width / Cf spoofing
            "$(reboot)",
            "`id`",
            "a;b",
            "a|b",
            "a&b",  # shell metachars
            "a b",
            "a\tb",  # whitespace (post-slug)
            "my.app",
            "my_app",  # dots/underscores out
            "a--b",
            "trailing-",
            "A",
            "Név",  # case/unicode/double/trailing
        ]
        for h in hostile:
            with pytest.raises(CctError, match=_name_refusal(h)):
                names.validate_name(h)
        for ok in ("x" * 64, "a1-b2-c3", "0name", "a"):
            assert names.validate_name(ok) == ok
        for h in [".", "a/b", "-leading", "x" * 65, "a--b", "my.app"]:
            with pytest.raises(CctError, match=_name_refusal(h)):
                rr(iso, [h])


def test_prefix_sanity():
    # the reserved namespace itself must be resolver-safe
    assert PREFIX.startswith("cctt") and PREFIX.endswith("-")


def test_res_27b_new_overrides_broken_record(iso):
    # --new is the SANCTIONED override over a BROKEN record (D2 fork guard):
    # single-arg arm...
    name = iso.name("brokeme")
    iso.write_mapping(name, uuid="")  # 35-class debris
    with pytest.raises(CctError) as e:
        rr(iso, [name])
    assert "BROKEN" in str(e.value)
    r = rr(iso, [name], force_new=True)
    assert r.mode == "fresh" and r.name == name
    # ...and the synthesized (two-arg) arm through _mode_for
    proj = iso.name("mfb")
    iso.repo("mfb")
    iso.write_mapping(proj + "-dev", uuid="")
    with pytest.raises(CctError, match="records NO conversation id"):
        rr(iso, [proj, "dev"])
    r = rr(iso, [proj, "dev"], force_new=True)
    assert r.mode == "fresh" and r.name == proj + "-dev"


def test_res_07b_title_recovery_on_synthesized_name(iso):
    # a SYNTHESIZED name (two-arg) with no record still recovers via the
    # unique-title scan (RES-07 class survives D2 in _mode_for too)
    proj = iso.name("ttl")
    iso.repo("ttl")
    resolved = proj + "-dev"
    titles = {resolved: [(0, "U-TITLE-1", iso.agent_root, "/x/y.jsonl")]}
    r = rr(iso, [proj, "dev"], titles=titles)
    assert r.mode == "resume" and r.uuid == "U-TITLE-1"


def test_res_06b_complete_the_spawn_scope(iso):
    # #50-B.1 ruling: "a record whose engine conversation never materialized
    # is COMPLETED, not refused; completion is loud." Scope is SURGICAL —
    # every rot-shaped state keeps the explicit rc-3 refusal.
    import time as time_mod

    now = int(time_mod.time())
    # never-booted signature (young + resume_status none + no transcript)
    # -> COMPLETE: fresh mode pinned to the SAME engine uuid, loud note
    name = iso.name("halfborn")
    iso.write_mapping(name, uuid="U-NEVER", started_at=now)
    r = rr(iso, [name])
    assert r.mode == "fresh" and r.uuid == "U-NEVER"
    assert any("recovering" in n and "same identity" in n for n in r.notes)
    # aged record -> rot, refuse
    old = iso.name("agedrot")
    iso.write_mapping(old, uuid="U-OLD", started_at=now - 7200)
    with pytest.raises(CctError) as e:
        rr(iso, [old])
    assert "BROKEN" in str(e.value)
    # a record that RESUMED once (conversation existed) -> refuse
    lived = iso.name("oncelived")
    iso.write_mapping(lived, uuid="U-RES", resume_status="resumed", started_at=now)
    with pytest.raises(CctError, match=r"transcript \(U-RES\) is missing"):
        rr(iso, [lived])
    # garbled started_at -> refuse (never a rot loophole)
    g = iso.name("garbled")
    iso.write_mapping(g, uuid="U-G", started_at="soon")
    with pytest.raises(CctError, match=r"transcript \(U-G\) is missing"):
        rr(iso, [g])
    # future-dated started_at (clock skew) -> refuse
    f = iso.name("skewed")
    iso.write_mapping(f, uuid="U-F", started_at=now + 9999)
    with pytest.raises(CctError, match=r"transcript \(U-F\) is missing"):
        rr(iso, [f])
