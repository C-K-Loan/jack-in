"""INX — typed inbox items (#61): ask / review / hard / fyi records, the ONE human channel.

An item is a RECORD under inbox-items/, not a reason-string segment: a re-stamp cannot drop it,
`cct inbox` lists it first, the dash reads the same files, and `send-human` posts an fyi instead
of piping a hook or relaying over ssh (both legs are gone with this unit).
"""

from __future__ import annotations

import io
import json
import os

import pytest

from cct import cli, items, messaging, provenance, status
from cct.errors import EXIT_BLOCKED, EXIT_USAGE, CctError
from cct.resolve import World


def _items(iso):
    d = iso.cfg.inbox_items_dir
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def test_inx_01_post_writes_one_record_per_kind_and_the_listing_shows_them_first(iso):
    name = iso.name("asker")
    iso.write_mapping(name, uuid="u-asker", fleet="fl")
    ids = {}
    for flag, kind in (("--q", "q"), ("--review", "review"), ("--fyi", "fyi")):
        r = iso.run("inbox", "post", flag, f"{kind} text", "--name", name, check=0)
        ids[kind] = r.stdout.strip()
        assert ids[kind].startswith(kind + "-") and f"posted {ids[kind]}" in r.stderr
    recs = {r["kind"]: r for r in items.rows(iso.cfg)}
    assert set(recs) == {"q", "review", "fyi"}
    rec = recs["q"]
    assert rec["from"] == name and rec["identifier"] == "u-asker" and rec["fleet"] == "fl"
    assert rec["host"] == iso.cfg.host_label and rec["hostname"]
    assert rec["status"] == "open" and rec["on"] == "human" and rec["artifacts"] == []
    assert list(rec) == [
        "v",
        "id",
        "kind",
        "from",
        "identifier",
        "fleet",
        "host",
        "hostname",
        "text",
        "artifacts",
        "on",
        "status", "answer", "ts", "closed_ts",
    ]  # fmt: skip
    # the listing: typed items first, then the (empty) segment section — own items by default
    r = iso.run("inbox", "--name", name, check=0)
    assert "3 open typed item(s)" in r.stdout and r.stdout.index("Q ") < r.stdout.index("no open")
    for kind in ("Q", "REVIEW", "FYI"):
        assert f"  {kind:<8} {name}" in r.stdout
    # another poster's items are not "yours", but are in --all
    other = iso.name("other")
    iso.write_mapping(other, uuid="u-other")
    iso.run("inbox", "post", "--fyi", "theirs", "--name", other, check=0)
    assert "3 open typed" in iso.run("inbox", "--name", name, check=0).stdout
    assert "4 open typed" in iso.run("inbox", "--all", check=0).stdout
    # --json carries both halves
    j = json.loads(iso.run("inbox", "--all", "--json", check=0).stdout)
    assert [i["id"] for i in j["items"]] == [i["id"] for i in items.rows(iso.cfg)]
    assert j["segments"] == []


def test_inx_02_a_hard_item_sets_the_poster_blocked_so_badge_and_item_agree(iso):
    name = iso.name("stuck")
    iso.write_mapping(name, uuid="u-stuck")
    iso.run(
        "inbox", "post", "--hard", "need the shop login", "--on", "human", "--name", name, check=0
    )
    rec = status.record(iso.cfg, name, "u-stuck")
    assert rec["state"] == "blocked" and rec["reason"] == "HARD: need the shop login"
    assert rec.get("waiting_on") == "human" or rec.get("on") == "human"
    # the listing shows the typed item AND the segment the state carries (same fact, two views)
    out = iso.run("inbox", "--name", name, check=0).stdout
    assert "HARD     " in out and "1 open typed item(s)" in out and "1 open item(s)" in out
    # an --on outside the enum, an empty text, an over-long text: usage refusals, nothing written
    before = len(_items(iso))
    for argv in (
        ["inbox", "post", "--hard", "x", "--on", "mars", "--name", name],
        ["inbox", "post", "--q", "   ", "--name", name],
        ["inbox", "post", "--q", "x" * (items.TEXT_MAX + 1), "--name", name],
        ["inbox", "post", "no kind flag", "--name", name],
        ["inbox", "post", "--q", "--fyi", "two kinds", "--name", name],
        ["inbox", "post", "--q", "valueless", "--on", "--name", name],
        ["inbox", "post", "--q", "valueless", "--name", name, "--on"],
        ["inbox", "post", "--q", "nobody"],  # no identity: the ladder refuses, names the verb
        ["inbox", "--bogus"],
    ):
        r = iso.run(*argv, check=None)
        assert r.returncode == EXIT_USAGE, (argv, r.stderr)
    assert len(_items(iso)) == before
    assert "inbox post" in iso.run("inbox", "post", "--q", "nobody", check=None).stderr


def test_inx_03_artifacts_are_absolute_local_paths_capped_at_eight(iso):
    name = iso.name("artist")
    iso.write_mapping(name, uuid="u-art")
    shot = os.path.join(iso.state_dir, "shot.png")
    r = iso.run(
        "inbox", "post", "--review", "look at the wall", "--artifact", shot, "--artifact",
        "/tmp/x.md", "--name", name, "--json", check=0,
    )  # fmt: skip
    rec = json.loads(r.stdout)
    assert rec["artifacts"] == [shot, "/tmp/x.md"] and rec["kind"] == "review"
    assert "[2 artifact(s)]" in iso.run("inbox", "--name", name, check=0).stdout
    for bad in ("relative/path.png", "", "/has\x00nul"):
        with pytest.raises(CctError, match="absolute local path"):
            items.post(iso.cfg, World(iso.cfg), "fyi", "t", artifacts=[bad], name=name)
    nine = [f"/a{i}" for i in range(9)]
    with pytest.raises(CctError, match="at most 8"):
        items.post(iso.cfg, World(iso.cfg), "fyi", "t", artifacts=nine, name=name)


def test_inx_04_done_closes_once_answered_or_done_and_the_listing_drops_it(iso):
    name = iso.name("closer")
    iso.write_mapping(name, uuid="u-close")
    q = iso.run("inbox", "post", "--q", "merge order?", "--name", name, check=0).stdout.strip()
    f = iso.run("inbox", "post", "--fyi", "shipped", "--name", name, check=0).stdout.strip()
    r = iso.human_done(q, "--answer", "RC first", "--json")
    rec = json.loads(r.stdout)
    assert rec["status"] == "answered" and rec["answer"] == "RC first" and rec["closed_ts"]
    assert rec["closed_by"] == "human"
    assert "is done" in iso.human_done(f).stderr
    assert items.rows(iso.cfg) == [] and len(items.rows(iso.cfg, open_only=False)) == 2
    # closing twice is idempotent: the second caller wanted the same thing (no rc, no rewrite)
    first = json.load(open(os.path.join(iso.cfg.inbox_items_dir, q + ".json")))
    assert items.done(iso.cfg, q, answer="later") == first
    # an unknown id, a path-shaped id: usage, and nothing outside the items dir is touched
    for bad in ("q-nope", "../escape", "q-000000/../../x"):
        assert iso.run("inbox", "done", bad, check=None).returncode == EXIT_USAGE
    assert iso.run("inbox", "done", check=None).returncode == EXIT_USAGE
    # a corrupt record is skipped by the listing, never a crash
    with open(os.path.join(iso.cfg.inbox_items_dir, "fyi-bad.json"), "w") as fh:
        fh.write("{not json")
    assert items.rows(iso.cfg, open_only=False) and iso.run("inbox", "--all", check=0)
    assert items.rows(iso.cfg) == [] and items.render([]) == ""


def test_inx_07_only_the_poster_or_the_human_closes_an_item(iso, monkeypatch):
    name, other = iso.name("poster"), iso.name("other")
    iso.write_mapping(name, uuid="u-poster")
    iso.write_mapping(other, uuid="u-other")
    q, q2 = (
        iso.run("inbox", "post", "--q", t, "--name", name, check=0).stdout.strip() for t in "ab"
    )
    # a process inside some other session's pane, two claims (the poster's name from the poster's
    # folder is one too), a nameless one
    for r in (
        iso.run_under_server("inbox", "done", q, "--answer", "go ahead", check=None),
        iso.run("inbox", "done", q, "--answer", "go", env={"CCT_SEND_ORIGIN": other}, check=None),
        iso.run("inbox", "done", q, "--answer", "go", env={"CCT_SEND_ORIGIN": name}, check=None),
        iso.run("inbox", "done", q, "--answer", "go", env={"CLAUDECODE": "1"}, check=None),
    ):
        assert r.returncode == EXIT_BLOCKED and "only its poster or the human may close" in r.stderr
    assert items.load(iso.cfg, q)["status"] == "open"
    # the poster closes its own; its words are a note, never the human's answer
    monkeypatch.setattr(provenance, "_by_tree", lambda *_a: (name, "resolved", True))
    assert cli._inbox_done(iso.cfg, [q, "--answer", "moot"]) == 0
    rec = items.load(iso.cfg, q)
    assert (rec["status"], rec["answer"], rec["note"]) == ("done", "", "moot")
    assert rec["closed_by"] == name
    assert cli._inbox_done(iso.cfg, [q2]) == 0
    assert "note" not in items.load(iso.cfg, q2)


def test_inx_10_a_third_party_cannot_answer_for_the_human(iso):
    """The sweep's repro: a question for the human "answered" by a third agent."""
    poster, third = iso.name("plain-a"), iso.name("plain-b")
    for who in (poster, third):
        iso.write_mapping(who, uuid="u-" + who)
    ask = ("inbox", "post", "--q", "May I deploy to prod?", "--name", poster)
    q = iso.run(*ask, check=0).stdout.strip()
    claim = {"CCT_SEND_ORIGIN": third}
    r = iso.run("inbox", "done", q, "--answer", "yes go ahead", env=claim, check=EXIT_BLOCKED)
    assert "The item stays open" in r.stderr
    (rec,) = items.rows(iso.cfg, open_only=True)
    assert (rec["id"], rec["status"]) == (q, "open") and not rec.get("answer")


def test_inx_11_a_path_or_a_used_token_closes_nothing(iso, monkeypatch):
    for bad in ("../x", "a/b", "-q", ".hidden", ""):
        with pytest.raises(CctError, match="no item"):
            items.check_id(bad)
    from cct import dashproof, modelswitch

    monkeypatch.setattr(modelswitch, "_not_human", lambda *_a: "no terminal")
    cfg, world = iso.cfg, World(iso.cfg)
    rec = items.post(cfg, world, "q", "x", sender="poster")
    token = dashproof.mint(cfg)
    assert items.closer(cfg, world, rec, dash_proof=token) == items.HUMAN
    with pytest.raises(CctError, match="only its poster or the human"):  # one use only
        items.closer(cfg, world, {}, dash_proof=token, relayed=True)


def test_inx_08_an_id_is_never_reused(iso, monkeypatch):
    draws = iter(["aa" * 8, "aa" * 8, "bb" * 8])
    monkeypatch.setattr(items.secrets, "token_hex", lambda _n: next(draws))
    world = World(iso.cfg)
    first = items.post(iso.cfg, world, "q", "first", sender="x")
    second = items.post(iso.cfg, world, "q", "second", sender="x")
    assert first["id"] == "q-" + "aa" * 8 and second["id"] == "q-" + "bb" * 8
    assert items.load(iso.cfg, first["id"])["text"] == "first"


def test_inx_09_a_session_posts_only_under_its_own_name(iso, monkeypatch):
    name = iso.name("victim")
    iso.write_mapping(name, uuid="u-victim")
    monkeypatch.setattr(provenance, "tree_name", lambda *_a: "someone")
    with pytest.raises(CctError, match="another session's record"):
        items.post(iso.cfg, World(iso.cfg), "hard", "x", name=name)
    assert items.rows(iso.cfg) == [] and status.record(iso.cfg, name, "u-victim") == {}
    # send-human under a borrowed name: the card answers to the real poster and shows the claim
    messaging.send_human(iso.cfg, World(iso.cfg), "hello", origin="pat")
    (rec,) = items.rows(iso.cfg)
    assert rec["from"] == "someone" and rec["claimed"] == "pat"


def test_inx_05_send_human_posts_an_fyi_item_under_the_resolved_sender_and_nothing_else(iso):
    # #61: the bus row stays (readers tail it); the item is what the dash shows; no hook, no relay
    r = iso.run("send-human", "milestone shipped", env={"CCT_SEND_ORIGIN": "deputy@mac"}, check=0)
    assert "inbox item fyi-" in r.stderr and "dm logged" in r.stderr
    (rec,) = items.rows(iso.cfg)
    assert rec["kind"] == "fyi" and rec["from"] == "deputy@mac"
    assert rec["text"] == "milestone shipped"
    bus = [json.loads(ln) for ln in iso.bus_lines()]
    assert bus[-1]["kind"] == "dm" and bus[-1]["from"] == "deputy@mac"
    # the removed legs are not honoured: an env hook never runs, a relay host never gets an ssh
    marker = os.path.join(iso.state_dir, "hook-ran")
    r = iso.run(
        "send-human", "--fyi", "no legs",
        env={"CCT_NOTIFY_CMD": f"touch {marker}", "CCT_DM_RELAY": "relayhost"}, check=0,
    )  # fmt: skip
    assert not os.path.exists(marker) and "RECORDED" not in r.stderr
    assert len(items.rows(iso.cfg)) == 2
    # the library spelling: a hard item cannot ride a sender label (it needs a session to block)
    with pytest.raises(CctError, match="needs a session identity"):
        items.post(iso.cfg, World(iso.cfg), "hard", "x", sender="user")
    with pytest.raises(CctError, match="kind must be one of"):
        items.post(iso.cfg, World(iso.cfg), "memo", "x", sender="user")


def test_inx_06_the_status_inbox_printer_keeps_its_contract_without_typed_items(iso):
    name = iso.name("plain")
    iso.write_mapping(name, uuid="u-plain")
    buf = io.StringIO()
    assert status.inbox(iso.cfg, World(iso.cfg), name=name, out=buf) == 0
    assert buf.getvalue() == "cct inbox: no open items (yours)\n"
    assert status.inbox_rows(iso.cfg, World(iso.cfg), show_all=True) == []
