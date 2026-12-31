"""Every MCP read tool (and the CLI verb it runs) hides a private fleet's text.

Each test drives the real server (`mcp.handle`) with the real CLI handler, over a throwaway
HOME / CCT_DIR and a fake tmux: one private agent, one ordinary one. The row stays listed, the
private text reads `STUB`, the ordinary text is untouched.
"""

import contextlib
import io
import json
import sys
from types import SimpleNamespace

import pytest
from conftest import as_host

from cct import (
    adopt,
    bus,
    children,
    cli,
    codexstart,
    daemon,
    db,
    dbtasks,
    fleet,
    isolation,
    items,
    ledger,
    lifecycle,
    mcp,
    messaging,
    orgs,
    outbox,
    privacy,
    provenance,
    status,
    tasks,
    top,
)
from cct import mapping as mapping_mod
from cct.config import Config
from cct.errors import CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World

PRIV, NORM = "priv-a", "pub-b"
STUB = privacy.STUB


class FakeTmux:
    """Both agents are live, on an empty idle screen."""

    def has_session(self, name):
        return name in (PRIV, NORM)

    def list_session_names(self):
        return [PRIV, NORM]

    def capture_pane(self, name, scrollback=None):
        return ""

    def window_activity(self, name):
        return None

    def run(self, *args):
        return SimpleNamespace(returncode=1, stderr="no server running", stdout="")

    def __getattr__(self, attr):
        return lambda *a, **k: ""


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k in ("TMUX", "TMUX_PANE", "CCT_SEND_ORIGIN", "CCT_SEND_ID", "CCT_ROUTED"):
        monkeypatch.delenv(k, raising=False)
    cfg = Config.from_env(
        {
            "HOME": str(tmp_path),
            "CCT_DIR": str(tmp_path / "cct"),
            "CCT_TMUX_SOCKET": "cct-test-private-readers-no-server",
        }
    )
    as_host(monkeypatch, cfg.home, cfg.process_env)  # only the host's own records make a member
    repo = tmp_path / "Agent" / "Org" / "proj"
    repo.mkdir(parents=True)
    monkeypatch.chdir(repo)
    orgs.add_fleet(cfg, "Org", "hush", create_org=True)
    orgs.add_fleet(cfg, "Org", "open")
    for name, group in ((PRIV, "hush"), (NORM, "open")):
        write_json_atomic(
            mapping_mod.path(cfg, name),
            {"name": name, "fleet": group, "uuid": "u-" + name, "engine": "claude"},
        )
    monkeypatch.setattr(isolation, "_not_human", lambda cfg: "")
    privacy.reset()
    assert privacy.command(cfg, ["Org", "on"], "hush") == 0

    def world(c):
        w = World(c)
        w.tmux = FakeTmux()
        return w

    monkeypatch.setattr(cli, "World", world)
    yield cfg, world(cfg)
    privacy.reset()


def _call(cfg, tool, **args):
    """(rc, parsed result, whole reply text) of one MCP tool call, run in this process."""

    def run(c, argv):
        out, err = io.StringIO(), io.StringIO()
        handler = getattr(cli, "cmd_" + argv[0].replace("-", "_"))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = handler(c, argv[1:])
            except CctError as e:  # what `bin/cct` does with a refusal
                rc = e.exit_code
                print(e, file=sys.stderr)
        return rc, out.getvalue(), err.getvalue()

    rep = mcp.handle(
        cfg,
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        run=run,
    )  # fmt: skip
    text = rep["result"]["content"][0]["text"]
    data = json.loads(text)
    return data["rc"], data.get("result"), text


def _say(cfg, frm, to, text):
    bus.log_message(cfg, frm, to, "proj", "normal", "send", text)


def test_log_blanks_rows_from_and_to_a_private_agent(home):
    cfg, _ = home
    _say(cfg, PRIV, NORM, "SECRET-FROM")
    _say(cfg, "human", PRIV, "SECRET-TO")
    _say(cfg, "otherhost:" + PRIV, NORM, "SECRET-REMOTE")
    _say(cfg, NORM, "human", "plain words")
    rc, rows, text = _call(cfg, "log")
    assert rc == 0 and "SECRET" not in text
    assert [(r["from"], r["text"]) for r in rows if r["from"] != "cct"] == [
        (PRIV, STUB),
        ("human", STUB),
        ("otherhost:" + PRIV, STUB),
        (NORM, "plain words"),
    ]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_log(cfg, []) == 0
    assert "SECRET" not in out.getvalue() and "plain words" in out.getvalue()


def test_peek_of_an_ordinary_agent_blanks_its_private_correspondents(home):
    cfg, _ = home
    _say(cfg, PRIV, NORM, "SECRET-FROM")
    _say(cfg, NORM, "human", "plain words")
    for sender in (PRIV, "human"):
        ledger.record_blocked(
            cfg, sender=sender, target=NORM, reason="busy", rc=3, text=f"HEAD-{sender}"
        )
    rc, seen, text = _call(cfg, "peek", name=NORM, full=True)
    assert rc == 0 and [r["text"] for r in seen["recent"]] == [STUB, "plain words"]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_peek(cfg, [NORM, "--full"]) == 0
    shown = out.getvalue()
    assert "SECRET" not in shown + text and f"HEAD-{PRIV}" not in shown
    assert "HEAD-human" in shown and "plain words" in shown


def test_inbox_blanks_a_private_agents_items_and_segments(home, monkeypatch):
    cfg, world = home
    art = cfg.cct_dir + "/note.md"
    with open(art, "w", encoding="utf-8") as fh:
        fh.write("x")
    mine = items.post(cfg, world, "q", "SECRET-ITEM", name=PRIV, artifacts=[art])
    items.post(cfg, world, "q", "plain item", name=NORM)
    for name, word in ((PRIV, "SECRET-SEG"), (NORM, "plain seg")):
        status.agent_status(cfg, world, "waiting", f"x | Q: {word}", name=name, out=io.StringIO())
    rc, got, text = _call(cfg, "inbox_items", all=True)
    assert rc == 0 and "SECRET" not in text and "note.md" not in text
    assert {(i["from"], i["text"]) for i in got["items"]} == {(PRIV, STUB), (NORM, "plain item")}
    assert {(s["who"], s["text"]) for s in got["segments"]} == {(PRIV, STUB), (NORM, "plain seg")}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_inbox(cfg, ["--all"]) == 0
    assert "SECRET" not in out.getvalue() and "plain seg" in out.getvalue()
    # only the poster or the human closes an item: this caller is the human, wherever pytest runs
    monkeypatch.setattr(provenance, "proven_name", lambda *_a: "")
    monkeypatch.setattr(isolation, "not_human_typed", lambda *_a: "")
    rc, _, text = _call(cfg, "inbox_done", item_id=mine["id"])
    assert rc == 0 and "SECRET" not in text
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_inbox(cfg, ["done", mine["id"], "--json"]) == 0
    assert json.loads(out.getvalue())["text"] == STUB


def test_wait_idle_hides_a_private_targets_reason(home):
    cfg, world = home
    for name, word in ((PRIV, "SECRET-STATUS"), (NORM, "plain status")):
        status.agent_status(cfg, world, "done", word, name=name, out=io.StringIO())
    rc, got, text = _call(cfg, "wait_idle", names=[PRIV, NORM], timeout=1)
    assert rc == 0 and "SECRET" not in text
    assert got["reasons"] == {PRIV: STUB, NORM: "plain status"}


def test_who_and_ls_hide_a_private_agents_blurb_and_task(home):
    cfg, world = home
    for name, word, group in ((PRIV, "SECRET", "hush"), (NORM, "plain", "open")):
        with contextlib.redirect_stdout(io.StringIO()):
            fleet.register(
                cfg, world, f"{word}-BLURB", project="proj", name_override=name, fleet=group
            )
    rc, rows, text = _call(cfg, "who", target="proj")
    assert rc == 0 and "SECRET" not in text
    assert {r["name"]: r["working_on"] for r in rows} == {PRIV: STUB, NORM: "plain-BLURB"}
    for name, word in ((PRIV, "SECRET"), (NORM, "plain")):
        with contextlib.redirect_stdout(io.StringIO()):
            status.set_task(cfg, world, f"{word}-COOKING", ref=f"file:{word}", name=name)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_who(cfg, ["proj"]) == 0
    assert "SECRET" not in out.getvalue() and "plain-COOKING" in out.getvalue()
    for tool, args in (("who", {"target": "proj"}), ("ls", {})):
        rc, got, text = _call(cfg, tool, **args)
        assert rc == 0 and "SECRET" not in text and "plain-COOKING" in text


def test_task_reads_and_writes_hide_text_a_private_agent_wrote_or_was_given(home):
    cfg, world = home
    theirs = tasks.add(
        cfg, world, "SECRET-TITLE", project="proj", description="SECRET-DESC", name=PRIV
    )
    given = tasks.add(cfg, world, "SECRET-GIVEN", project="proj", assigned_to=PRIV, name=NORM)
    plain = tasks.add(cfg, world, "plain task", project="proj", name=NORM)
    tasks.set_status(
        cfg, world, plain["id"], "review", note="plain note", project="proj", name=NORM
    )
    rc, got, text = _call(
        cfg, "task_status", task_id=theirs["id"], status="review", note="SECRET-N", project="proj"
    )
    assert rc == 0 and "SECRET" not in text
    assert got["title"] == got["description"] == STUB and got["history"][-1]["note"] == STUB
    for tool, args in (
        ("task_ls", {"all": True}),
        ("task_show", {"task_id": given["id"]}),
        ("task_show", {"task_id": plain["id"]}),
        ("task_add", {"title": "more", "project": "proj"}),
    ):
        rc, _, text = _call(cfg, tool, **args)
        assert rc == 0 and "SECRET" not in text
    rc, got, text = _call(cfg, "task_ls", all=True)
    assert {t["title"] for t in got} == {STUB, "plain task", "more"} and "plain note" in text


def test_project_reads_hide_a_private_agents_display_name(home):
    cfg, world = home
    for proj, name, word in (("hid", PRIV, "SECRET-NAME"), ("seen", NORM, "plain name")):
        tasks.project_register(cfg, world, proj, display_name=word, name=name)
    rc, got, text = _call(cfg, "project_ls")
    assert rc == 0 and "SECRET" not in text
    assert {p["name"]: p["display_name"] for p in got} == {"hid": STUB, "seen": "plain name"}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_project(cfg, ["show", "hid"]) == 0
    assert json.loads(out.getvalue())["display_name"] == STUB


# ── review fixes: identity, own text, titles, dialog hint, the other verbs ──────────────────


def _rows_of_a_private_agent(cfg, world):
    _say(cfg, PRIV, NORM, "SECRET-SENT")
    _say(cfg, "human", PRIV, "SECRET-GIVEN")
    tasks.add(cfg, world, "SECRET-TASK", project="proj", name=PRIV)
    tasks.project_register(cfg, world, "hid", display_name="SECRET-NAME", name=PRIV)
    with contextlib.redirect_stdout(io.StringIO()):
        fleet.register(cfg, world, "SECRET-BLURB", project="proj", name_override=PRIV, fleet="hush")
    items.post(cfg, world, "q", "SECRET-ITEM", name=PRIV)
    status.agent_status(cfg, world, "waiting", "x | Q: SECRET-SEG", name=PRIV, out=io.StringIO())


def _renamed(cfg):
    mapping_mod.rename_mapping(cfg, PRIV, "priv-new")


def _archived(cfg):
    mapping_mod.archive_mapping(cfg, PRIV, check=dict)


def _reused(cfg):
    write_json_atomic(
        mapping_mod.path(cfg, PRIV), {"name": PRIV, "fleet": "open", "uuid": "u-fresh"}
    )


def _unreadable(cfg):
    with open(mapping_mod.path(cfg, PRIV), "w", encoding="utf-8") as fh:
        fh.write("{broken")


@pytest.mark.parametrize("change", [_renamed, _archived, _reused, _unreadable])
def test_text_stays_hidden_when_the_name_no_longer_leads_to_the_private_mapping(home, change):
    cfg, world = home
    _rows_of_a_private_agent(cfg, world)
    change(cfg)
    privacy.reset()
    for tool, args in (
        ("log", {}),
        ("peek", {"name": NORM}),
        ("inbox_items", {"all": True}),
        ("task_ls", {"all": True}),
        ("project_ls", {}),
        ("who", {"target": "proj"}),
    ):
        rc, _, text = _call(cfg, tool, **args)
        assert rc == 0 and "SECRET" not in text, (tool, text)


def test_a_public_agents_old_rows_stay_readable_after_a_rename(home):
    cfg, _ = home
    _say(cfg, NORM, "human", "plain words")
    mapping_mod.rename_mapping(cfg, NORM, "pub-new")
    privacy.reset()
    rc, rows, _ = _call(cfg, "log")
    assert rc == 0 and rows[-1]["text"] == "plain words"


def _as(monkeypatch, name):
    """The process tree says `name` is asking ('' = nobody can tell)."""
    verdict = "resolved" if name else "unknown"
    monkeypatch.setattr(lifecycle, "_self_by_ancestry", lambda world: (name, verdict))
    privacy.reset()


def test_a_private_agent_and_its_fleet_read_their_own_text_and_nobody_else(home, monkeypatch):
    cfg, world = home
    orgs.add_fleet(cfg, "Org", "vault")
    for name, group in (("priv-mate", "hush"), ("far-b", "vault")):
        write_json_atomic(
            mapping_mod.path(cfg, name), {"name": name, "fleet": group, "uuid": "u-" + name}
        )
    assert privacy.command(cfg, ["Org", "on"], "vault") == 0
    _rows_of_a_private_agent(cfg, world)
    _say(cfg, "far-b", NORM, "SECRET-FAR")

    def seen():
        texts = [r["text"] for r in _call(cfg, "log")[1]]
        titles = [t["title"] for t in _call(cfg, "task_ls", all=True)[1]]
        mine = [i["text"] for i in _call(cfg, "inbox_items", all=True)[1]["items"]]
        return texts, titles, mine

    for name in (PRIV, "priv-mate"):
        _as(monkeypatch, name)
        texts, titles, mine = seen()
        assert {"SECRET-SENT", "SECRET-GIVEN"} <= set(texts) and "SECRET-FAR" not in texts
        assert titles == ["SECRET-TASK"] and mine == ["SECRET-ITEM"]
    for name in (NORM, "far-b", ""):
        _as(monkeypatch, name)
        texts, titles, mine = seen()
        assert "SECRET-SENT" not in texts and titles == [STUB] and mine == [STUB]
    # a claimed name proves nothing
    _as(monkeypatch, "")
    claimed = Config.from_env({**cfg.env, "CCT_SEND_ORIGIN": PRIV})
    assert "SECRET" not in _call(claimed, "task_ls", all=True)[2]


def test_the_rule_takes_fleets_and_a_caller(home):
    cfg, _ = home
    assert privacy.hidden(cfg, fleets={"hush"}, caller="")
    assert privacy.hidden(cfg, fleets={privacy.UNPLACED}, caller=PRIV)
    assert not privacy.hidden(cfg, fleets={"hush", "open"}, caller=PRIV)
    assert privacy.hidden(cfg, fleets={"hush"}, caller=NORM)
    assert not privacy.hidden(cfg, fleets={"open"}, caller="")
    assert not privacy.hidden(cfg, names=("human", "cct", "", "open"), caller="")
    assert privacy.hidden(cfg, names=("stranger@elsewhere",), caller="")


def test_an_unreadable_mapping_is_private_and_a_missing_one_is_not(home):
    cfg, _ = home
    _unreadable(cfg)
    assert privacy.is_private(cfg, PRIV) and not privacy.is_private(cfg, "no-such-agent")


def test_stamp_never_fails_a_write_and_keeps_earlier_parties(home, monkeypatch):
    cfg, _ = home
    had = {"private_fleet": "hush", "private_ids": "old"}
    assert privacy.stamp(cfg, PRIV, "human", prior=had) == {
        "private_fleet": "hush",
        "private_ids": f"old,{PRIV}",
    }
    assert privacy.stamp(cfg, NORM) == {}
    assert dbtasks._private_stamp({"private_fleet": "vault"}, had) == {
        "private_fleet": "hush,vault",
        "private_ids": "old",
    }
    assert dbtasks._private_stamp({}, {}) == {}

    def broken(*a):
        raise OSError("disk")

    monkeypatch.setattr(privacy, "_places", broken)
    assert privacy.stamp(cfg, PRIV) == {}


def test_a_caller_the_ladder_refuses_reads_nothing_private(home, monkeypatch):
    cfg, _ = home

    def refuse(*a, **k):
        raise CctError("two names")

    monkeypatch.setattr(provenance, "gather", refuse)
    privacy.reset()
    assert privacy.proven_caller(cfg) == "" == privacy.proven_caller(cfg)


def test_ls_adopt_and_top_show_no_title_of_a_private_conversation(home, monkeypatch):
    cfg, _ = home
    m = mapping_mod.load(cfg, PRIV)
    write_json_atomic(mapping_mod.path(cfg, PRIV), {**m, "history": [{"uuid": "u-old"}]})
    privacy.reset()
    rows = [
        {"uuid": u, "title": t, "preview": p, "cwd": cfg.home, "mtime": 0.0, "engine": "claude"}
        for u, t, p in (
            ("u-old", "SECRET-TITLE", "SECRET-LAST"),
            ("u-nobody", "SECRET-LOST", "SECRET-LAST"),
        )
    ]

    def unmanaged_all(cfg, progress=None, **k):
        if progress is not None:
            progress.update(pending=0, total=len(rows))
        return list(rows)

    monkeypatch.setattr(adopt, "unmanaged_all", unmanaged_all)
    monkeypatch.setattr(adopt, "unmanaged_transcripts", lambda cfg, **k: list(rows))
    monkeypatch.setattr(
        top,
        "snapshot",
        lambda cfg, world, **k: [
            {"kind": "unmanaged", "name": "SECRET-TOP", "uuid": "u-old"},
            {"kind": "live", "name": NORM, "uuid": "u-" + NORM},
        ],
    )
    for argv in (["ls", "--json"], ["ls", "--all"], ["ls", "--all", "--table"], ["adopt"],
                 ["top", "--json"]):  # fmt: skip
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert getattr(cli, "cmd_" + argv[0])(cfg, argv[1:]) == 0
        assert "SECRET" not in out.getvalue(), argv


def test_ls_passes_the_codex_error_line_through_the_rule(home, monkeypatch):
    cfg, _ = home
    monkeypatch.setattr(codexstart, "ls_errors", lambda world, live: {PRIV: "SECRET-ERR"})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.cmd_ls(cfg, ["--json"]) == 0
    assert "SECRET" not in out.getvalue() and STUB in out.getvalue()


def test_send_quotes_no_private_screen(home):
    cfg, _ = home
    screen = "\n Do you want to send SECRET-ASK to bob?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"
    assert messaging._screen_hint(cfg, PRIV, "blocked", screen) == ""
    assert "SECRET-ASK" in messaging._screen_hint(cfg, NORM, "blocked", screen)


def test_outbox_hides_private_messages(home, monkeypatch):
    cfg, _ = home
    outbox.open_row(cfg, NORM, sender=PRIV, text="SECRET-OUT", pane_text="x")
    outbox.open_row(cfg, NORM, sender="human", text="plain out", pane_text="x")
    queued = {"id": "q1", "to": PRIV, "host": "h", "from": "human", "state": "failed", "ts": 0,
              "age_s": 1, "last": "SECRET-LAST", "text": "SECRET-QUEUED"}  # fmt: skip
    monkeypatch.setattr(cli, "_net_queue_rows", lambda cfg: [dict(queued)])
    for argv in ([], ["--json"]):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            assert cli.cmd_outbox(cfg, argv) == 0
        assert "SECRET" not in out.getvalue() and "plain out" in out.getvalue()


def test_set_task_and_the_child_report_hide_a_private_agents_words(home, monkeypatch):
    cfg, world = home
    with contextlib.redirect_stdout(io.StringIO()):
        status.set_task(cfg, world, "SECRET-COOKING", name=PRIV)
    out = io.StringIO()
    status.set_task(cfg, world, "", name=PRIV, out=out)
    assert "SECRET" not in out.getvalue() and STUB in out.getvalue()
    for name, extra in ((NORM, {"cct_uuid": "c-par"}), (PRIV, {"spawned_by": "c-par"})):
        m = mapping_mod.load(cfg, name)
        write_json_atomic(mapping_mod.path(cfg, name), {**m, **extra})
    privacy.reset()
    sent = []
    monkeypatch.setattr(messaging, "send", lambda c, w, to, text, **k: sent.append(text) or 0)
    env = {"CCT_CHILD_REPORT": "1"}
    assert children.report_done(cfg, world, PRIV, "SECRET-DONE", env=env)
    assert sent == [f"[child done] {PRIV}: {STUB}"]


# ── re-check: taken-over names, the human, other hosts, renamed fleets, the daemon ───────────


def _agent(cfg, name, group, **extra):
    write_json_atomic(
        mapping_mod.path(cfg, name),
        {"name": name, "fleet": group, "uuid": "u-" + name, **extra},
    )


def test_an_open_agent_that_took_a_private_agents_former_name_reads_nothing(home, monkeypatch):
    cfg, _ = home
    _agent(cfg, "priv-new", "hush", former_name="old-n", cct_uuid="c-1")
    _agent(cfg, "old-n", "open", cct_uuid="c-2")
    _say(cfg, PRIV, NORM, "SECRET-SENT")
    _as(monkeypatch, "old-n")
    assert privacy.hidden(cfg, (PRIV,)) and privacy.hidden(cfg, ("priv-new",))
    rc, _, text = _call(cfg, "log")
    assert rc == 0 and "SECRET" not in text
    _as(monkeypatch, "priv-new")  # the renamed private agent itself still reads its fleet's
    assert not privacy.hidden(cfg, (PRIV,))


def test_an_open_agent_that_took_an_archived_private_agents_name_reads_nothing(home, monkeypatch):
    cfg, _ = home
    _agent(cfg, "gone-n", "hush", cct_uuid="c-3")
    mapping_mod.archive_mapping(cfg, "gone-n", check=dict)
    real = mapping_mod.load_all_listing

    def listing(c, archived=False):
        got = dict(real(c, archived=archived))
        if archived:
            got["gone-n"] = {"name": "gone-n", "fleet": "hush", "cct_uuid": "c-3"}
        return got

    monkeypatch.setattr(mapping_mod, "load_all_listing", listing)
    _agent(cfg, "gone-n", "open", cct_uuid="c-4")
    _as(monkeypatch, "gone-n")
    assert privacy.hidden(cfg, (PRIV,))
    _as(monkeypatch, PRIV)
    assert not privacy.hidden(cfg, (PRIV,))


def test_the_humans_labels_are_not_agents(home, own, old_names, monkeypatch):
    cfg, _ = home
    for label in ("oldhuman", "oldhuman@iphone", "human-cli", "human-cli@mac", "human"):
        assert not privacy.hidden(cfg, (label,), caller=""), label
    named = Config.from_env({**cfg.env, "CCT_HUMAN": "sam"})
    assert privacy.hidden(named, ("sam",), caller="")  # the caller's word alone names no human
    own(CCT_HUMAN="sam")
    privacy.reset()
    assert not privacy.hidden(cfg, ("sam", "sam@phone"), caller="")
    for label in ("unknown-agent", "unknown-agent@oldhuman"):
        assert privacy.hidden(cfg, (label,), caller=""), label
    _say(cfg, "oldhuman", NORM, "plain order")
    assert _call(cfg, "log")[1][-1]["text"] == "plain order"


def test_a_private_agents_name_as_the_human_in_the_environment_shows_nothing(home):
    """CCT_HUMAN=<private agent> took its rows for the human's: shown to an outside agent when no
    mapping FILE names it (an archived agent, a moved CCT_MAP_DIR), and stamped without a mark."""
    cfg, _ = home
    planted = {"CCT_HUMAN": PRIV, "CCT_HUMAN_NAME": PRIV, "CCT_MAP_DIR": "/nonexistent/maps"}
    fooled = Config.from_env({**cfg.env, **planted})
    for label in (PRIV, f"{PRIV} via voice"):
        assert privacy._norm(fooled, label) != "", label


def test_a_name_on_another_host_is_not_the_local_agent_of_that_name(home):
    cfg, _ = home
    for name in (f"laptop:{NORM}", f"{NORM}@laptop"):
        assert privacy.hidden(cfg, (name,), caller=""), name
    here = cfg.host_label
    for name in (f"{here}:{NORM}", f"{NORM}@{here}", f"localhost:{NORM}"):
        assert not privacy.hidden(cfg, (name,), caller=""), name


def test_a_stamped_row_stays_private_after_the_fleet_is_renamed(home, monkeypatch):
    cfg, _ = home
    row = {"text": "SECRET", "private_fleet": "hush-old", "private_ids": "c-9"}
    assert privacy.blank(cfg, row, ("text",), (NORM,), caller="")["text"] == STUB
    assert privacy.blank(cfg, row, ("text",), (NORM,), caller=PRIV)["text"] == STUB
    _agent(cfg, "writer", "hush", cct_uuid="c-9")
    privacy.reset()
    assert privacy.blank(cfg, row, ("text",), (NORM,), caller="writer")["text"] == "SECRET"


def test_inside_the_daemon_there_is_no_caller(home, monkeypatch):
    cfg, _ = home
    _as(monkeypatch, PRIV)
    assert not privacy.hidden(cfg, (PRIV,))
    seen = []
    monkeypatch.setattr(cli, "main", lambda argv: seen.append(privacy.proven_caller(cfg)) or 0)
    assert daemon.run_request({"argv": ["ls"], "env": {}, "cwd": cfg.home})["rc"] == 0
    assert seen == [""] and privacy.proven_caller(cfg) == PRIV


def test_db_task_status_by_a_private_agent_stamps_the_row(home):
    """A status move in DB mode carries the caller's private stamp into the stored row."""
    cfg, _ = home
    dcfg = Config.from_env(
        {**cfg.env, "CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "tasks"}
    )
    db.init(dcfg)
    w = World(dcfg)
    w.tmux = FakeTmux()
    plain = tasks.add(dcfg, w, "plain task", project="proj", name=NORM)
    tasks.set_status(dcfg, w, plain["id"], "review", project="proj", name=PRIV)
    with contextlib.closing(db.open_read(dcfg)) as con:
        (body,) = con.execute("SELECT body FROM tasks WHERE project='proj'").fetchone()
    row = json.loads(body)
    assert row["status"] == "review" and row["private_fleet"] == "hush"


def test_a_refused_tool_call_reports_the_refusal_not_a_crash(home):
    """The MCP path turns a CctError into its exit code and message, as bin/cct does."""
    cfg, _ = home
    rc, _, text = _call(cfg, "task_status", task_id="proj-999", status="review", project="proj")
    assert rc != 0 and "proj-999" in text


def test_screen_hint_quotes_a_dialog_only_when_one_is_up_and_the_agent_is_open(home):
    """Both ways of the dialog test and of the rule: no dialog, no quote; private, no quote."""
    cfg, _ = home
    screen = "\n Do you want to send SECRET-ASK to bob?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"
    plain = "a dialog with no question\n"  # as test_cbp_05: no question, no title
    assert "[dialog: " in messaging._screen_hint(cfg, NORM, "blocked", screen)
    assert "[dialog: " not in messaging._screen_hint(cfg, NORM, "blocked", plain)
    assert "[dialog: " not in messaging._screen_hint(cfg, NORM, "usage_capped", screen)
    assert messaging._screen_hint(cfg, PRIV, "blocked", screen) == ""


def test_a_bounced_send_to_a_private_agent_quotes_nothing_of_its_screen(home, monkeypatch):
    """A sender's refusal for a pane behind a dialog: open agents say why, private ones not."""
    cfg, _ = home
    screen = "\n Do you want to send SECRET-ASK to bob?\n ❯ 1. Yes\n   2. No\n\n Esc to cancel\n"
    monkeypatch.setattr(messaging, "_classify", lambda *a, **k: "blocked")
    monkeypatch.setattr(messaging, "_die_if_dead", lambda *a: None)
    monkeypatch.setattr(messaging.autoresume, "answer_resume_picker", lambda *a: "")
    world = SimpleNamespace(tmux=SimpleNamespace(capture_pane=lambda n: screen))
    said = {}
    for name in (PRIV, NORM):
        obs = SimpleNamespace(pane_text=lambda: screen)
        with pytest.raises(CctError) as ei:
            messaging._settle(cfg, world, name, "claude", obs, None, {"engine": "claude"})
        said[name] = str(ei.value)
    assert "SECRET" not in said[PRIV] and "SECRET-ASK" in said[NORM]


def test_set_task_shows_an_open_agents_task_and_says_none_for_an_empty_one(home):
    """The other ways through the read: an open agent's line is shown, an empty one says so."""
    cfg, world = home
    out = io.StringIO()
    status.set_task(cfg, world, "", name=NORM, out=out)
    assert "no current task" in out.getvalue()
    with contextlib.redirect_stdout(io.StringIO()):
        status.set_task(cfg, world, "plain-COOKING", name=NORM)
    out = io.StringIO()
    status.set_task(cfg, world, "", name=NORM, out=out)
    assert "plain-COOKING" in out.getvalue() and STUB not in out.getvalue()
