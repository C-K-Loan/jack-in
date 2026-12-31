"""`cct ask` (cct/askledger.py): USER's asks, one row each, an owner, four states.

Fakes only: a throwaway HOME and CCT_DIR, no tmux server, no session, no engine. Who is writing is
patched at the proof (`provenance.proven_name`, `privacy.proven_caller`), never by a flag.
"""

import json
import os

import pytest
from conftest import as_host

from cct import askledger, backup, cli, isolation, jsonlappend, orgs, privacy, provenance
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import EXIT_BLOCKED, CctError
from cct.jsonio import write_json_atomic

REAL_NOT_HUMAN = isolation.not_human_typed


def _agent(cfg, name, fleet):
    write_json_atomic(
        mapping_mod.path(cfg, name),
        {"name": name, "fleet": fleet, "uuid": "u-" + name, "cct_uuid": "c-" + name},
    )


@pytest.fixture
def cfg(tmp_path, own, monkeypatch):
    own(CCT_HUMAN="alex")
    c = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_PROFILE": "/nonexistent/ask-test-profile",
            "CCT_HOST": "here",
            "CCT_TMUX_SOCKET": "cct-test-ask-no-server",
        }
    )
    as_host(monkeypatch, str(tmp_path / "account"), {**c.process_env, "CCT_HUMAN": "alex"})
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg: "")
    for fleet in ("hush", "web"):
        orgs.add_fleet(c, "Org", fleet, create_org=fleet == "hush")
    for name, fleet in (
        ("hush-a", "hush"),
        ("hush-b", "hush"),
        ("web-a", "web"),
        ("web-b", "web"),
        ("cct-master", "web"),
    ):
        _agent(c, name, fleet)
    privacy.reset()
    assert privacy.command(c, ["Org", "on"], "hush") == 0
    askledger._CACHE.clear()
    yield c
    privacy.reset()


@pytest.fixture
def run(cfg, monkeypatch, capsys):
    """run("web-a", "add", "web-b") -> stdout; who="" is the human at a terminal."""

    def go(who, *argv):
        monkeypatch.setattr(provenance, "proven_name", lambda _c, _w: who)
        monkeypatch.setattr(privacy, "proven_caller", lambda _c: who)
        capsys.readouterr()
        assert askledger.command(cfg, list(argv)) == 0
        out, go.err = capsys.readouterr()
        return out

    return go


def _ls(run, who, *flags):
    return json.loads(run(who, "ls", "--json", *flags))["asks"]


def _file(cfg):
    with open(askledger.path(cfg), encoding="utf-8") as f:
        return [json.loads(ln) for ln in f]


def test_an_ask_goes_from_open_to_answered_to_done(cfg, run):
    aid = run("", "add", "web-a", "--src", "phone", "--ref", "m1").strip()
    assert aid.startswith("a-")
    (row,) = _ls(run, "web-a")
    assert (row["state"], row["owner"], row["src"], row["title"]) == (
        "open",
        "web-a",
        "phone",
        "(no title yet)",
    )
    assert row["due_in_min"] == askledger.FIRST_MIN - 1 or row["due_in_min"] == askledger.FIRST_MIN
    run("web-a", "set", aid, "--title", "ship\nit", "--done-when", "merged", "--next", "2h")
    (row,) = _ls(run, "web-a")
    assert (row["title"], row["done_when"], row["due_in_min"] >= 119, row["overdue"]) == (
        "ship it",
        "merged",
        True,
        False,
    )
    run("web-a", "note", aid, "half way", "--next", "5m")
    run("web-a", "answer", aid)
    assert _ls(run, "")[0]["state"] == "answered"
    assert _ls(run, "")[0]["by"] == "web-a"
    run("web-a", "done", aid)
    assert _ls(run, "web-a") == []
    assert [r["state"] for r in _ls(run, "web-a", "--all")] == ["done"]
    assert _file(cfg)[0]["ref"] == "m1"


def test_an_ask_with_no_done_when_is_overdue_and_listed_first(cfg, run, monkeypatch):
    old, fresh = run("", "add", "web-a").strip(), run("", "add", "web-b").strip()
    rows = _file(cfg)
    rows[0]["ts"] -= 3600
    with open(askledger.path(cfg), "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))
    got = _ls(run, "")
    assert [(r["id"], r["overdue"]) for r in got] == [(old, True), (fresh, False)]
    plain = run("", "ls")
    assert "overdue" in plain and "due in" in plain


def test_a_dropped_ask_stays_in_the_plain_list_a_week_with_who_and_why(cfg, run):
    aid = run("", "add", "web-a").strip()
    with pytest.raises(CctError):
        run("web-a", "drop", aid)
    run("web-a", "drop", aid, "--why", "not\nneeded")
    (row,) = _ls(run, "web-a")
    assert (row["state"], row["by"], row["why"]) == ("dropped", "web-a", "not needed")
    assert "dropped by web-a (not needed)" in run("web-a", "ls").replace(
        "\n", " "
    ) or "web-a (not needed)" in run("web-a", "ls")
    rows = _file(cfg)
    rows[-1]["ts"] -= 8 * 86400
    with open(askledger.path(cfg), "w", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in rows))
    assert _ls(run, "web-a") == []
    assert len(_ls(run, "web-a", "--all")) == 1


def test_only_the_owner_the_master_and_the_human_change_a_row(cfg, run):
    aid = run("", "add", "web-a").strip()
    for who in ("web-b", "hush-a"):
        with pytest.raises(CctError) as nope:
            run(who, "answer", aid)
        assert "no such ask" in str(nope.value)
    with pytest.raises(CctError) as ghost:
        run("web-b", "answer", "a-00000000")
    assert str(ghost.value).replace("a-00000000", aid) == str(nope.value)
    run("cct-master", "answer", aid)
    run("", "done", aid)


def test_who_may_read_an_open_row(cfg, run):
    run("", "add", "web-a")
    _agent(cfg, "loner", "")
    assert len(_ls(run, "web-a")) == len(_ls(run, "web-b")) == 1  # the owner, its fleet
    assert len(_ls(run, "cct-master")) == len(_ls(run, "")) == 1
    assert _ls(run, "hush-a") == []  # another fleet
    assert _ls(run, "loner") == []  # no fleet is not a shared fleet


def test_nobody_writes_without_a_proof(cfg, run, monkeypatch):
    monkeypatch.setattr(isolation, "not_human_typed", lambda _cfg: "an agent is typing")
    with pytest.raises(CctError) as nope:
        run("", "add", "web-a")
    assert nope.value.exit_code == EXIT_BLOCKED and "proven session or the human" in str(nope.value)
    with pytest.raises(CctError):
        run("web-b", "add", "web-a")  # a session adds for itself only
    assert not os.path.exists(askledger.path(cfg))


def test_a_private_owners_ask_holds_no_words_and_is_left_out_for_everybody_else(cfg, run):
    aid = run("hush-a", "add", "hush-a").strip()
    for words in (("--title", "secret"), ("--done-when", "x")):
        with pytest.raises(CctError) as nope:
            run("hush-a", "set", aid, *words)
        assert "private" in str(nope.value)
    with pytest.raises(CctError):
        run("hush-a", "note", aid, "secret")
    run("hush-a", "set", aid, "--next", "10m")
    (row,) = _ls(run, "hush-b")  # its own fleet sees the row, with no words
    assert (row["title"], row["done_when"]) == (askledger.PRIVATE_TITLE, "")
    for outside in ("web-a", "cct-master", ""):
        assert _ls(run, outside) == []
    run("hush-a", "drop", aid, "--why", "secret reason")
    assert "secret" not in open(askledger.path(cfg), encoding="utf-8").read()
    assert _ls(run, "hush-b")[0]["why"] == ""


def test_while_the_list_is_undecided_nothing_has_words(cfg, run, monkeypatch):
    aid = run("", "add", "web-a").strip()
    monkeypatch.setattr(privacy, "undecided", lambda _c: True)
    with pytest.raises(CctError):
        run("web-a", "set", aid, "--title", "words")
    assert "words" not in open(askledger.path(cfg), encoding="utf-8").read()


def test_a_hand_over_of_a_private_ask_stays_in_its_fleet(cfg, run):
    aid = run("hush-a", "add", "hush-a").strip()
    with pytest.raises(CctError) as to_web:
        run("hush-a", "hand", aid, "web-a")
    with pytest.raises(CctError) as to_nobody:
        run("hush-a", "hand", aid, "nobody-home")
    assert str(to_web.value).replace("web-a", "x") == str(to_nobody.value).replace(
        "nobody-home", "x"
    )
    run("hush-a", "hand", aid, "hush-b")
    assert _ls(run, "hush-b")[0]["owner"] == "hush-b"
    last = _file(cfg)[-1]
    assert last["private_fleet"] == "hush" and "c-hush-a" in last["private_ids"]
    # an ordinary ask moves freely, and a stamp earlier on a row stays on the later ones
    plain = run("", "add", "web-a").strip()
    run("web-a", "hand", plain, "web-b")
    assert [r["owner"] for r in _ls(run, "web-b")] == ["web-b"]


def test_an_old_open_ask_is_listed_behind_a_megabyte_of_newer_rows(cfg, run):
    old = run("", "add", "web-a").strip()
    other = run("", "add", "web-b").strip()
    for _ in range(40):  # 40 notes of 200 characters each, and more: well over 1 MB
        for _ in range(130):
            jsonlappend.append(
                askledger.path(cfg), {"ev": "note", "id": other, "by": "web-b", "note": "x" * 200}
            )
    assert os.path.getsize(askledger.path(cfg)) > 1_000_000
    assert old in {r["id"] for r in _ls(run, "web-a")}
    first = askledger.fold(cfg)
    assert askledger.fold(cfg) is first  # cached while size and inode are the same
    jsonlappend.append(askledger.path(cfg), {"ev": "note", "id": other, "by": "web-b", "note": "y"})
    assert askledger.fold(cfg) is not first


def test_a_file_that_cannot_be_read_says_so(cfg, run):
    os.makedirs(cfg.cct_dir, exist_ok=True)
    os.mkdir(askledger.path(cfg))
    with pytest.raises(CctError) as bad:
        run("", "ls")
    assert "cannot be read" in str(bad.value)


def test_broken_lines_are_skipped_and_a_cut_off_line_is_closed(cfg, run):
    aid = run("", "add", "web-a").strip()
    with open(askledger.path(cfg), "ab") as f:
        f.write(b"{not json\n[1]\n" + json.dumps({"ev": "open", "id": "bad", "ts": 1}).encode())
        f.write(
            b"\n" + json.dumps({"ev": "open", "id": "a-11111111", "owner": "", "ts": 1}).encode()
        )
        f.write(
            b"\n"
            + json.dumps({"ev": "open", "id": aid, "owner": "x", "owner_id": "y", "ts": 1}).encode()
        )
        f.write(b"\n" + json.dumps({"ev": "set", "id": "a-22222222", "ts": 1}).encode())
        f.write(b'\n{"ev": "note", "id"')  # cut off, no newline
    jsonlappend.append(askledger.path(cfg), {"ev": "answered", "id": aid, "by": "web-a"})
    assert [r["state"] for r in _ls(run, "web-a")] == ["answered"]
    assert _ls(run, "web-a")[0]["owner"] == "web-a"  # a second `open` of one id changes nothing


def test_the_file_is_private_and_a_link_in_its_place_is_refused(cfg, run, tmp_path):
    run("", "add", "web-a")
    assert os.stat(askledger.path(cfg)).st_mode & 0o777 == 0o600
    os.unlink(askledger.path(cfg))
    os.symlink(tmp_path / "elsewhere", askledger.path(cfg))
    with pytest.raises(CctError):
        run("", "add", "web-a")
    with pytest.raises(CctError):
        run("", "ls")
    os.unlink(askledger.path(cfg))
    os.mkfifo(askledger.path(cfg))
    with pytest.raises(CctError):
        run("", "add", "web-a")


def test_a_failed_write_never_repeats_the_words(cfg, run, monkeypatch):
    aid = run("", "add", "web-a").strip()

    def full(_path, _row):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(jsonlappend, "append", full)
    with pytest.raises(CctError) as bad:
        run("web-a", "set", aid, "--title", "the first words of an ask")
    assert "the first words" not in str(bad.value) and "could not write" in str(bad.value)


def test_a_backup_does_not_take_the_ledger(cfg, run):
    run("", "add", "web-a")
    sources = backup._sources(cfg)
    assert cfg.cct_dir not in sources
    assert not any(askledger.path(cfg).startswith(s + os.sep) for s in sources)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["nope"],
        ["ls", "extra"],
        ["add"],
        ["add", "web-a", "--src", "fax"],
        ["add", "web-a", "--src"],
        ["add", "web-a", "--what"],
        ["set", "a-00000000"],
        ["set", "a-00000000", "--next", "soon"],
        ["set", "a-00000000", "--next", "25h"],
    ],
)
def test_a_bad_line_is_a_usage_error(cfg, run, argv):
    aid = run("", "add", "web-a").strip()
    with pytest.raises(CctError) as bad:
        run("", *[aid if a == "a-00000000" else a for a in argv])
    assert "usage" in str(bad.value)


def test_a_set_with_nothing_in_it_and_an_unknown_owner_are_refused(cfg, run):
    aid = run("", "add", "web-a").strip()
    with pytest.raises(CctError) as nothing:
        run("web-a", "set", aid)
    assert "nothing to set" in str(nothing.value)
    with pytest.raises(CctError):
        run("", "add", "nobody-home")
    assert run("web-a", "ls").count("\n") == 1
    run("web-a", "done", aid)
    assert run("web-a", "ls") == ""


def test_no_file_means_no_asks_and_an_event_nobody_knows_changes_nothing(cfg, run):
    assert run("", "ls") == ""
    assert "no asks" in run.err
    aid = run("", "add", "web-a").strip()
    jsonlappend.append(askledger.path(cfg), {"ev": "alert", "id": aid, "level": "owner"})
    assert [r["state"] for r in _ls(run, "web-a")] == ["open"]


def test_a_short_write_is_an_error(cfg, monkeypatch, tmp_path):
    class Short:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.f.close()

        def fileno(self):
            return self.f.fileno()

        def write(self, data):
            return len(data) - 1

    real = open
    monkeypatch.setattr(
        jsonlappend, "open", lambda fd, *a, **k: Short(real(fd, *a, **k)), raising=False
    )
    with pytest.raises(OSError):
        jsonlappend.append(str(tmp_path / "x.jsonl"), {"ev": "x"})


def test_the_verb_runs_through_the_cli(cfg, monkeypatch, capsys):
    monkeypatch.setattr(provenance, "proven_name", lambda _c, _w: "")
    assert cli.cmd_ask(cfg, ["ls"]) == 0
    assert "no asks" in capsys.readouterr().err


def _raw(cfg, **row):
    jsonlappend.append(askledger.path(cfg), row)


def test_the_owner_is_known_by_its_id_not_its_name(cfg, run):
    aid = run("", "add", "web-a").strip()
    _rename(cfg, "web-a", "web-z", "web", "c-web-a")  # web-a is renamed web-z
    # a NEW agent takes the old name, with an id of its own
    write_json_atomic(
        mapping_mod.path(cfg, "web-a"),
        {"name": "web-a", "fleet": "web", "uuid": "u-n", "cct_uuid": "c-newcomer"},
    )
    (row,) = _ls(run, "web-z")
    assert row["owner"] == "web-z"  # the current name
    run("web-z", "set", aid, "--title", "mine")
    with pytest.raises(CctError) as nope:
        run("web-a", "set", aid, "--title", "taken")
    assert "no such ask" in str(nope.value)
    assert _ls(run, "web-z")[0]["title"] == "mine"


def test_a_finished_ask_stays_finished_and_new_work_reopens_an_answered_one(cfg, run):
    aid = run("", "add", "web-a").strip()
    run("web-a", "answer", aid)
    run("web-a", "set", aid, "--title", "more work from USER")
    assert _ls(run, "web-a")[0]["state"] == "open"
    run("web-a", "drop", aid, "--why", "dropped")
    with pytest.raises(CctError) as final:
        run("web-a", "done", aid)
    assert "finished" in str(final.value)
    _raw(cfg, ev="done", id=aid, by="web-a")  # a line this code did not write
    (row,) = _ls(run, "web-a")
    assert (row["state"], row["why"]) == ("dropped", "dropped")


@pytest.mark.parametrize("bad", [{"ts": "abc"}, {"ts": float("inf")}, {"ts": [1]}, {"due": "x"}])
def test_one_bad_line_does_not_break_the_list(cfg, run, bad):
    aid = run("", "add", "web-a").strip()
    row = {"ev": "set", "id": aid, "by": "web-a", "title": "x", **bad}
    with open(askledger.path(cfg), "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": 1, **row, **bad}) + "\n")
    (got,) = _ls(run, "web-a")
    assert got["title"] == "(no title yet)"


def test_words_lose_half_characters_and_direction_marks_also_when_read(cfg, run):
    aid = run("", "add", "web-a").strip()
    run("web-a", "set", aid, "--title", "a\ud800b\u202ec\u2067d")
    _raw(cfg, ev="note", id=aid, by="web-a", note="n\udfffo\u200fp")
    (row,) = _ls(run, "web-a")
    assert (row["title"], row["note"]) == ("a b c d", "n o p")
    run("web-a", "ls")  # prints, and does not die on the half character
    assert "[n o p]" in run("web-a", "ls")


def test_a_ref_is_a_short_token_and_a_private_owner_has_none(cfg, run):
    with pytest.raises(CctError):
        run("", "add", "web-a", "--ref", "two words")
    plain = run("", "add", "web-a", "--ref", "m-1").strip()
    private = run("", "add", "hush-a", "--ref", "m-2").strip()
    refs = {r["id"]: r["ref"] for r in _file(cfg)}
    assert (refs[plain], refs[private]) == ("m-1", "")


def test_a_private_ask_is_handed_only_to_exactly_one_placed_fleet(cfg, run, monkeypatch):
    aid = run("hush-a", "add", "hush-a").strip()
    real = privacy.fleets_of
    monkeypatch.setattr(
        privacy,
        "fleets_of",
        lambda c, n: {"hush", privacy.UNPLACED} if n == "hush-b" else real(c, n),
    )
    with pytest.raises(CctError):
        run("hush-a", "hand", aid, "hush-b")
    monkeypatch.setattr(
        privacy, "fleets_of", lambda c, n: {privacy.UNPLACED} if n == "hush-b" else real(c, n)
    )
    with pytest.raises(CctError):
        run("hush-a", "hand", aid, "hush-b")


def test_while_undecided_the_list_says_so_always_in_the_same_words(cfg, run, monkeypatch):
    monkeypatch.setattr(privacy, "undecided", lambda _c: True)
    assert run("", "ls") == ""
    first = run.err
    assert first == f"cct ask: {askledger.UNDECIDED}\n"
    assert json.loads(run("", "ls", "--json"))["notice"] == askledger.UNDECIDED


def test_each_verb_has_its_own_flags_and_an_id_is_drawn_again_when_taken(cfg, run, monkeypatch):
    aid = run("", "add", "web-a").strip()
    for argv in (
        ["done", aid, "--title", "x"],
        ["set", aid, "--why", "x"],
        ["note", aid, "x", "--title", "y"],
    ):
        with pytest.raises(CctError) as bad:
            run("web-a", *argv)
        assert "unknown flag" in str(bad.value)
    draws = iter([bytes.fromhex(aid[2:]), bytes.fromhex("0badc0de")])
    monkeypatch.setattr(askledger.secrets, "token_hex", lambda _n: next(draws).hex())
    other = run("", "add", "web-b").strip()
    assert other == "a-0badc0de"


def test_a_call_has_no_ledger_without_a_proven_session(cfg, run, monkeypatch):
    monkeypatch.setattr(isolation, "not_human_typed", REAL_NOT_HUMAN)
    monkeypatch.setenv("AI_AGENT", "cct-call")
    with pytest.raises(CctError) as nope:
        run("", "ls")
    assert "proven session or the human" in str(nope.value)


def test_an_agent_with_no_id_is_no_name_for_an_owner(cfg, run):
    write_json_atomic(mapping_mod.path(cfg, "idless"), {"name": "idless", "fleet": "web"})
    run("", "add", "web-a")
    assert len(_ls(run, "web-a")) == 1


def _rename(cfg, old, new, fleet, ident):
    os.unlink(mapping_mod.path(cfg, old))
    write_json_atomic(
        mapping_mod.path(cfg, new),
        {"name": new, "fleet": fleet, "uuid": "u-" + new, "cct_uuid": ident},
    )
    privacy.reset()


def test_a_renamed_owner_moved_to_a_private_fleet_gets_no_words(cfg, run):
    aid = run("", "add", "web-a").strip()
    _rename(cfg, "web-a", "web-z", "hush", "c-web-a")
    with pytest.raises(CctError) as nope:
        run("web-z", "set", aid, "--title", "a private word")
    assert "private" in str(nope.value)
    assert "private word" not in open(askledger.path(cfg), encoding="utf-8").read()


def test_a_newcomer_with_the_old_name_in_a_third_fleet_reads_nothing(cfg, run):
    aid = run("", "add", "web-a").strip()
    run("web-a", "set", aid, "--title", "mine")
    orgs.add_fleet(cfg, "Org", "disk")
    _rename(cfg, "web-a", "web-z", "web", "c-web-a")
    # a newcomer takes the old name in a third fleet, with an id of its own
    write_json_atomic(
        mapping_mod.path(cfg, "web-a"),
        {"name": "web-a", "fleet": "disk", "uuid": "u-n", "cct_uuid": "c-newcomer"},
    )
    _agent(cfg, "disk-mate", "disk")
    privacy.reset()
    assert _ls(run, "disk-mate") == []
    assert _ls(run, "web-a") == []
    assert [r["owner"] for r in _ls(run, "web-b")] == ["web-z"]
    _rename(cfg, "web-z", "web-y", "web", "c-gone")  # nobody holds c-web-a any more
    # an owner nobody can place is hidden by the privacy rule, and no fleet line reads it
    assert _ls(run, "web-b") == [] and _ls(run, "disk-mate") == []
