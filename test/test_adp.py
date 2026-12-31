"""ADP section — adopt, incl. sessions born OUTSIDE cct (TEST_SPEC §4)."""

import json
import os
import re

import pytest
from conftest import wait_for

pytestmark = pytest.mark.integration


def seed_manual(iso, cwd=None, title=None, msg="hello from a manual session"):
    """A transcript as a bare `claude` run leaves it: no tmux, no mapping,
    usually no customTitle."""
    cwd = cwd or iso.agent_root
    return iso.seed_transcript(
        cwd,
        title=title,
        extra_lines=[
            {"type": "user", "message": {"role": "user", "content": msg}},
            {"type": "assistant", "message": {"role": "assistant", "content": "ack: " + msg}},
        ],
    )


def test_adp_01_bare_adopt_lists_only_unmanaged(iso):
    u_titled, _ = seed_manual(iso, title=iso.name("titled-one"))
    u_untitled, _ = seed_manual(iso)
    managed_name = iso.name("managed")
    u_managed, _ = seed_manual(iso, title=managed_name)
    iso.write_mapping(managed_name, uuid=u_managed)

    out = iso.run("adopt", check=0).stdout
    assert u_titled in out and u_untitled in out
    assert u_managed not in out


def test_adp_02_listing_shows_uuid_cwd_age_title_preview(iso):
    repo = iso.repo("manualrepo")
    u1, _ = seed_manual(
        iso, cwd=repo, title=iso.name("titled-one"), msg="please review the pricing doc"
    )
    u2, _ = seed_manual(iso, cwd=repo)  # untitled manual run
    out = iso.run("adopt", check=0).stdout
    line1 = [l for l in out.splitlines() if u1 in l][0]
    line2 = [l for l in out.splitlines() if u2 in l][0]
    assert repo in line1 and repo in line2
    assert iso.name("titled-one") in line1
    assert "(untitled)" in line2  # manual sessions APPEAR
    assert re.search(r"\b\d+[smhd]\b", line1)  # age column
    assert "pricing doc" in line1  # last-message preview


def test_adp_03_adopt_creates_mapping_hosts_renames(iso):
    repo = iso.repo("adoptrepo")
    uuid, jf = seed_manual(iso, cwd=repo)
    name = iso.name("adopted")
    iso.run("adopt", uuid, "--as", name, check=0)
    m = iso.read_mapping(name)  # identity chain:
    assert m["uuid"] == uuid and m["tmux_name"] == name  # mapping
    assert name in iso.live_sessions()  # tmux host
    assert m["cwd"] == repo
    wait_for(
        lambda: any(
            json.loads(l).get("customTitle") == name
            for l in open(jf, errors="ignore")
            if '"custom-title"' in l
        ),
        desc="/rename lands in the transcript",
    )  # in-TUI title


def test_adp_04_adopt_by_title_unique_ok_ambiguous_refused(iso):
    title = iso.name("shared-title")
    u1, _ = seed_manual(iso, title=iso.name("uniq-title"))
    iso.run("adopt", iso.name("uniq-title"), "--as", iso.name("by-title"), check=0)
    assert iso.read_mapping(iso.name("by-title"))["uuid"] == u1

    seed_manual(iso, title=title)
    seed_manual(iso, title=title)
    r = iso.run("adopt", title, "--as", iso.name("twin"))
    assert r.returncode != 0 and "AMBIGUOUS" in r.stderr
    assert not os.path.isfile(iso.mapping_path(iso.name("twin")))


def test_adp_05_adopt_already_mapped_uuid_refused(iso):
    owner = iso.name("owner")
    uuid, _ = seed_manual(iso)
    iso.write_mapping(owner, uuid=uuid)
    r = iso.run("adopt", uuid, "--as", iso.name("thief"))
    assert r.returncode != 0
    assert owner in r.stderr and f"cct {owner}" in r.stderr  # single-writer
    assert not os.path.isfile(iso.mapping_path(iso.name("thief")))


def test_adp_06_as_name_already_exists_refused(iso):
    uuid, _ = seed_manual(iso)
    live = iso.name("busy")
    iso.raw_session(live)
    r = iso.run("adopt", uuid, "--as", live)
    assert r.returncode != 0 and "live" in r.stderr

    mapped = iso.name("mapped")
    iso.write_mapping(mapped)
    r = iso.run("adopt", uuid, "--as", mapped)
    assert r.returncode != 0 and "mapping" in r.stderr


def test_adp_07_adopt_nonexistent_uuid(iso):
    r = iso.run("adopt", "99999999-9999-4999-8999-999999999999", "--as", iso.name("nope"))
    assert r.returncode != 0
    assert "no transcript" in r.stderr and "Traceback" not in r.stderr


def test_adp_08_as_name_hostile_rules(iso):
    uuid, _ = seed_manual(iso)
    # same validator function as RES-23 (one code path) — strict allowlist
    for bad in ("a/b", "-lead", "x" * 65, "a:b", "..", "$(id)", "a\u200bb", "a--b", "my.app"):
        r = iso.run("adopt", uuid, "--as", bad)
        assert r.returncode == 1, bad
        assert iso.live_sessions() == []


def test_adp_09_codex_adopt_hosts_by_resume_id(iso):
    """#45-B: adopt a CODEX session — resolve its session_meta uuid + cwd, host it under
    cct with engine=codex, resuming via the precise `codex resume <uuid>`. The mapping
    carries engine=codex + uuid=<the codex uuid> + the rollout's recorded cwd. (Codex
    runs under the dummy-engine — CCT_ENGINE_CMD_CODEX — so no real codex is spawned.)"""
    from conftest import DUMMY

    repo = iso.repo("cxrepo")
    cx, _jf = iso.seed_codex(repo)
    name = iso.name("cxadopt")
    r = iso.run("adopt", cx, "--as", name, env={"CCT_ENGINE_CMD_CODEX": DUMMY}, check=0)
    assert "codex" in r.stdout  # the adopt line names the engine
    m = iso.read_mapping(name)
    assert m["uuid"] == cx and m["engine"] == "codex"  # cross-engine identity chain
    assert m["tmux_name"] == name and m["cwd"] == repo
    assert name in iso.live_sessions()  # hosted under cct


def _adoptable_codex(iso):
    rows = json.loads(iso.run("ls", "--json", "--all", "--unscoped", check=0).stdout)["adoptable"]
    return {r["uuid"] for r in rows if r["engine"] == "codex"}


def test_x15_the_rollout_of_a_running_codex_agent_without_an_id_is_refused(iso):
    """X15: until its id is recorded, a running codex agent owns a rollout no mapping names.
    Every rollout of its folder is held back; another folder's is free, and so is this one
    again when the agent is gone."""
    from conftest import DUMMY

    busy, other = iso.repo("cxbusy"), iso.repo("cxother")
    mine, _ = iso.seed_codex(busy)
    free, _ = iso.seed_codex(other)
    homeless, _ = iso.seed_codex("")
    agent = iso.name("cxlive")
    iso.write_mapping(agent, engine="codex", cwd=busy)
    iso.raw_session(agent)
    codex = {"CCT_ENGINE_CMD_CODEX": DUMMY}
    assert _adoptable_codex(iso) == {free, homeless}
    r = iso.run("adopt", mine, "--as", iso.name("second"), env=codex)
    assert r.returncode == 3 and agent in r.stderr and "not recorded yet" in r.stderr, r.stderr
    assert iso.live_sessions() == [agent]
    iso.run("adopt", free, "--as", iso.name("elsewhere"), env=codex, check=0)
    iso.tmux("kill-session", "-t", "=" + agent)
    assert mine in _adoptable_codex(iso)
    iso.run("adopt", mine, "--as", iso.name("second"), env=codex, check=0)


def test_x15_a_captured_id_frees_the_rest_of_the_folder(iso, monkeypatch):
    """Adopt first records the ids it can read: the agent then owns its own rollout by name and
    an unrelated one in the same folder is not held back. An id the store refuses is no crash."""
    from cct import adopt, codexid, mapping
    from cct.errors import CctError, failed
    from cct.resolve import World

    repo = iso.repo("cxshared")
    mine, _ = iso.seed_codex(repo)
    old, _ = iso.seed_codex(repo)
    agent = iso.name("cxagent")
    iso.write_mapping(agent, engine="codex", cwd=repo)
    iso.raw_session(agent)
    away = iso.name("cxaway")  # stays without an id, in another folder: never in the way
    iso.write_mapping(away, engine="codex", cwd=iso.repo("cxfar"))
    iso.raw_session(away)
    world = World(iso.cfg)
    made = []
    monkeypatch.setattr(adopt, "create_session", lambda _c, _w, res, *_a, **_k: made.append(res))

    def refused(*_a):
        raise failed("uuid already mapped")

    monkeypatch.setattr(codexid, "backstop", refused)
    with pytest.raises(CctError, match="not recorded yet"):
        adopt.adopt(iso.cfg, world, old, iso.name("n1"))
    ids = {agent: mine, away: ""}
    monkeypatch.setattr(codexid, "backstop", lambda c, _w, n: mapping.set_fields(c, n, uuid=ids[n]))
    with pytest.raises(CctError, match="LIVE as"):
        adopt.adopt(iso.cfg, world, mine, iso.name("n1"))
    assert adopt.adopt(iso.cfg, world, old, iso.name("n1")) == 0
    assert [r.uuid for r in made] == [old]


def test_x15_a_codex_engine_that_outlived_its_pane_counts_as_running(iso, monkeypatch):
    """A pty engine whose tmux session is gone still writes its rollout."""
    from cct import adopt, ptyhost

    repo = iso.repo("cxpty")
    mine, _ = iso.seed_codex(repo)
    iso.write_mapping(iso.name("cxpen"), engine="codex", cwd=repo, pty=True)

    def offered():
        rows = adopt.unmanaged_all(iso.cfg, unscoped=True, live=set())
        return [r["uuid"] for r in rows if r["engine"] == "codex"]

    assert offered() == [mine]
    monkeypatch.setattr(ptyhost, "engine_pid", lambda _cfg, _ident: os.getpid())
    assert offered() == []


def test_x16_the_journal_records_an_adopt_as_an_adopt(iso):
    """X16: the first write of an adopted name is `adopt`; a later resume is `spawn` as before,
    and the journal still replays to the records on disk."""
    from cct import ids, journal

    uuid, _ = seed_manual(iso)
    name = iso.name("found")
    iso.run("adopt", uuid, "--as", name, check=0)
    iso.run("kill", name, check=0)
    iso.run(name, "--detach", check=0)
    ops = [e["op"] for e in journal.read_events(iso.cfg) if e.get("op") in journal.STORE_OPS]
    assert ops[0] == "adopt" and "adopt" not in ops[1:] and "spawn" in ops[1:]
    assert journal.replay(iso.cfg) == dict(ids.iter_raw_records(iso.cfg))


def test_adp_09b_codex_resume_argv_is_by_id(iso):
    """#45-B: the resume cct launches for an adopted codex is the PRECISE
    `codex resume <uuid>` (by-id), never the imprecise globally-newest `resume --last`."""
    from cct import engines

    argv = engines.ENGINES["codex"].resume_argv(iso.cfg, session_id="the-codex-uuid")
    assert argv is not None and argv[-2:] == ["resume", "the-codex-uuid"]
    # and with NO id it falls back to the imprecise globally-newest --last (contrast)
    assert engines.ENGINES["codex"].resume_argv(iso.cfg)[-2:] == ["resume", "--last"]


def test_adp_09c_codex_resolve_iterates_past_non_match(iso):
    # a codex rollout present but a DIFFERENT uuid queried -> the scan iterates past the
    # non-matching rollout and returns None (covers the loop-continue arm).
    from cct import adopt

    iso.seed_codex(iso.agent_root)  # one rollout, uuid != the query below
    assert adopt._codex_rollout_by_uuid(iso.cfg, "00000000-0000-4000-8000-000000000000") is None


def test_adp_10b_refuse_iterates_past_non_matching_opencode(iso):
    # an opencode session present but the target is NOT it -> _refuse_unproven_engines
    # iterates past the non-match without raising (covers the loop-continue arm), so a
    # claude/codex target still resolves normally.
    from cct import adopt

    iso.seed_opencode(iso.agent_root, title="OC")
    adopt._refuse_unproven_engines(iso.cfg, "some-other-target")  # no match -> no raise


def test_adp_10_opencode_adopt_still_refused(iso):
    """#45-B keeps OPENCODE adopt refused — opencode resume is verified unreliable
    (TASK-156). Loud non-zero refusal, no Traceback, nothing hosted, message names the
    reason. (agy has no adoptable lister, so it can't be an adopt target.)"""
    sid, _ = iso.seed_opencode(iso.agent_root, title="OC")
    r = iso.run("adopt", sid, "--as", iso.name("oc"))
    assert r.returncode != 0 and "Traceback" not in r.stderr
    assert "opencode" in r.stderr and "TASK-156" in r.stderr
    assert iso.live_sessions() == []
    assert "TASK-156" in r.stderr and "opencode" in r.stderr
    assert iso.live_sessions() == []


def test_adp_ls_offers_only_what_adopt_would_take(iso):
    """The listing, scoped (default) and --all, passes the live agents on to the owner check."""
    seed_manual(iso, title=iso.name("free-one"))
    name = iso.name("owner")
    owned, _ = seed_manual(iso, title=name)
    iso.write_mapping(name, uuid=owned)
    for flags in (("ls",), ("ls", "--all")):
        offered = iso.run(*flags, check=0).stdout.split("# adoptable")[1]
        assert iso.name("free-one") in offered and name not in offered, offered
