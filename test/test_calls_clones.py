"""A voice clone's identity (plugins/calls/clones.py): `cct calls adopt --of <master>`.

A throwaway HOME and CCT_DIR, a tmux socket with no server. Nothing here starts an engine.
"""

import json
import os

import pytest

from cct import headless, isolation, orgs, privacy, registry
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError
from cct.jsonio import write_json_atomic
from plugins.calls import clones, summary, switch

MASTER, CLONE = "web-master", "web-master-voice"


@pytest.fixture
def human(monkeypatch):
    """What the human check says: "" is the human."""
    says = {"why": ""}
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg, _proof=None: says["why"])
    monkeypatch.setattr(isolation, "_not_human", lambda _cfg: says["why"])
    return says


@pytest.fixture
def private(monkeypatch):
    """The private fleets; a test changes the set, then calls privacy.reset()."""
    fleets = set()
    monkeypatch.setattr(privacy, "_fleets", lambda _cfg: frozenset(fleets))
    return fleets


@pytest.fixture
def cfg(tmp_path, human, private):
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": str(tmp_path / "profile"),
            "CCT_HOST": "here",
            "CCT_HUMAN": "alex",
            "CCT_TMUX_SOCKET": "cct-test-calls-clones-no-server",
        }
    )
    orgs.add_fleet(c, "Org", "web", create_org=True)
    orgs.add_fleet(c, "Org", "hush")
    os.makedirs(os.path.join(c.agent_root, "p"))
    _agent(c, MASTER)
    privacy.reset()
    yield c
    privacy.reset()


def _agent(cfg, name, fleet="web", ident="u-1", **more):
    rec = {"name": name, "fleet": fleet, "uuid": ident, "cwd": "", "project": "p"}
    rec.update({"role": "master", **more})
    write_json_atomic(mapping_mod.path(cfg, name), rec)


def _adopt(cfg, master=MASTER):
    return switch.command(cfg, ["adopt", "--of", master])


def _refused(call, words):
    with pytest.raises(CctError, match=words) as e:
        call()
    assert e.value.exit_code == EXIT_BLOCKED


def _bindings(cfg):
    path = os.path.join(cfg.cct_dir, "calls-clones", CLONE, "identity.jsonl")
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f]


def _audits(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as f:
        return [r for r in map(json.loads, f) if r["verb"] == "calls-adopt"]


def test_the_press_registers_a_pane_less_clone_with_no_role(cfg, capsys):
    assert _adopt(cfg) == 0
    m = mapping_mod.load(cfg, CLONE)
    assert headless.is_headless(m) and (m["fleet"], m["project"]) == ("web", "p")
    assert not m.get("role") and not m.get("uuid")
    assert f"cct calls: {CLONE} is registered, in fleet web" in capsys.readouterr().out
    (row,) = _bindings(cfg)
    assert (row["master"], row["fleet"]) == ("u-1", "web")
    assert clones.check(cfg, CLONE) == MASTER
    assert [a["verdict"] for a in _audits(cfg)] == ["ok"]
    assert _adopt(cfg) == 0 and len(_bindings(cfg)) == 1  # a second press changes nothing


@pytest.mark.parametrize(
    "who", [{"role": "lead"}, {"role": "co-manager"}, {"role": "", "tags": ["role-researcher"]}]
)
def test_who_else_has_a_clone(cfg, who):
    _agent(cfg, MASTER, **who)
    assert _adopt(cfg) == 0


def test_private_unknown_and_unfit_get_one_answer(cfg, private):
    _agent(cfg, "hush-master", fleet="hush", ident="u-2")
    _agent(cfg, "web-dev", ident="u-3", role="dev")
    _agent(cfg, "no-project", ident="u-4", project="")
    _agent(cfg, "no-org", ident="u-5", fleet="nowhere")
    private.add("hush")
    privacy.reset()
    for name in ("hush-master", "nobody", "web-dev", "no-project", "no-org"):
        _refused(lambda n=name: _adopt(cfg, n), f"^{clones.NOBODY}$")
        assert mapping_mod.load(cfg, name + "-voice") is None
    assert not os.path.exists(os.path.join(cfg.cct_dir, "calls-clones"))


def test_an_agent_makes_no_clone(cfg, human):
    human["why"] = "an agent"
    _refused(lambda: _adopt(cfg), "only the human")
    assert mapping_mod.load(cfg, CLONE) is None
    assert [a["verdict"] for a in _audits(cfg)] == ["refused"]


@pytest.mark.parametrize("held", ["paned", "call-with-no-record", "roster", "archived-paned"])
def test_a_name_that_is_held_is_never_taken(cfg, held):
    if held == "paned":
        _agent(cfg, CLONE, ident="u-7")
    elif held == "call-with-no-record":
        _agent(cfg, CLONE, ident="", kind="call")
    elif held == "roster":
        registry.upsert(cfg, "p", CLONE, fleet="web", project="p", session_id="u-7")
    else:
        _agent(cfg, CLONE, ident="u-7")
        mapping_mod.archive_mapping(cfg, CLONE, check=lambda *a, **k: None)
    before = mapping_mod.load_archived(cfg, CLONE) or mapping_mod.load(cfg, CLONE)
    _refused(lambda: _adopt(cfg), "taken")
    assert (mapping_mod.load_archived(cfg, CLONE) or mapping_mod.load(cfg, CLONE)) == before


def test_an_archived_clone_stays_archived(cfg):
    _adopt(cfg)
    mapping_mod.archive_mapping(cfg, CLONE, check=lambda *a, **k: None)
    _refused(lambda: _adopt(cfg), "was archived")


def test_a_new_session_is_bound_anew_and_said_once(cfg):
    _adopt(cfg)
    _agent(cfg, MASTER, ident="u-9")
    _refused(lambda: clones.check(cfg, CLONE), "press again")
    _refused(lambda: _adopt(cfg), "press again")
    assert [r["master"] for r in _bindings(cfg)] == ["u-1", "u-9"]  # the old row stays
    assert _adopt(cfg) == 0 and clones.check(cfg, CLONE) == MASTER


def test_a_master_that_changed_fleet_is_bound_anew_without_a_word(cfg):
    orgs.add_fleet(cfg, "Org", "app")
    _adopt(cfg)
    _agent(cfg, MASTER, fleet="app")
    assert _adopt(cfg) == 0
    assert [r["fleet"] for r in _bindings(cfg)] == ["web", "app"]


def test_check_refuses_what_no_longer_holds(cfg, private):
    for name in (CLONE, MASTER, "nobody-voice"):
        _refused(lambda n=name: clones.check(cfg, n), clones.NOBODY)
    _adopt(cfg)
    private.add("web")
    privacy.reset()
    _refused(lambda: clones.check(cfg, CLONE), clones.NOBODY)
    _refused(lambda: _adopt(cfg), clones.NOBODY)


def test_a_private_clone_of_a_public_master_is_refused(cfg, private):
    orgs.add_fleet(cfg, "Org", "app")
    _adopt(cfg)
    _agent(cfg, MASTER, fleet="app")  # the clone itself stays in web
    private.add("web")
    privacy.reset()
    _refused(lambda: clones.check(cfg, CLONE), clones.NOBODY)
    _refused(lambda: _adopt(cfg), "taken")


def test_broken_binding_rows_are_skipped(cfg):
    _adopt(cfg)
    path = os.path.join(cfg.cct_dir, "calls-clones", CLONE, "identity.jsonl")
    with open(path, "a", encoding="utf-8") as f:
        f.write('torn {\n[1]\n{"master": "", "fleet": "web"}\n{"master": "u-8"}\n')
    assert clones.binding(cfg, CLONE)["master"] == "u-1"


@pytest.mark.parametrize("planted", ["fifo", "link", "folder"])
def test_what_is_no_plain_file_is_not_read(cfg, tmp_path, planted):
    _adopt(cfg)
    folder = os.path.join(cfg.cct_dir, "calls-clones", CLONE)
    path = os.path.join(folder, "identity.jsonl")
    os.rename(path, tmp_path / "real")
    if planted == "fifo":
        os.mkfifo(path)
    elif planted == "link":
        os.symlink(tmp_path / "real", path)
    else:
        os.mkdir(path)
    assert clones.binding(cfg, CLONE) is None
    _refused(lambda: clones.check(cfg, CLONE), clones.NOBODY)
    assert summary.lines(os.path.join(folder, "summary.jsonl")) == []


def test_a_file_that_cannot_be_opened_is_not_called_empty(cfg):
    _adopt(cfg)
    os.chmod(os.path.join(cfg.cct_dir, "calls-clones", CLONE, "identity.jsonl"), 0)
    with pytest.raises(PermissionError):
        clones.binding(cfg, CLONE)


def test_a_registration_that_fails_is_audited(cfg, monkeypatch):
    def refuse(*_a, **_k):
        raise CctError("no", EXIT_BLOCKED)

    monkeypatch.setattr(headless, "register", refuse)
    _refused(lambda: _adopt(cfg), "no")
    assert [a["verdict"] for a in _audits(cfg)] == ["failed"]


def test_usage(cfg):
    with pytest.raises(CctError, match="usage: cct calls adopt") as e:
        switch.command(cfg, ["adopt", "--of"])
    assert e.value.exit_code == EXIT_USAGE


# ---- what cct answers the dash for a clone (`cct calls tool --as`, brief.py)
def _as(cfg, capsys, tool, args=None, clone=CLONE):
    capsys.readouterr()
    argv = ["tool", "--as", clone, tool, json.dumps(args or {})]
    assert switch.command(cfg, argv) == 0
    return json.loads(capsys.readouterr().out)


def _rows(cfg, name, *rows):
    folder = os.path.join(cfg.cct_dir, "calls-clones", CLONE)
    with open(os.path.join(folder, name), "a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def _summary(kind, text, by=MASTER, fleet="web", ident="u-1", ts=1000):
    return {"ts": ts, "by": by, "kind": kind, "text": text, "fleet": fleet, "master": ident}


def _note(call, asked, fleet="web", ident="u-1"):
    row = {"ev": "note", "call": call, "ts": 1000, "by": "agent", "asked": [asked]}
    return {**row, "fleet": fleet, "master": ident}


def test_cct_answers_a_clone_only_while_its_binding_holds(cfg, capsys, private):
    assert _as(cfg, capsys, "check") == {"error": clones.NOBODY}
    _adopt(cfg)
    got = _as(cfg, capsys, "check")
    folder = os.path.join(cfg.cct_dir, "calls-clones", CLONE)
    assert got == {"master": MASTER, "id": "u-1", "fleet": "web", "folder": folder}
    assert cfg.child_env()["CCT_SEND_ORIGIN"] == CLONE
    orgs.add_fleet(cfg, "Org", "app")
    _agent(cfg, MASTER, fleet="app")  # the same session, moved
    for tool in ("check", "brief", "memory", "replies"):
        assert _as(cfg, capsys, tool) == {"error": clones.CHANGED}
    _agent(cfg, MASTER)
    private.add("web")
    privacy.reset()
    assert _as(cfg, capsys, "brief") == {"error": clones.NOBODY}


def test_the_brief_of_a_clone_has_only_what_may_be_served(cfg, capsys, private):
    _adopt(cfg)
    private.add("hush")
    _rows(
        cfg,
        "summary.jsonl",
        _summary("full", "the plan"),
        _summary("update", "u" * 4000, ts=1001),
        _summary("update", "newest " + "n" * 3000, by="human", ts=1002),
        _summary("update", "private words", fleet="hush", ts=1003),
        _summary("update", "another session", ident="u-0", ts=1004),
        *(_summary("starter", f"s{n}", by="human", ts=1005) for n in range(12)),
    )
    call = "a" * 16
    _rows(
        cfg,
        "notes.jsonl",
        _note("b" * 16, "mine"),
        _note("c" * 16, "of a private fleet", fleet="hush"),
        _note("d" * 16, "of another session", ident="u-0"),
        {"ev": "note", "call": "e" * 16, "ts": 1000, "asked": ["no fleet"], "master": "u-1"},
    )
    data = _as(cfg, capsys, "brief", {"call": call})["data"]
    said = json.dumps(data)
    assert "private" not in said and "another session" not in said and "no fleet" not in said
    assert data["summary"]["text"] == "the plan" and data["summary"]["by"] == "the master"
    assert [u["text"][:6] for u in data["updates"]] == ["newest"]
    assert data["updates"][0]["by"] == "not the master (human)"
    assert (data["older_updates"], data["how_to_read_older"]) == (1, "call_brief with page 2")
    assert len(data["starters"]) == 10 and data["older_starters"] == 2
    assert [n["note"] for n in data["memory"]["last_notes"]] == ["asked: mine"]
    assert _as(cfg, capsys, "memory", {"call": call})["last_notes"] == data["memory"]["last_notes"]
    second = _as(cfg, capsys, "brief", {"page": 2})["data"]
    assert [u["text"][:2] for u in second["updates"]] == ["uu"]
    assert second == {"updates": second["updates"], "older_updates": 0}
    assert _as(cfg, capsys, "brief", {"page": 3})["data"] == {"updates": [], "older_updates": 0}


def test_a_clone_without_a_summary_says_so(cfg, capsys):
    _adopt(cfg)
    data = _as(cfg, capsys, "brief")["data"]
    assert (data["summary"], data["updates"], data["starters"]) == ("none written yet", [], [])


def test_a_clone_reads_its_own_inbox_and_the_report_readers(cfg, capsys):
    _adopt(cfg)
    headless.store(cfg, CLONE, MASTER, "for the clone, " + "long " * 200)
    (reply,) = _as(cfg, capsys, "replies")["replies"]
    assert reply["text"].startswith("for the clone")
    rest = _as(cfg, capsys, "reply_more", {"id": reply["id"], "offset": 400})
    assert rest["offset"] == 400
    assert "fleets" in _as(cfg, capsys, "fleet_overview")


def test_a_clone_has_no_role_and_no_role_tag_of_its_master(cfg):
    _agent(cfg, MASTER, tags=["role-master"])
    _adopt(cfg)
    orgs.add_fleet(cfg, "Org", "app")
    _agent(cfg, MASTER, fleet="app", tags=["role-master"])  # and after a rebind
    _adopt(cfg)
    m = mapping_mod.load_listing(cfg, CLONE)
    assert not m.get("role")
    assert not [t for t in m.get("tags") or [] if t.startswith("role-")]


def test_as_wants_a_name_and_a_known_question(cfg):
    for argv in (["--as"], ["--as", CLONE, "shell", "{}"], ["check", "{}"]):
        with pytest.raises(CctError, match="usage: cct calls tool"):
            switch.command(cfg, ["tool", *argv])
