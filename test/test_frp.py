"""FRP — `cct fleet-report` (#60, #101): the manager's board card written through a verb.

The file (`<fleet_report_dir>/<fleet>.json`) is the contract the dash already reads; the verb
MERGES partial updates (or REPLACES the card with --fresh), validates the result against the
contract's rules, keys the file on the caller's fleet and refuses a caller whose registry role
is not a manager's. #101: per-row owner / answer-type / since flags, the parser's caps, a
tolerant read of legacy files.
"""

from __future__ import annotations

import json
import os
import platform
import time
from dataclasses import replace

import pytest

from cct import (
    cli,
    db,
    dbcli,
    dbreports,
    fleetreport,
    legacy,
    mapping,
    orgs,
    privacy,
    provenance,
    reaper,
    registry,
)
from cct.errors import EXIT_FAILED, EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World


def _nochk(rows):
    """rows without `checked` (its own tests pin it), for whole-row asserts on the other fields."""
    return [{k: v for k, v in r.items() if k != "checked"} for r in rows]


def _rep(iso, fleet):
    return json.load(open(fleetreport.report_path(iso.cfg, fleet)))


def test_frp_a_card_with_the_new_field_name_is_read_and_kept(iso, old_names, monkeypatch):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    iso.run("fleet-report", "set", "--needs-human", "approve it=why", "--name", mgr, check=0)
    rep = _rep(iso, "social")
    assert [e["item"] for e in rep["needs_human"]] == ["approve it"]
    rep["needs_human"] = rep.pop("needs_human")
    with open(fleetreport.report_path(iso.cfg, "social"), "w") as fh:
        json.dump(rep, fh)
    assert fleetreport.show(iso.cfg, "social")[0]["needs_human"] == rep["needs_human"]
    for key, value in iso.env.items():  # in this process, which has the made-up old names
        monkeypatch.setenv(key, value)
    assert cli.main(["fleet-report", "set", "--cooking", "other", "--name", mgr]) == 0
    after = _rep(iso, "social")
    assert after["needs_human"] == rep["needs_human"]
    assert {k for k in after if k in ("needs_human", "needs_human")} == {"needs_human"}


def test_frp_an_old_flag_still_writes_the_row_of_the_new_one_without_a_word(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    # the public flag against itself too: a tree without the file of old names has no pair
    for old, new in [*legacy.renamed("flags").items(), ("--needs-human", "--needs-human")]:
        rows = []
        for flag in (new, old):
            r = iso.run("fleet-report", "set", "--fresh", flag, "a=why", "--name", mgr, check=0)
            assert "deprecated" not in r.stderr
            rows.append([(e["item"], e["why"]) for e in _rep(iso, "social")["needs_human"]])
        assert rows == [[("a", "why")], [("a", "why")]]


def test_frp_the_public_flag_needs_no_file_of_old_names(iso, monkeypatch):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    for key, value in iso.env.items():  # in this process, for the empty map below
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(legacy, "renamed", lambda kind: {})
    assert cli.main(["fleet-report", "set", "--needs-human", "a=why", "--name", mgr]) == 0
    assert [e["item"] for e in _rep(iso, "social")["needs_human"]] == ["a"]


def test_frp_a_needs_row_without_a_recommendation_is_flagged_not_refused(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    base = ("fleet-report", "set", "--name", mgr)
    r = iso.run(*base, "--needs-human", "approve it=why", "--needs-human", "pick", check=0)
    hint = f"--needs-recommendation '#{fleetreport.item_id('approve it')}=<what you recommend>'"
    assert f"needs row 'approve it' has no recommendation; add it: {hint}" in r.stderr
    assert "needs row 'pick'" in r.stderr
    assert "(no recommendation)" in iso.run("fleet-report", "show", "--name", mgr, check=0).stdout
    # the hint's own #id works, the full text works, and a filled row is no longer named
    r = iso.run(
        *base, "--needs-recommendation", f"#{fleetreport.item_id('approve it')}=say yes",
        "--needs-recommendation", "pick=the small one", check=0,
    )  # fmt: skip
    assert "no recommendation" not in r.stderr
    rows = _rep(iso, "social")["needs_human"]
    assert [e["recommendation"] for e in rows] == ["say yes", "the small one"]
    shown = iso.run("fleet-report", "show", "--name", mgr, check=0).stdout
    assert "recommend: say yes" in shown and "(no recommendation)" not in shown
    # a wrong #id is refused; a row added by this very call can be named by #id
    r = iso.run(*base, "--needs-recommendation", "#00000000=x", check=None)
    assert r.returncode != 0 and "matches nothing" in r.stderr
    iso.run(
        *base, "--needs-human", "new one", "--needs-recommendation",
        f"#{fleetreport.item_id('new one')}=go", check=0,
    )  # fmt: skip
    iso.run(*base, "--needs-human", "approve it", check=0)  # a re-add keeps the text
    rows = {e["item"]: e.get("recommendation") for e in _rep(iso, "social")["needs_human"]}
    assert rows == {"approve it": "say yes", "pick": "the small one", "new one": "go"}
    from test_ctr import contracts

    contracts.check(_rep(iso, "social"), "fleet-report")


def test_frp_01_set_merges_sections_into_the_callers_fleet_file_and_show_reads_it_back(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    r = iso.run(
        "fleet-report", "set", "--cooking", "IG importer",
        "--roadmap-add", "last-10 import=active=IG done",
        "--roadmap-add", "wall v2", "--lane", "scrape:social-codex,social-dash:importers",
        "--needs-human", "approve shop login=only USER can", "--name", mgr, "--json", check=0,
    )  # fmt: skip
    out = json.loads(r.stdout)
    assert out["path"] == fleetreport.report_path(iso.cfg, "social")
    rep = _rep(iso, "social")
    assert rep["v"] == 1 and rep["fleet"] == "social" and rep["manager"] == mgr and rep["ts"]
    assert rep["cooking"] == "IG importer"
    assert rep["roadmap"] == [
        {"item": "last-10 import", "state": "active", "note": "IG done"},
        {"item": "wall v2", "state": "queued"},
    ]
    assert rep["lanes"] == [
        {"lane": "scrape", "agents": ["social-codex", "social-dash"], "doing": "importers"}
    ]
    assert rep["needs_human"][0]["item"] == "approve shop login" and rep["needs_human"][0]["why"]
    assert rep["needs_human"][0]["since"]
    # a second call MERGES: the roadmap item flips state, a need is cleared, cooking stays
    iso.run(
        "fleet-report", "set", "--roadmap-done", "last-10 import", "--needs-done",
        "approve shop login", "--lane", "scrape:social-codex", "--name", mgr, check=0,
    )  # fmt: skip
    rep = _rep(iso, "social")
    assert rep["cooking"] == "IG importer" and rep["needs_human"] == []
    assert rep["roadmap"][0] == {"item": "last-10 import", "state": "done", "note": "IG done"}
    assert rep["lanes"] == [{"lane": "scrape", "agents": ["social-codex"], "doing": "importers"}]
    # show: text and json, keyed on the caller's fleet or --fleet
    r = iso.run("fleet-report", "show", "--name", mgr, check=0)
    assert "fleet social" in r.stdout
    assert "roadmap  done     last-10 import  — IG done" in r.stdout
    assert "lane     scrape: social-codex  — importers" in r.stdout
    shown = iso.run("fleet-report", "show", "--fleet", "social", "--json", check=0).stdout
    assert json.loads(shown) == rep
    r = iso.run("fleet-report", "show", "--fleet", "nope", check=None)
    assert r.returncode == EXIT_FAILED and "no report" in r.stderr
    # the file the dash reads validates against the published contract
    from test_ctr import contracts

    contracts.check(rep, "fleet-report")


def test_frp_30_only_that_fleets_manager_writes_its_card(iso, monkeypatch):
    lead, rival, extra = (iso.name(n) for n in ("lead", "rival", "extra"))
    for who, fleet, role in ((lead, "social", "manager"), (rival, "lab", "manager")):
        iso.write_mapping(who, uuid="u-" + who, fleet=fleet)
        registry.upsert(iso.cfg, iso.name("repo"), who, fleet=fleet, role=role)
    iso.write_mapping(extra, uuid="u-extra", fleet="social")  # in the fleet, no role anywhere
    put = lambda who, **k: fleetreport.set_report(  # noqa: E731
        iso.cfg, World(iso.cfg), cooking=who, name=who, fleet="social", **k
    )
    put(lead)
    for who in (rival, extra):
        with pytest.raises(CctError, match="belongs to"):
            put(who)
    assert _rep(iso, "social")["cooking"] == lead
    # a second registered manager of the SAME fleet may write, and the card stays the first one's
    registry.upsert(iso.cfg, iso.name("repo"), extra, fleet="social", role="master")
    put(extra)
    assert (_rep(iso, "social")["manager"], _rep(iso, "social")["updated_by"]) == (lead, extra)
    put(lead)
    assert "updated_by" not in _rep(iso, "social")
    # inside a session: neither another session's name nor --force opens the card
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: rival)
    with pytest.raises(CctError, match="another session's record"):
        put(lead)
    with pytest.raises(CctError, match="for a person at a terminal"):
        put(rival, force=True)
    assert _rep(iso, "social")["cooking"] == lead
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")
    put(rival, force=True)  # a person's write goes through and takes nothing
    assert (_rep(iso, "social")["manager"], _rep(iso, "social")["updated_by"]) == (lead, rival)


def test_frp_31_an_import_from_inside_a_session_follows_the_same_rule(iso, monkeypatch):
    lead, rival = iso.name("lead"), iso.name("rival")
    for who, fleet, role in ((lead, "social", "manager"), (rival, "social", "scraper")):
        iso.write_mapping(who, uuid="u-" + who, fleet=fleet)
        registry.upsert(iso.cfg, iso.name("repo"), who, fleet=fleet, role=role)
    fleetreport.set_report(iso.cfg, World(iso.cfg), cooking="x", name=lead)
    for caller in (lead, ""):  # its manager; a person or a scheduled generator
        monkeypatch.setattr(provenance, "tree_name", lambda *_a, c=caller: c)
        fleetreport.refuse_import(iso.cfg, ["social"])
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: rival)
    fleetreport.refuse_import(iso.cfg, ["brand-new"])
    with pytest.raises(CctError, match="belongs to"):
        fleetreport.refuse_import(iso.cfg, ["brand-new", "social"])


def test_frp_32_a_detached_agent_is_not_a_person(iso, monkeypatch):
    lead, rival = iso.name("lead"), iso.name("rival")
    for who, fleet in ((lead, "social"), (rival, "lab")):
        iso.write_mapping(who, uuid="u-" + who, fleet=fleet)
        registry.upsert(iso.cfg, iso.name("repo"), who, fleet=fleet, role="manager")
    fleetreport.set_report(iso.cfg, World(iso.cfg), cooking="x", name=lead)
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "")  # outside every pane
    marked = replace(iso.cfg, env={**iso.cfg.env, "CLAUDECODE": "1"})
    with pytest.raises(CctError, match="for a person at a terminal"):
        fleetreport.set_report(
            marked, World(marked), cooking="y", name=rival, fleet="social", force=True
        )
    with pytest.raises(CctError, match="belongs to"):
        fleetreport.refuse_import(marked, ["social"])
    fleetreport.refuse_import(marked, ["brand-new"])
    assert _rep(iso, "social")["cooking"] == "x"


def test_frp_02_a_non_manager_role_is_refused_unless_forced(iso):
    worker = iso.name("worker")
    iso.write_mapping(worker, uuid="u-w", fleet="social")
    registry.upsert(iso.cfg, iso.name("repo"), worker, fleet="social", role="scraper")
    r = iso.run("fleet-report", "set", "--cooking", "x", "--name", worker, check=None)
    assert r.returncode == EXIT_USAGE and "not a manager" in r.stderr and "--force" in r.stderr
    assert not os.path.exists(fleetreport.report_path(iso.cfg, "social"))
    iso.run("fleet-report", "set", "--cooking", "x", "--name", worker, "--force", check=0)
    assert _rep(iso, "social")["manager"] == worker
    # a registered manager role passes without --force; an unregistered caller is trusted
    lead = iso.name("lead")
    iso.write_mapping(lead, uuid="u-l", fleet="social")
    registry.upsert(iso.cfg, iso.name("repo"), lead, fleet="social", role="manager")
    iso.run("fleet-report", "set", "--cooking", "y", "--name", lead, check=0)
    rep = _rep(iso, "social")  # a registry row gives no ownership: the card's holder stays
    assert (rep["manager"], rep["updated_by"], rep["cooking"]) == (worker, lead, "y")
    mapping.set_fields(iso.cfg, lead, role="manager")  # `cct role` does
    iso.run("fleet-report", "set", "--cooking", "y", "--name", lead, check=0)
    assert _rep(iso, "social")["manager"] == lead and "updated_by" not in _rep(iso, "social")
    assert fleetreport._caller_role(iso.cfg, "nobody-registered") == ""
    # a corrupt registry is not a manager verdict either way
    with open(registry.path(iso.cfg, iso.name("repo")), "w") as fh:
        fh.write("{broken")
    assert fleetreport._caller_role(iso.cfg, worker) == ""


def test_frp_03_refusals_leave_the_file_untouched(iso):
    mgr = iso.name("solo")
    iso.write_mapping(mgr, uuid="u-s")  # no fleet
    who = ["--name", mgr]
    for argv, msg in (
        (["fleet-report", "set", "--cooking", "x", "--name", mgr], "carries no fleet"),
        (["fleet-report", "set", "--cooking", "x", "--fleet", "bad fleet", *who], "bad fleet name"),
        (["fleet-report", "set", "--cooking", "x" * 161, "--fleet", "f", *who], "refused"),
        (["fleet-report", "set", "--roadmap-add", "item=soon", "--fleet", "f", *who], "refused"),
        (["fleet-report", "set", "--lane", ":a", "--fleet", "f", *who], "--lane needs"),
        (
            ["fleet-report", "set", "--roadmap-add", "=active", "--fleet", "f", *who],
            "--roadmap-add needs",
        ),
        (["fleet-report", "set", "stray", "--fleet", "f", *who], "unexpected"),
        (["fleet-report", "nope"], "usage"),
        (["fleet-report", "show", "--name", mgr], "carries no fleet"),
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode == EXIT_USAGE and msg in r.stderr, (argv, r.stderr)
    d = iso.cfg.fleet_report_dir  # a lock file may exist (taken before validation); no report
    assert not os.path.isdir(d) or [f for f in os.listdir(d) if f.endswith(".json")] == []
    # a file that is not an object is replaced, not merged into
    os.makedirs(iso.cfg.fleet_report_dir, exist_ok=True)
    with open(fleetreport.report_path(iso.cfg, "f"), "w") as fh:
        fh.write("[1, 2]")
    iso.run("fleet-report", "set", "--cooking", "fresh", "--fleet", "f", "--name", mgr, check=0)
    assert _rep(iso, "f")["cooking"] == "fresh"
    assert fleetreport.show(iso.cfg, "nope") == (None, [])


def test_frp_04_validate_names_every_rule_of_the_contract():
    good = {"v": 1, "fleet": "f", "manager": "m", "ts": "t"}
    assert fleetreport.validate(good) == []
    assert fleetreport.validate([]) == ["report must be an object"]
    bad = {
        "v": 2, "fleet": "no spaces", "manager": "", "ts": "t", "host": 3,
        "cooking": "c" * 161,
        "roadmap": [{"item": "i", "state": "soon"}, "junk"],
        "lanes": [{"lane": "l", "agents": [1]}, {"nolane": 1}],
        "needs_human": [{"why": "no item"}, {"item": "x", "answer_type": "maybe"}],
    }  # fmt: skip
    problems = fleetreport.validate(bad)
    for needle in (
        "v must be 1", "manager must be a non-empty string", "fleet must match",
        "host must be a string", "cooking is over 160", "state must be one of",
        "roadmap entries need", "agents must be strings", "lanes entries need",
        "needs_human entries need", "answer_type must be",
    ):  # fmt: skip
        assert any(needle in p for p in problems), (needle, problems)
    assert fleetreport.render({"fleet": "f", "manager": "m", "ts": "t"}) == (
        "fleet f  manager m  ts t"
    )
    card = {
        "fleet": "f", "manager": "m", "ts": "t", "cooking": "c",
        "roadmap": [{"item": "i", "state": "active"}],
        "lanes": [{"lane": "l", "agents": ["a"]}],
        "needs_human": [{"item": "n", "why": "w"}, {"item": "o", "recommendation": "do o"}],
    }  # fmt: skip
    assert fleetreport.render(card).splitlines()[1:] == [
        "  cooking: c",
        "  roadmap  active   i",
        "  lane     l: a",
        "  needs    n  — w  (no recommendation)",
        "  needs    o",
        "           recommend: do o",
    ]


def test_frp_train63_bare_readd_preserves_the_existing_state(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    iso.run("fleet-report", "set", "--roadmap-add", "wall=active", "--name", mgr, check=0)
    iso.run("fleet-report", "set", "--roadmap-add", "wall", "--name", mgr, check=0)
    assert _rep(iso, "social")["roadmap"] == [{"item": "wall", "state": "active"}]


def test_frp_table_columns_why_task_blocks_are_writable_through_the_verb(iso):
    """The dash renders WHY/TASK/BLOCKS columns: the verb must fill every one (additive fields)."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    iso.run(
        "fleet-report", "set", "--roadmap-add", "wall v2=blocked",
        "--roadmap-why", "wall v2=needs the key", "--roadmap-task", "wall v2=send the key",
        "--needs-human", "approve login=only USER",
        "--needs-blocks", "approve login=the shop import",
        "--needs-task", "approve login=log in once",
        "--name", mgr, check=0,
    )  # fmt: skip
    rep = _rep(iso, "social")
    assert _nochk(rep["roadmap"]) == [
        {"item": "wall v2", "state": "blocked", "why": "needs the key", "task": "send the key"}
    ]
    nk = rep["needs_human"][0]
    assert (nk["item"], nk["why"], nk["blocks"], nk["task"]) == (
        "approve login",
        "only USER",
        "the shop import",
        "log in once",
    )
    iso.run(
        "fleet-report", "set", "--needs-task", "approve login=", "--name", mgr, check=0
    )  # empty value = leave it (None filtered)
    assert _rep(iso, "social")["needs_human"][0]["task"] == "log in once"
    assert fleetreport.validate(_rep(iso, "social")) == []


def test_frp_needs_extra_on_an_unknown_item_is_a_usage_error_and_writes_nothing(iso):
    """A mistyped item must not create a phantom ask on USER's board (a roadmap add is queued)."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    iso.run(
        "fleet-report", "set", "--needs-human", "approve login=only USER", "--name", mgr, check=0
    )
    before = _rep(iso, "social")
    r = iso.run(
        "fleet-report", "set", "--needs-task", "aprove login=log in", "--name", mgr, check=None
    )
    assert r.returncode == EXIT_USAGE
    assert _rep(iso, "social") == before


def test_frp_since_is_a_full_utc_timestamp_the_dash_can_age(iso):
    """verb -> dash round trip: the stamp parses to a real epoch in the dash reader."""
    import importlib.util
    import pathlib
    import sys

    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    iso.run(
        "fleet-report", "set", "--needs-human", "approve login=only USER", "--name", mgr, check=0
    )
    since = _rep(iso, "social")["needs_human"][0]["since"]
    assert len(since) == 20 and since.endswith("Z")
    dash = str(pathlib.Path(__file__).resolve().parents[1] / "dash")
    sys.path.insert(0, dash)
    try:
        app = importlib.import_module("app")
        assert abs(app._iso(since) - time.time()) < 120
        assert app._iso("2026-11-07") == __import__("calendar").timegm(
            (2026, 11, 7, 0, 0, 0)
        )  # a legacy date-only stamp still parses (midnight UTC)
    finally:
        sys.path.remove(dash)


def test_frp_extra_flags_need_item_equals_text(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    r = iso.run("fleet-report", "set", "--roadmap-why", "no-equals", "--name", mgr, check=None)
    assert r.returncode == EXIT_USAGE and "--roadmap-why needs item=text" in r.stderr


def _set(iso, mgr, *args, check=0):
    return iso.run("fleet-report", "set", *args, "--name", mgr, check=check)


def test_frp_05_per_row_owner_answer_type_and_since_flags_with_the_writer_as_default_owner(iso):
    """#101 item 1: agent / answer_type / since per row; an ownerless ask belongs to the writer."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    _set(
        iso, mgr,
        "--needs-human", "approve login=only USER", "--needs-yn", "approve login",
        "--needs-agent", "approve login=social-dash",
        "--needs-since", "approve login=2026-11-01T10:00:00Z",
        "--needs-human", "second ask",
        "--roadmap-add", "wall v2=blocked", "--roadmap-agent", "wall v2=social-codex",
        "--roadmap-yn", "wall v2", "--roadmap-since", "wall v2=2026-11-02",
        "--roadmap-add", "wall v3", "--roadmap-yn", "wall v3",
        "--lane", "scrape:a:importers", "--lane-since", "scrape=2026-11-03T00:00:00+02:00",
    )  # fmt: skip
    rep = _rep(iso, "social")
    first, second = rep["needs_human"]
    assert (first["agent"], first["answer_type"], first["since"]) == (
        "social-dash", "yn", "2026-11-01T10:00:00Z",
    )  # fmt: skip
    assert second["agent"] == mgr and "answer_type" not in second  # DEFAULT owner = the writer
    assert len(second["since"]) == 20  # a new ask is stamped from this write
    assert _nochk(rep["roadmap"]) == [
        {"item": "wall v2", "state": "blocked", "agent": "social-codex", "answer_type": "yn",
         "since": "2026-11-02"},
        {"item": "wall v3", "state": "queued", "answer_type": "yn"},  # roadmap: no default owner
    ]  # fmt: skip
    assert rep["lanes"] == [
        {
            "lane": "scrape",
            "agents": ["a"],
            "doing": "importers",
            "since": "2026-11-03T00:00:00+02:00",
        }
    ]
    assert fleetreport.validate(rep) == []
    from test_ctr import contracts

    contracts.check(rep, "fleet-report")
    out = iso.run("fleet-report", "show", "--name", mgr, check=0).stdout
    assert "  roadmap  blocked  wall v2  [social-codex, yn]" in out
    assert "  roadmap  queued   wall v3  [yn]" in out
    assert f"  needs    second ask  [{mgr}]" in out
    assert "  needs    approve login  — only USER  [social-dash, yn]" in out
    # a second (merging) call: yn off, agent kept on an empty value, a re-added ask keeps its age
    _set(
        iso, mgr, "--needs-yn", "approve login=off", "--needs-agent", "approve login=",
        "--needs-since", "approve login=", "--needs-human", "approve login=new why",
        "--roadmap-yn", "wall v2=off",
    )  # fmt: skip
    rep = _rep(iso, "social")
    first = rep["needs_human"][0]
    assert (first["agent"], first["answer_type"], first["since"], first["why"]) == (
        "social-dash", "", "2026-11-01T10:00:00Z", "new why",
    )  # fmt: skip
    assert rep["roadmap"][0]["answer_type"] == ""
    before = _rep(iso, "social")
    for argv, msg in (
        (["--needs-yn", "approve login=maybe"], "--needs-yn needs item or item=off"),
        (["--roadmap-yn", "=off"], "--roadmap-yn needs item or item=off"),
        (["--needs-since", "approve login=yesterday"], "--needs-since: since must be"),
        (["--roadmap-since", "wall v2=2026-13-01"], "--roadmap-since: since must be"),
        (["--lane-since", "nolane=2026-11-01"], "--lane-since: no lane 'nolane'"),
        (["--needs-agent", "ghost=x"], "--needs-agent: no needs-human item 'ghost'"),
        (["--needs-yn", "ghost"], "--needs-yn: no needs-human item 'ghost'"),
        (["--needs-agent", "approve login"], "--needs-agent needs item=text"),
    ):
        r = _set(iso, mgr, *argv, check=None)
        assert r.returncode == EXIT_USAGE and msg in r.stderr, (argv, r.stderr)
    assert _rep(iso, "social") == before
    assert fleetreport.check_since(" 2026-11-07 ", "--x") == "2026-11-07"


def test_frp_06_fresh_replaces_the_card_and_rows_that_persist_keep_their_age(iso):
    """#101 item 2: --fresh composes the whole card from one invocation; --lane-done and
    --roadmap-drop retire rows in merge mode; a persisting row keeps `since` while its state
    holds."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    _set(
        iso, mgr, "--cooking", "old line",
        "--roadmap-add", "a=active", "--roadmap-add", "b", "--roadmap-since", "b=2026-11-01",
        "--roadmap-add", "c=done", "--roadmap-since", "c=2026-10-01",
        "--lane", "l1:a1:doing1", "--lane-since", "l1=2026-11-01T00:00:00Z",
        "--lane", "l2:a2:doing2", "--lane-since", "l2=2026-11-02T00:00:00Z",
        "--needs-human", "n1=why1", "--needs-human", "n2",
    )  # fmt: skip
    old = _rep(iso, "social")
    n1_since = old["needs_human"][0]["since"]
    _set(
        iso, mgr, "--fresh", "--cooking", "new line",
        "--roadmap-add", "a=active", "--roadmap-add", "b=active", "--roadmap-add", "c=done",
        "--lane", "l1:a1:doing1", "--lane", "l2:a2:doing-changed", "--lane", "l3:x",
        "--needs-human", "n1", "--needs-human", "n3", "--needs-since", "n3=2026-11-05",
    )  # fmt: skip
    rep = _rep(iso, "social")
    assert rep["cooking"] == "new line" and rep["manager"] == mgr
    assert rep["roadmap"] == [
        {"item": "a", "state": "active"},  # the old row had no since: nothing to carry
        {"item": "b", "state": "active"},  # state changed queued -> active: the old age is gone
        {"item": "c", "state": "done", "since": "2026-10-01"},  # same state: age kept
    ]
    assert rep["lanes"] == [
        {"lane": "l1", "agents": ["a1"], "doing": "doing1", "since": "2026-11-01T00:00:00Z"},
        {"lane": "l2", "agents": ["a2"], "doing": "doing-changed"},  # new task: new age
        {"lane": "l3", "agents": ["x"]},
    ]
    assert _nochk(rep["needs_human"]) == [
        {"item": "n1", "since": n1_since, "agent": mgr},  # why not re-given: gone; age kept
        {"item": "n3", "since": "2026-11-05", "agent": mgr},  # explicit beats carry
    ]
    # --fresh with no --cooking leaves the line empty rather than carrying a stale one
    _set(iso, mgr, "--fresh", "--roadmap-add", "solo")
    rep = _rep(iso, "social")
    assert "cooking" not in rep and rep["roadmap"] == [{"item": "solo", "state": "queued"}]
    assert rep["lanes"] == [] and rep["needs_human"] == []
    # merge mode retirements: --roadmap-drop / --lane-done remove the row; a name that matches
    # nothing is an ERROR now (it used to be a silent no-op that still said "applied")
    _set(iso, mgr, "--roadmap-add", "gone=done", "--lane", "dead:x", "--lane", "live:y")
    _set(iso, mgr, "--roadmap-drop", "gone", "--lane-done", "dead")
    rep = _rep(iso, "social")
    assert rep["roadmap"] == [{"item": "solo", "state": "queued"}]
    assert rep["lanes"] == [{"lane": "live", "agents": ["y"]}]


def test_frp_07_the_writer_refuses_what_the_parser_would_truncate_and_names_the_way_out(iso):
    """#101 items 3+4: caps 20/12/20 and cooking 160 are the dash's (dash/app.py clean_report)."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    _set(iso, mgr, "--cooking", "c" * 160)
    r = _set(iso, mgr, "--cooking", "c" * 161, check=None)
    assert (
        r.returncode == EXIT_USAGE and "cooking is over 160 chars (the dash shows 160)" in r.stderr
    )
    adds = [x for i in range(20) for x in ("--roadmap-add", f"item {i}")]
    _set(iso, mgr, *adds)
    r = _set(iso, mgr, "--roadmap-add", "item 20", check=None)
    assert r.returncode == EXIT_USAGE, r.stderr
    assert "roadmap has 21 rows, the dash shows at most 20" in r.stderr
    assert "--roadmap-drop <item>" in r.stderr and "--fresh" in r.stderr
    assert len(_rep(iso, "social")["roadmap"]) == 20
    # the way out, in one call: retire one row and add the new one
    _set(iso, mgr, "--roadmap-drop", "item 0", "--roadmap-add", "item 20")
    assert [e["item"] for e in _rep(iso, "social")["roadmap"]][-1] == "item 20"
    lanes = [x for i in range(13) for x in ("--lane", f"l{i}:a")]
    r = _set(iso, mgr, *lanes, check=None)
    assert r.returncode == EXIT_USAGE and "lanes has 13 rows" in r.stderr
    assert "--lane-done <lane>" in r.stderr
    needs = [x for i in range(21) for x in ("--needs-human", f"ask {i}")]
    r = _set(iso, mgr, *needs, check=None)
    assert r.returncode == EXIT_USAGE and "needs_human has 21 rows" in r.stderr
    assert "--needs-done <item>" in r.stderr
    rep = _rep(iso, "social")
    assert rep["lanes"] == [] and rep["needs_human"] == []  # refusals wrote nothing


def test_frp_08_show_and_set_tolerate_a_legacy_malformed_file_and_never_delete_it(iso):
    """#101 item 5: the pre-revival doc-bench shape (needs_human of plain strings) crashed `show`;
    now every bad row is named on stderr with the file, the rest renders, the file stays put."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="legacy")
    registry.upsert(iso.cfg, iso.name("repo"), mgr, fleet="legacy", role="manager")
    path = fleetreport.report_path(iso.cfg, "legacy")
    os.makedirs(iso.cfg.fleet_report_dir, exist_ok=True)
    legacy = {
        "v": 1, "fleet": "legacy", "manager": "old-mgr", "ts": "2026-11-01T00:00:00Z",
        "host": None, "cooking": 7,
        "roadmap": [{"item": "ok", "state": "soon"}, "junk", {"state": "active"}],
        "lanes": [{"lane": "l", "agents": "x"}],
        "needs_human": ["plain string ask", {"item": "real ask", "why": "w"}],
    }  # fmt: skip
    with open(path, "w") as fh:
        json.dump(legacy, fh)
    raw = open(path, "rb").read()
    r = iso.run("fleet-report", "show", "--name", mgr, check=0)
    for needle in (
        f"warning: {path}: host was not a string (None), cleared",
        "cooking was not a string (7), cleared",
        "roadmap 'ok': state 'soon' read as 'queued'",
        "roadmap row 'junk' has no `item` string, dropped",
        "roadmap row {'state': 'active'} has no `item` string, dropped",
        "lane 'l': agents 'x' read as none",
        "needs_human row 'plain string ask' has no `item` string, dropped",
        "the file is never deleted",
    ):
        assert needle in r.stderr, (needle, r.stderr)
    assert r.stdout.splitlines()[1:] == [
        "  roadmap  queued   ok",
        "  lane     l: ",
        "  needs    real ask  — w  (no recommendation)",
    ]
    assert open(path, "rb").read() == raw  # show never writes
    shown = json.loads(iso.run("fleet-report", "show", "--name", mgr, "--json", check=0).stdout)
    assert shown["needs_human"] == [{"item": "real ask", "why": "w"}] and "host" not in shown
    # a merging write over the legacy file repairs it (warnings again), the good rows survive
    r = _set(iso, mgr, "--cooking", "back in business")
    assert "needs_human row 'plain string ask' has no `item` string, dropped" in r.stderr
    rep = _rep(iso, "legacy")
    assert fleetreport.validate(rep) == [] and rep["manager"] == mgr
    assert rep["roadmap"] == [{"item": "ok", "state": "queued"}]
    assert rep["lanes"] == [{"lane": "l", "agents": []}]
    assert rep["needs_human"][0]["item"] == "real ask" and rep["needs_human"][0]["agent"] == mgr
    assert "warning" not in _set(iso, mgr, "--cooking", "clean now").stderr
    # the remaining shapes, at the unit: a section that is not a list, an absent section
    rep = {"roadmap": "nope", "lanes": [{"lane": "l", "agents": ["ok"]}]}
    assert fleetreport.sanitize(rep) == ["roadmap was not a list ('nope'), cleared"]
    assert rep == {"roadmap": [], "lanes": [{"lane": "l", "agents": ["ok"]}]}
    rep = {
        "needs_human": [{"item": "a", "answer_type": "maybe"}, {"item": "b", "answer_type": "yn"}]
    }
    assert fleetreport.sanitize(rep) == ["needs_human 'a': answer_type 'maybe' read as ''"]
    assert [e["answer_type"] for e in rep["needs_human"]] == ["", "yn"]


def test_frp_checked_stamp_set_on_add_refreshed_only_by_relisting(iso):
    """`checked`: new row stamped; re-adding the item refreshes it; other writes do not."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    old = "2026-11-01T10:00:00Z"
    _set(
        iso, mgr, "--needs-human", "approve login=only USER", "--needs-human", "other ask",
        "--roadmap-add", "wall=blocked", "--roadmap-add", "side=active",
    )  # fmt: skip
    rep = _rep(iso, "social")
    assert all(len(n["checked"]) == 20 for n in rep["needs_human"])
    assert rep["roadmap"][0]["checked"] and "checked" not in rep["roadmap"][1]
    # age every stamp by hand (the file is a fixture here), then write something unrelated
    p = fleetreport.report_path(iso.cfg, "social")
    d = json.load(open(p))
    for n in d["needs_human"] + d["roadmap"][:1]:
        n["checked"] = old
    json.dump(d, open(p, "w"))
    _set(
        iso,
        mgr,
        "--cooking",
        "busy",
        "--needs-agent",
        "other ask=x-dev",
        "--needs-task",
        "other ask=t",
    )
    rep = _rep(iso, "social")
    assert [n["checked"] for n in rep["needs_human"]] == [
        old,
        old,
    ]  # unrelated writes never launder
    assert rep["roadmap"][0]["checked"] == old
    _set(iso, mgr, "--needs-human", "approve login")  # re-adding the same item = re-confirm
    _set(iso, mgr, "--roadmap-add", "wall")
    rep = _rep(iso, "social")
    assert rep["needs_human"][0]["checked"] != old and rep["needs_human"][1]["checked"] == old
    assert rep["needs_human"][0]["why"] == "only USER"  # the why is kept
    assert rep["roadmap"][0]["checked"] != old
    _set(iso, mgr, "--roadmap-add", "wall=active")  # unblocked: no checked at all
    assert "checked" not in _rep(iso, "social")["roadmap"][0]


def test_frp_check_flags_reconfirm_by_exact_text_even_with_equals(iso):
    """--needs-check / --roadmap-check match the WHOLE text, never split at '='.

    The stale-ask nudge names them; an item holding '=' used to add a junk row.
    """
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    old = "2026-11-01T10:00:00Z"
    _set(iso, mgr, "--needs-human", "seed", "--roadmap-add", "wall=blocked")
    p = fleetreport.report_path(iso.cfg, "social")
    d = json.load(open(p))
    d["needs_human"][0]["item"] = "Approve budget=5% for gate runs?"  # only a file/MCP holds '='
    for n in d["needs_human"] + d["roadmap"]:
        n["checked"] = old
    json.dump(d, open(p, "w"))
    _set(iso, mgr, "--needs-check", "Approve budget=5% for gate runs?", "--roadmap-check", "wall")
    rep = _rep(iso, "social")
    assert [n["item"] for n in rep["needs_human"]] == [
        "Approve budget=5% for gate runs?"
    ]  # no junk row
    assert rep["needs_human"][0]["checked"] != old and rep["roadmap"][0]["checked"] != old
    assert "why" not in rep["needs_human"][0]  # nothing else changed


def test_frp_checked_legacy_row_falls_back_to_since(iso):
    """A row written before the field carries its `since` as its check time, not now."""
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    p = fleetreport.report_path(iso.cfg, "social")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(
        {"v": 1, "fleet": "social", "manager": mgr, "host": "h", "ts": "2026-11-01T00:00:00Z",
         "needs_human": [{"item": "legacy", "since": "2026-11-01T00:00:00Z"}]},
        open(p, "w"),
    )  # fmt: skip
    _set(iso, mgr, "--cooking", "x")
    assert _rep(iso, "social")["needs_human"][0]["checked"] == "2026-11-01T00:00:00Z"


def _seed_long(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    long_item = "Pick orgs for the new supabase-security-review project: " + "x" * 120
    _set(
        iso, mgr, "--needs-human", long_item, "--needs-human", "Pick orgs for the second project",
        "--roadmap-add", "wall v2=blocked", "--roadmap-add", "wall v3=blocked",
        "--lane", "scrape:a:doing",
    )  # fmt: skip
    p = fleetreport.report_path(iso.cfg, "social")
    d = json.load(open(p))
    for n in d["needs_human"] + d["roadmap"]:
        n["checked"] = "2026-11-01T10:00:00Z"
    json.dump(d, open(p, "w"))
    return mgr, long_item


def test_frp_check_accepts_unambiguous_prefix_and_hash_id(iso):
    """The stale-ask nudge used to quote a text SHORTENED by the dash: it matched nothing and
    `set` still said applied. Any unique prefix, or `#<id>`, now names the row."""
    mgr, long_item = _seed_long(iso)
    old = "2026-11-01T10:00:00Z"
    _set(iso, mgr, "--needs-check", long_item[:90])  # what a shortened nudge carries
    rep = _rep(iso, "social")
    assert rep["needs_human"][0]["item"] == long_item and rep["needs_human"][0]["checked"] != old
    assert rep["needs_human"][1]["checked"] == old  # only the named row was stamped
    _set(iso, mgr, "--needs-check", "#" + fleetreport.item_id("Pick orgs for the second project"))
    assert _rep(iso, "social")["needs_human"][1]["checked"] != old
    _set(iso, mgr, "--roadmap-check", "wall v2")  # exact text wins even though 'wall v' is shared
    rep = _rep(iso, "social")
    assert rep["roadmap"][0]["checked"] != old and rep["roadmap"][1]["checked"] == old
    _set(iso, mgr, "--needs-done", long_item[:60])  # -done / -drop take the same tokens
    assert [n["item"] for n in _rep(iso, "social")["needs_human"]] == [
        "Pick orgs for the second project"
    ]
    _set(iso, mgr, "--roadmap-drop", "wall v3")
    assert [r["item"] for r in _rep(iso, "social")["roadmap"]] == ["wall v2"]


def test_frp_check_done_drop_that_match_nothing_or_many_are_errors(iso):
    mgr, _long = _seed_long(iso)
    p = fleetreport.report_path(iso.cfg, "social")
    before = open(p).read()
    for flag in ("--needs-check", "--needs-done", "--roadmap-check", "--roadmap-drop",
                 "--roadmap-done", "--lane-done"):  # fmt: skip
        r = _set(iso, mgr, flag, "Pick orgz for the new", check=EXIT_USAGE)
        assert "matches nothing" in r.stderr and "nothing was changed" in r.stderr, flag
    r = _set(iso, mgr, "--needs-check", "Pick orgs for the new supabse", check=EXIT_USAGE)
    assert "Pick orgs for the new supabase-security-review" in r.stderr  # close candidates
    assert "#" + fleetreport.item_id("Pick orgs for the second project") in r.stderr
    r = _set(iso, mgr, "--needs-check", "Pick orgs", check=EXIT_USAGE)  # two rows share it
    assert "ambiguous" in r.stderr and "2 rows" in r.stderr and "#" in r.stderr
    r = _set(iso, mgr, "--roadmap-check", "wall", check=EXIT_USAGE)
    assert "ambiguous" in r.stderr
    assert open(p).read() == before  # an error writes nothing


def test_frp_done_in_the_same_call_as_its_add_still_works(iso):
    mgr = iso.name("mgr")
    iso.write_mapping(mgr, uuid="u-mgr", fleet="social")
    _set(iso, mgr, "--roadmap-add", "ship it", "--roadmap-done", "ship it")
    assert _rep(iso, "social")["roadmap"] == [{"item": "ship it", "state": "done"}]
    _set(iso, mgr, "--roadmap-check", "ship")  # a done row is still a row; no match error


def test_frp_item_id_is_pinned_to_the_dash_hash():
    """dash/app.py `_item_id` is sha1(text)[:8] too (its test pins the same vector)."""
    assert fleetreport.item_id("abc") == "a9993e36"


def test_frp_pick_item_and_compose_in_process():
    """The resolver in-process (the CLI tests above run it in a subprocess)."""
    import pytest

    from cct.errors import CctError

    items = ["alpha one", "alpha two", "beta"]
    assert fleetreport.pick_item(items, "beta", "--x", "s") == "beta"
    assert fleetreport.pick_item(items, "alpha t", "--x", "s") == "alpha two"
    assert fleetreport.pick_item(items, "#" + fleetreport.item_id("beta"), "--x", "s") == "beta"
    with pytest.raises(CctError, match="ambiguous"):
        fleetreport.pick_item(items, "alpha", "--x", "s")
    with pytest.raises(CctError, match="matches nothing") as e:
        fleetreport.pick_item(items, "alpah", "--x", "s")
    assert "alpha one" in str(e.value)
    with pytest.raises(CctError, match="is empty"):
        fleetreport.pick_item([], "x", "--x", "s")
    with pytest.raises(CctError, match="matches nothing"):
        fleetreport.pick_item(items, "#", "--x", "s")  # a bare '#' is text, not an id
    prev = {"needs_human": [{"item": "a long ask", "since": "2026-11-01T00:00:00Z"}]}
    rep, _w = fleetreport.compose(prev, "f", "m", "h", None, needs_check=["a lo"])
    assert rep["needs_human"][0]["item"] == "a long ask"
    with pytest.raises(CctError, match="--lane-done"):
        fleetreport.compose({}, "f", "m", "h", None, lane_done=["nope"])


def _family(iso):
    """`infra` with the sub-fleet `home-infra` (its card held by `sub`, last written elsewhere)."""
    for fleet in ("infra", "home-infra", "other"):
        orgs.add_fleet(iso.cfg, "Org-ops", fleet, create_org=True)
    orgs.set_parent(iso.cfg, "home-infra", "infra")
    boss, sub = iso.name("infra-master"), iso.name("home-manager")
    for who, fleet, role in ((boss, "infra", "master"), (sub, "home-infra", "manager")):
        iso.write_mapping(who, uuid="u-" + who, fleet=fleet)
        mapping.set_fields(iso.cfg, who, role=role)
    _put(iso, sub, "SECRET-ROW")
    card = _rep(iso, "home-infra")
    write_json_atomic(fleetreport.report_path(iso.cfg, "home-infra"), {**card, "host": "elsewhere"})
    return boss, sub


def _put(iso, who, text, fleet="home-infra"):
    fleetreport.set_report(iso.cfg, World(iso.cfg), cooking=text, name=who, fleet=fleet)


def test_frp_40_a_parent_fleets_manager_writes_the_sub_card_and_takes_nothing(iso):
    boss, sub = _family(iso)
    _put(iso, boss, "from the parent")
    card = _rep(iso, "home-infra")
    assert (card["cooking"], card["manager"], card["host"]) == ("from the parent", sub, "elsewhere")
    _put(iso, sub, "the holder carries on")
    # the grant ends with the link, and with the role: the parent never became the holder
    orgs.set_parent(iso.cfg, "home-infra")
    with pytest.raises(CctError, match="belongs to"):
        _put(iso, boss, "no link")
    orgs.set_parent(iso.cfg, "home-infra", "infra")
    mapping.set_fields(iso.cfg, boss, role="dev")
    with pytest.raises(CctError, match="not a manager"):
        _put(iso, boss, "no role")
    _put(iso, sub, "still the holder")
    assert _rep(iso, "home-infra")["manager"] == sub


def test_frp_41_no_stored_role_no_link_or_the_wrong_direction_is_refused(iso):
    boss, sub = _family(iso)
    repo = iso.name("repo")
    like, worker, peer = (iso.name(n) for n in ("x-master", "worker", "peer-master"))
    for who, fleet in ((like, "infra"), (worker, "home-infra"), (peer, "other")):
        iso.write_mapping(who, uuid="u-" + who, fleet=fleet)
    mapping.set_fields(iso.cfg, peer, role="master")  # a stored role, but no parent of home-infra
    # the registry role a name alone gives: enough for its own fleet, nothing for a sub-fleet
    registry.upsert(iso.cfg, repo, like, fleet="infra")
    assert fleetreport._caller_role(iso.cfg, like) == "master"
    for who in (like, worker, peer, iso.name("nobody-master")):
        with pytest.raises(CctError, match=r"belongs to|carries no fleet"):
            _put(iso, who, "taken")
    _put(iso, boss, "boss card", fleet="infra")
    with pytest.raises(CctError, match="belongs to"):  # a sub-fleet never writes its parent's
        _put(iso, sub, "upwards", fleet="infra")
    assert _rep(iso, "home-infra")["cooking"] == "SECRET-ROW"
    assert _rep(iso, "infra")["cooking"] == "boss card"


@pytest.mark.parametrize("private", ["home-infra", "infra"])
def test_frp_42_no_grant_when_either_side_is_private(iso, human_caller, private):
    boss, _sub = _family(iso)
    assert dbcli.cmd_org(iso.cfg, ["set-private", "Org-ops", "--fleet", private, "on"]) == 0
    with pytest.raises(CctError, match="belongs to") as e:
        _put(iso, boss, "read me back")
    assert "SECRET-ROW" not in str(e.value)
    assert _rep(iso, "home-infra")["cooking"] == "SECRET-ROW"


def test_frp_43_an_import_gets_no_parent_grant(iso, monkeypatch):
    boss, _sub = _family(iso)
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: boss)
    with pytest.raises(CctError, match="belongs to"):
        fleetreport.refuse_import(iso.cfg, ["home-infra"])


def _fleet_of(iso, *roles):
    """One mapping in `home-infra` per role ('' = none), each with a manager's registry row."""
    names = []
    for i, role in enumerate(roles):
        who = iso.name(f"a{i}")
        iso.write_mapping(
            who, uuid=f"u-{i}", fleet="home-infra", **({"role": role} if role else {})
        )
        registry.upsert(iso.cfg, iso.name("repo"), who, fleet="home-infra", role="manager")
        names.append(who)
    return names


def _card(iso):
    return _rep(iso, "home-infra")


def test_frp_50_two_writers_in_turn_never_move_the_manager_from_the_stored_one(iso):
    boss, other = _fleet_of(iso, "manager", "")
    for who in (other, boss, other):
        _put(iso, who, who)
        assert _card(iso)["manager"] == boss
        assert _card(iso).get("updated_by") == (None if who == boss else who)


@pytest.mark.parametrize("roles", [("", ""), ("manager", "lead")])
def test_frp_51_none_or_several_stored_managers_keep_the_holder(iso, roles):
    first, second = _fleet_of(iso, *roles)
    _put(iso, first, "one")
    _put(iso, second, "two")
    assert (_card(iso)["manager"], _card(iso)["updated_by"]) == (first, second)


def test_frp_52_a_holder_that_is_gone_is_replaced_and_an_archived_manager_does_not_count(iso):
    first, second, third = _fleet_of(iso, "", "", "")
    _put(iso, first, "one")
    iso.write_mapping(first, uuid="u-0", fleet="lab")  # left the fleet
    _put(iso, second, "two")
    assert _card(iso)["manager"] == second
    mapping.set_fields(iso.cfg, third, role="manager")
    mapping.set_fields(iso.cfg, third, archive={"state": "archived"})
    _put(iso, second, "three")
    assert _card(iso)["manager"] == second


def test_frp_53_a_role_taken_away_keeps_the_holder_and_a_roleless_starter_loses_it(iso):
    boss, plain = _fleet_of(iso, "", "")
    iso.write_mapping(plain, uuid="u-1", fleet="home-infra")
    registry.upsert(iso.cfg, iso.name("repo"), plain, fleet="home-infra", role="scraper")
    mapping.set_fields(iso.cfg, plain, role="scraper")
    _put(iso, boss, "one")
    mapping.set_fields(iso.cfg, boss, role="manager")
    mapping.set_fields(iso.cfg, boss, role="")
    _put(iso, boss, "two")
    assert _card(iso)["manager"] == boss
    with pytest.raises(CctError, match="not a manager"):
        _put(iso, plain, "no")


def test_frp_54_a_holder_on_another_host_stays_unless_this_hosts_one_manager_writes(iso):
    boss, other = _fleet_of(iso, "", "")
    _put(iso, other, "start")
    path = fleetreport.report_path(iso.cfg, "home-infra")
    rep = {**_card(iso), "manager": "far-away", "host": "elsewhere"}
    with open(path, "w") as fh:
        json.dump(rep, fh)
    registry.upsert(iso.cfg, iso.name("repo"), boss, fleet="home-infra", role="manager")
    _put(iso, boss, "a registry row is not enough")
    card = _card(iso)
    assert (card["manager"], card["host"]) == ("far-away", "elsewhere")
    mapping.set_fields(iso.cfg, boss, role="manager")
    _put(iso, boss, "now")
    assert (_card(iso)["manager"], _card(iso)["host"]) == (boss, platform.node())


def test_frp_55_a_new_ask_is_the_askers_and_an_old_one_keeps_its_owner(iso):
    boss, other = _fleet_of(iso, "manager", "")
    set_ = lambda who, item: fleetreport.set_report(  # noqa: E731
        iso.cfg, World(iso.cfg), needs=[(item, "w")], name=who, fleet="home-infra"
    )
    set_(boss, "a")
    set_(other, "b")
    assert [(e["item"], e["agent"]) for e in _card(iso)["needs_human"]] == [
        ("a", boss),
        ("b", other),
    ]
    assert "owns open needs-human item 'b'" in (reaper.needs_human_block(iso.cfg, other) or "")


def test_frp_56_updated_by_is_hidden_once_private_and_a_bad_one_is_refused(iso, monkeypatch):
    boss, other = _fleet_of(iso, "manager", "")
    _put(iso, other, "x")
    assert "updated by " + other in fleetreport.render(fleetreport.show(iso.cfg, "home-infra")[0])
    monkeypatch.setattr(privacy, "is_private", lambda _c, n: n == other)
    assert "updated_by" not in fleetreport.show(iso.cfg, "home-infra")[0]
    problems = fleetreport.validate({**_card(iso), "updated_by": "Not A Name"})
    assert any("updated_by" in p for p in problems)


def test_frp_57_a_write_goes_on_when_the_card_cannot_be_read_first(iso, monkeypatch):
    who = iso.name("solo")
    iso.write_mapping(who, uuid="u-s", fleet="home-infra")
    sent = {}

    def no_card(cfg, fleet):
        raise CctError("no replica", EXIT_FAILED)

    monkeypatch.setattr(fleetreport, "show", no_card)
    monkeypatch.setattr(db, "enabled", lambda _c, store=None: store == "fleet_reports")
    monkeypatch.setattr(
        dbreports, "set_report", lambda _c, _f, m, h, _ts, p: sent.update(m=m, p=p) or ("", {}, [])
    )
    monkeypatch.setattr(fleetreport, "_refuse_other_writer", lambda *_a: None)
    _put(iso, who, "x")
    assert sent["m"] == who and "updated_by" not in sent["p"]
    with pytest.raises(CctError, match="no replica"):  # an outsider writes nothing unread
        fleetreport.set_report(iso.cfg, World(iso.cfg), cooking="y", name=who, fleet="lab")
    with pytest.raises(CctError, match="asker must be an agent name"):
        fleetreport.compose({}, "f", "m", "h", None, asker="Not A Name")


def test_frp_58_a_writer_from_outside_never_becomes_the_holder_of_a_gone_one(iso):
    card = {"manager": "long-gone", "host": platform.node()}
    pair = fleetreport._address(iso.cfg, card, "home-infra", "outsider", False)
    assert pair == ("long-gone", platform.node())
