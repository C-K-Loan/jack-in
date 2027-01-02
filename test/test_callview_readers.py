"""`top`, `peek`, `draft`, `task` and `project` on a call (cct/callview.py).

The fake registry of test_callview.py: a made-up private fleet `hush` among ordinary ones, a
throwaway HOME and CCT_DIR, no tmux server. Nothing here starts an engine or a session.
"""

# ruff: noqa: F811 -- `views` is the fixture of test_callview.py, taken by its name

import io
import json
import os

import pytest
from test_callview import views  # noqa: F401 -- a fixture

from cct import callview, cli, fleetreport, fleetview, items, ledger, peek, privacy, tasks
from cct import mapping as mapping_mod
from cct.errors import EXIT_FAILED, CctError
from cct.jsonio import write_json_atomic
from cct.resolve import World

PRIVATE = ("hush-agent", "hush-asleep", "u-hush", "hush")


def _run(cfg, capsys, *argv):
    """(exit code, stdout, stderr) as a caller gets them."""
    capsys.readouterr()
    privacy.reset()
    said = ""
    try:
        rc = cli._dispatch(cfg, list(argv))
    except CctError as e:
        rc, said = e.exit_code, str(e)
    got = capsys.readouterr()
    return rc, got.out, got.err + said


def _clean(*texts):
    text = "".join(texts)
    assert not any(map(text.__contains__, PRIVATE)), text


@pytest.mark.parametrize("argv", [["top"], ["top", "--json"], ["top", "--full", "--json"]])
def test_top_lists_no_private_agent_folder_tag_or_uuid(views, capsys, argv):
    m = mapping_mod.load(views[1], "web-dev")
    write_json_atomic(
        mapping_mod.path(views[1], "web-dev"), {**m, "cwd": "/w/hush", "tags": ["hush"]}
    )
    rc, out, err = _run(views[1], capsys, *argv)
    assert rc == 0 and "disk-master" in out and callview.NOTE in out + err
    _clean(out, err)
    if "--json" in argv:
        assert set(json.loads(out)[0]) == set(callview._TOP)


@pytest.mark.parametrize("argv", [["top", "--host", "far"], ["top", "--all"]])
def test_top_asks_no_other_computer_on_a_call(views, capsys, argv):
    rc, _out, err = _run(views[1], capsys, *argv)
    assert rc != 0 and "refused on a call" in err


@pytest.mark.parametrize("verb", [["peek"], ["peek", "--json"], ["draft"], ["draft", "--recover"]])
def test_a_private_name_and_an_unknown_one_answer_alike(views, capsys, verb):
    name, rest = verb[0], verb[1:]
    private = _run(views[1], capsys, name, "hush-agent", *rest)
    assert private == _run(views[1], capsys, name, "no-such-one", *rest)
    assert private == _run(views[1], capsys, name, "far:web-dev", *rest)
    assert callview.UNKNOWN in private[2]
    _clean(*private[1:])


@pytest.mark.parametrize("name", ["peek", "draft"])
def test_peek_and_draft_take_no_host_on_a_call(views, capsys, name):
    rc, _out, err = _run(views[1], capsys, name, "web-dev", "--host", "far")
    assert rc != 0 and "--host is refused" in err


def test_an_ordinary_agent_gets_past_the_call_gate(views, capsys):
    for name in ("peek", "draft"):
        assert callview.UNKNOWN not in _run(views[1], capsys, name, "web-dev")[2]


def test_a_call_reads_an_ordinary_agents_live_draft(views, capsys, monkeypatch):
    """Past every refusal (call gate, privacy, the name) a live draft is read as off a call."""
    from cct import drafts
    from cct.tmuxctl import Tmux

    monkeypatch.setattr(Tmux, "has_session", lambda self, name: name == "web-dev")
    monkeypatch.setattr(drafts, "classify", lambda world, name, eng: (drafts.EMPTY, ""))
    rc, out, err = _run(views[1], capsys, "draft", "web-dev")
    assert (rc, out) == (0, "") and "'web-dev' input line is empty" in err
    rc, _out, err = _run(views[1], capsys, "draft", "disk-asleep")  # a plain name, no live pane
    assert rc != 0 and "no live session 'disk-asleep'" in err
    rc, _out, err = _run(views[0], capsys, "draft", "far:web-dev")  # off a call, a host name
    assert rc != 0 and "no live session 'far:web-dev'" in err  # not judged as a typed name


@pytest.fixture
def board(views):
    """(normal, call, {title: id}): an ordinary task, a private one, and one that was private's."""
    normal, call = views
    world = World(normal)
    ids = {}
    for title, to in (("plain", "disk-master"), ("secret", "hush-agent"), ("moved", "hush-agent")):
        ids[title] = tasks.add(
            normal, world, title, project="proj", assigned_to=to, name="disk-master"
        )["id"]
    tasks.set_status(
        normal,
        world,
        ids["moved"],
        "in_progress",
        assigned_to="disk-master",
        name="hush-agent",
        project="proj",
    )
    return normal, call, ids


@pytest.mark.parametrize("form", [[], ["--json"]])
def test_task_ls_leaves_out_what_names_a_private_agent_also_in_history(board, capsys, form):
    _normal, call, _ids = board
    rc, out, err = _run(call, capsys, "task", "ls", "--all", *form)
    assert rc == 0 and "plain" in out and callview.TASK_NOTE in err
    assert "secret" not in out and "moved" not in out
    _clean(out, err)


def test_task_filter_by_a_private_name_answers_like_an_unknown_one(board, capsys):
    call = board[1]
    ask = ["task", "ls", "--all", "--assigned"]
    assert _run(call, capsys, *ask, "hush-agent") == _run(call, capsys, *ask, "no-such-one")


def test_task_show_of_a_private_task_answers_like_an_unknown_number(board, capsys):
    _normal, call, ids = board
    rc, out, err = _run(call, capsys, "task", "show", ids["secret"])
    unknown = _run(call, capsys, "task", "show", "proj-99")
    assert (rc, out, err.replace(ids["secret"], "proj-99")) == unknown
    assert "plain" in _run(call, capsys, "task", "show", ids["plain"], "--json")[1]


def test_a_call_keeps_its_task_verbs_but_not_on_a_private_task(board, capsys):
    normal, call, ids = board
    assert _run(call, capsys, "task", "add", "x", "--project", "proj")[0] == 0
    assert (
        _run(call, capsys, "task", "status", ids["plain"], "in_progress", "--project", "proj")[0]
        == 0
    )
    rc, out, err = _run(call, capsys, "task", "status", ids["secret"], "in_progress")
    unknown = _run(call, capsys, "task", "status", "proj-99", "in_progress")
    assert (rc, out, err.replace(ids["secret"], "proj-99")) == unknown
    assert tasks.show(normal, World(normal), ids["secret"])["status"] == "todo"
    rc, _out, err = _run(call, capsys, "project", "register", "--project", "proj")
    assert rc != 0 and "run on a call" in err


def test_project_leaves_out_what_a_private_agent_registered(board, capsys):
    normal, call, _ids = board
    world = World(normal)
    tasks.project_register(normal, world, "open-one", fleet="web", name="disk-master")
    tasks.project_register(normal, world, "quiet-one", fleet="web", name="hush-agent")
    rc, out, err = _run(call, capsys, "project", "ls", "--json")
    assert rc == 0 and "open-one" in out and "quiet-one" not in out
    _clean(out, err)
    hidden = _run(call, capsys, "project", "show", "quiet-one")
    unknown = _run(call, capsys, "project", "show", "other-one")
    assert (hidden[0], hidden[2].replace("quiet-one", "other-one")) == (unknown[0], unknown[2])
    assert "open-one" in _run(call, capsys, "project", "show", "open-one")[1]


def test_off_a_call_these_verbs_work_as_before(board, capsys):
    normal = board[0]
    assert "private" in _run(normal, capsys, "peek", "hush-agent")[2]
    assert "private" in _run(normal, capsys, "draft", "hush-agent")[2]
    assert _run(normal, capsys, "project", "ls")[0] == 0


def test_a_task_verb_there_is_not_says_the_usage_on_a_call(board, capsys):
    rc, _out, err = _run(board[1], capsys, "task", "frobnicate")
    assert rc != 0 and "usage" in err


def test_a_task_that_went_through_a_private_agent_is_left_out_by_its_stamp(board, capsys):
    normal, call, _ids = board
    world = World(normal)
    held = tasks.add(
        normal, world, "relayed", project="proj", assigned_to="hush-agent", name="disk-master"
    )["id"]
    tasks.set_status(
        normal, world, held, "in_progress",
        assigned_to="disk-master", name="disk-master", project="proj",
    )  # fmt: skip
    _rc, out, err = _run(call, capsys, "task", "ls", "--all", "--json")
    assert "relayed" not in out
    _clean(out, err)


@pytest.mark.parametrize("verb", [["add", "x"], ["status", "proj-1", "done"]])
def test_a_call_writes_nothing_under_a_private_name(board, capsys, verb):
    call = board[1]
    rc, out, err = _run(call, capsys, "task", *verb, "--name", "hush-agent")
    assert rc != 0 and callview.UNKNOWN in err
    _clean(out, err)


def _bus_row(frm, to):
    return {"ts": "2026-01-01T00:00:00Z", "from": frm, "to": to, "text": "hello"}


def test_log_and_peek_on_a_call_leave_out_a_private_agents_messages(views, capsys, monkeypatch):
    call = views[1]
    rows = [_bus_row("hush-agent", "web-dev"), _bus_row("disk-master", "web-dev")]
    with open(call.bus, "w") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in rows))
    _rc, out, err = _run(call, capsys, "log", "--json")
    assert [r["from"] for r in json.loads(out)] == ["disk-master"]
    _clean(out, err)
    assert [r["from"] for r in peek._recent_for(call, "web-dev", 5)] == ["disk-master"]
    monkeypatch.setattr(ledger, "read_blocked", lambda *_a: [_bus_row("hush-agent", "web-dev")])
    said = io.StringIO()
    peek._bounced_block(call, "web-dev", said)
    assert said.getvalue() == ""
    assert len(peek._recent_for(views[0], "web-dev", 5)) == 2


def test_top_on_a_call_filters_like_top_and_refuses_a_typo(views, capsys):
    call = views[1]
    private = _run(call, capsys, "top", "--fleet", "hush")
    assert private == _run(call, capsys, "top", "--fleet", "nobodys")
    assert "disk-master" in _run(call, capsys, "top", "--fleet", "Disks")[1]
    assert "web-dev" not in _run(call, capsys, "top", "--fleet", "Disks")[1]
    rc, out, err = _run(call, capsys, "top", "--flete", "Disks")
    assert rc != 0 and "unknown argument" in err and not out


@pytest.fixture
def inboxed(views):
    """An open item and a `Q:` segment from an ordinary and from a private agent."""
    normal, call = views
    for who, ident in (("web-dev", "u-web-dev"), ("hush-agent", "u-hush")):
        items.post(normal, World(normal), "fyi", f"note of {who[:3]}", sender=who)
        write_json_atomic(
            os.path.join(normal.status_dir, f"{who}.json"),
            {"session_name": who, "identifier": ident, "reason": "Q: which one?"},
        )
    return normal, call


@pytest.mark.parametrize("argv", [["inbox", "--all"], ["inbox", "--all", "--json"]])
def test_inbox_on_a_call_has_nothing_of_a_private_agent(inboxed, capsys, argv):
    rc, out, err = _run(inboxed[1], capsys, *argv)
    assert rc == 0 and "web-dev" in out and callview.NOTE in err
    _clean(out, err)
    assert "hush-agent" in _run(inboxed[0], capsys, *argv)[1]  # off a call as before


def test_inbox_of_a_private_name_answers_like_an_unknown_one(inboxed, capsys):
    private = _run(inboxed[1], capsys, "inbox", "--name", "hush-agent")
    assert private == _run(inboxed[1], capsys, "inbox", "--name", "no-such-one")
    assert callview.UNKNOWN in private[2]
    assert _run(inboxed[1], capsys, "inbox", "--name", "web-dev")[0] == 0


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_an_ordinary_card_keeps_its_rows_and_names_no_private_agent(views, capsys, flags):
    normal, call = views
    card = {
        "v": 2,
        "fleet": "proj",
        "manager": "hush-agent",
        "ts": "2026-12-29T00:00:00Z",
        "cooking": "tidy",
        "roadmap": [{"item": "a", "state": "next", "agent": "hush-agent"}],
        "lanes": [{"lane": "l", "agents": ["hush-agent", "web-dev"]}],
        "needs_human": [{"item": "b", "agent": "web-dev"}],
    }
    write_json_atomic(fleetreport.report_path(normal, "proj"), card)
    argv = ["fleet-report", "show", "--fleet", "proj", *flags]
    rc, out, err = _run(call, capsys, *argv)
    assert rc == 0 and callview.NOT_SHOWN in out and "web-dev" in out
    _clean(out, err)
    assert "hush-agent" in _run(normal, capsys, *argv)[1]


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_a_private_fleet_s_card_on_a_call_answers_like_no_card(views, capsys, flags):
    normal, call = views
    argv = ["fleet-report", "show", "--fleet"]
    private = _run(call, capsys, *argv, "hush", *flags)
    empty = _run(call, capsys, *argv, "nocard", *flags)
    assert private == (empty[0], empty[1], empty[2].replace("nocard", "hush"))
    assert "private" not in private[2] and "no report for fleet" in private[2]
    assert privacy.STUB in _run(normal, capsys, *argv, "hush", *flags)[2]  # off a call as before


def _fleet_card(cfg, fleet):
    write_json_atomic(
        fleetreport.report_path(cfg, fleet),
        {
            "v": 1,
            "fleet": fleet,
            "manager": "hush-agent",
            "ts": "2026-12-29T00:00:00Z",
            "cooking": "SECRET-COOKING",
            "needs_human": [{"item": "SECRET-ASK", "agent": "hush-agent"}],
        },
    )


@pytest.mark.parametrize("flags", [[], ["--warm"], ["--warm", "--force"], ["--bench"]])
def test_view_shows_and_caches_nothing_of_a_private_fleet(views, capsys, monkeypatch, flags):
    monkeypatch.setattr(fleetview, "dash_user", lambda cfg, fleet: [])
    for cfg in views:
        _fleet_card(cfg, "hush")
        old = {"fleet": "hush", "report": {"cooking": "SECRET-CACHED"}}
        fleetview.write_cache(cfg, "hush", old, 1.0)
        folder = os.path.dirname(fleetview.cache_path(cfg, "hush"))
        before = sorted(os.listdir(folder))
        rc, out, err = _run(cfg, capsys, "fleet-report", "view", "--fleet", "hush", *flags)
        assert "SECRET" not in out + err
        assert sorted(os.listdir(folder)) == before
        assert fleetview.read_cache(cfg, "hush")["at"] == 1.0
        if "--warm" in flags:
            assert (rc, out, err) == (0, "", "")
    if "--warm" not in flags:
        normal, call = views
        argv = ["fleet-report", "view", "--fleet"]
        rc, _out, err = _run(normal, capsys, *argv, "hush", *flags)
        assert rc == privacy.EXIT_PRIVATE and privacy.STUB in err
        private = _run(call, capsys, *argv, "hush", *flags)
        empty = _run(call, capsys, *argv, "nocard", *flags)
        assert private == (empty[0], empty[1], empty[2].replace("nocard", "hush"))
        assert private[0] == EXIT_FAILED and "no report for fleet" in private[2]


def test_view_s_pager_shows_the_stub_for_a_private_fleet(views, capsys, monkeypatch):
    normal = views[0]
    _fleet_card(normal, "hush")
    drawn = []
    monkeypatch.setattr(fleetview.viewer, "run", lambda source: not drawn.append(source(80, False)))
    out = io.StringIO()
    out.isatty = lambda: True
    rc = fleetview.run(normal, None, ["--fleet", "hush", "--pager"], out)
    assert rc == privacy.EXIT_PRIVATE and out.getvalue() == "" == capsys.readouterr().err
    assert privacy.STUB in drawn[0][1] and "SECRET" not in drawn[0][1]


def test_view_of_an_ordinary_card_names_no_private_agent_on_a_call(views, capsys, monkeypatch):
    monkeypatch.setattr(fleetview, "dash_user", lambda cfg, fleet: [])
    normal, call = views
    for cfg in views:
        _fleet_card(cfg, "web")
    argv = ["fleet-report", "view", "--fleet", "web", "--no-color"]
    rc, out, _err = _run(normal, capsys, *argv)
    assert rc == 0 and "SECRET-ASK" in out and "hush-agent" in out
    rc, out, err = _run(call, capsys, *argv)
    assert rc == 0 and "SECRET-ASK" in out and callview.NOT_SHOWN in out
    _clean(out, err)
    # the pager's feed too, also from a cache an ordinary caller filled
    fleetview.write_cache(call, "web", fleetview.build(normal, "web", 1.0), 1e12)
    body = fleetview._source(call, "web", False)(80, False)[1]
    assert callview.NOT_SHOWN in body and "hush-agent" not in body
    assert fleetview.read_cache(call, "web")["report"]["manager"] == "hush-agent"


def test_an_open_view_goes_dark_when_its_fleet_turns_private(views, monkeypatch):
    monkeypatch.setattr(fleetview, "dash_user", lambda cfg, fleet: [])
    normal = views[0]
    _fleet_card(normal, "web")
    source = fleetview._source(normal, "web", False)
    assert "SECRET-ASK" in source(80, False)[1]
    cached = fleetview.read_cache(normal, "web")
    assert privacy.command(normal, ["Org", "on"], "web") == 0
    privacy.reset()
    for force in (False, True):
        body = source(80, force)[1]
        assert privacy.STUB in body and "SECRET" not in body
    assert fleetview.read_cache(normal, "web") == cached


@pytest.mark.parametrize("report", [True, False])
def test_view_on_a_call_leaves_out_a_private_agent_s_last_messages(views, monkeypatch, report):
    rows = [
        {"agent": name, "text": f"said-{name}", "reply": f"back-{name}", "ts": ""}
        for name in ("hush-agent", "web-dev")
    ]
    normal, call = views
    monkeypatch.setattr(fleetview, "dash_user", lambda cfg, fleet: rows)
    if report:
        _fleet_card(normal, "web")
    data = fleetview.build(normal, "web", 1.0)
    assert fleetview._heard(normal, data) == data and "said-hush-agent" in json.dumps(data)
    heard = json.dumps(fleetview._heard(call, data))
    assert "said-web-dev" in heard and "back-web-dev" in heard
    _clean(heard, fleetview.render(fleetview._heard(call, data), 80, color=False))
