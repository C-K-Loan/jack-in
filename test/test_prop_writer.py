"""No path attaches a second writer to a conversation that is live anywhere (P1 safety).

Two engines on one transcript corrupt it. The rule: whatever name, title, `--id` or `--new` is
asked for, cct never opens a conversation another LIVE agent is writing, and the refusal names
that agent. "Live" is a tmux session, or an engine whose pty holder still runs after the pane
died ("kept" once the holder says so, "closing" before that).
A conversation that rolled into a new file is one conversation: any of its ids counts.

The property runs `resolve` over generated stores; the plain tests pin `lifecycle`'s own check,
which every launch that does not go through `resolve` (restore, recover, a send's wake) meets.
"""

import json
import os

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from conftest import FakeWorld, Iso
from hypothesis import example, given
from hypothesis import strategies as st
from test_chain import write_chain

from cct import lifecycle, mapping, ptyholder, resolve, rollback
from cct.errors import CctError
from cct.resolve import Resolution, SpawnArgs

OWNERS = ("alpha", "bravo")  # agents with a record and a conversation
LIVENESS = st.sampled_from(["dormant", "live", "kept", "closing"])
HELD = {"kept": "orphaned", "closing": "attached"}  # -> the state its holder recorded
AGENT = st.tuples(LIVENESS, st.integers(1, 3), st.integers(0, 2))  # state, files, stored file
ASK = st.fixed_dictionaries(
    {
        "target": st.sampled_from([*OWNERS, "unmapped"]),
        "two_arg": st.booleans(),
        "new": st.booleans(),
        "id": st.none() | st.tuples(st.sampled_from(OWNERS), st.integers(0, 2)),
        "title": st.none() | st.sampled_from(OWNERS),  # whose conversation is titled `target`
    }
)


def _keep_engine(iso, name, state="orphaned"):
    """A holder that kept `name`'s engine without a pane; this test process plays both."""
    cfg = iso.cfg
    ident = mapping.session_ident(mapping.load(cfg, name), name)
    ptyholder.ensure_dir(cfg)
    me, start = os.getpid(), ptyholder._proc_start(os.getpid())
    rec = {"state": state, "launch": "t", "holder_pid": me, "engine_pid": me}
    with open(ptyholder.record_path(cfg, ident), "w") as fh:
        json.dump({**rec, "holder_start": start, "engine_start": start}, fh)
    open(ptyholder.holder_path(cfg, ident), "w").close()


def _ask(target, *, two_arg=False, new=False, id_=None, title=None):
    return {"target": target, "two_arg": two_arg, "new": new, "id": id_, "title": title}


@given(st.tuples(AGENT, AGENT), ASK)
@example((("live", 1, 0), ("dormant", 1, 0)), _ask("unmapped", new=True, title="alpha"))  # B1
@example((("live", 1, 0), ("dormant", 1, 0)), _ask("unmapped", id_=("alpha", 0)))  # B2
@example((("live", 1, 0), ("dormant", 1, 0)), _ask("bravo", two_arg=True, id_=("alpha", 0)))
@example((("live", 3, 2), ("dormant", 1, 0)), _ask("unmapped", id_=("alpha", 0)))  # an older file
@example((("kept", 2, 0), ("dormant", 1, 0)), _ask("unmapped", id_=("alpha", 1)))
@example((("kept", 1, 0), ("dormant", 1, 0)), _ask("alpha", id_=("bravo", 0)))  # would reattach
@example((("closing", 2, 0), ("dormant", 1, 0)), _ask("unmapped", id_=("alpha", 1)))
@example((("kept", 1, 0), ("dormant", 1, 0)), _ask("alpha"))  # its own name reattaches
def test_resolve_never_opens_a_conversation_live_under_another_name(agents, ask):
    iso = Iso()
    names = {a: iso.name(a) + "-dev" for a in (*OWNERS, "unmapped")}
    state, files, owner_of = {}, {}, {}
    for who, (alive, n, stored) in zip(OWNERS, agents, strict=True):
        state[who], files[who] = alive, write_chain(iso, *[1] * n)
        owner_of.update(dict.fromkeys(files[who], who))
        iso.write_mapping(names[who], uuid=files[who][min(stored, n - 1)], pty=alive in HELD)
        if alive in HELD:
            _keep_engine(iso, names[who], HELD[alive])
    world = FakeWorld(iso.cfg, live=[names[a] for a in OWNERS if state[a] == "live"])
    target, titled = ask["target"], ask["title"]
    if titled:
        uuid = files[titled][-1]
        jf = iso.transcript_path(iso.agent_root, uuid)
        world.titles = {names[target]: [(0.0, uuid, iso.agent_root, jf)]}
    sa = SpawnArgs(
        positionals=[iso.name(target), "dev"] if ask["two_arg"] else [names[target]],
        force_new=ask["new"],
        id_uuid=files[ask["id"][0]][min(ask["id"][1], len(files[ask["id"][0]]) - 1)]
        if ask["id"]
        else "",
    )
    # the conversation this ask is about, and whether another live agent is writing it
    by_title = not ask["id"] and target == "unmapped"
    wanted = ask["id"][0] if ask["id"] else titled if by_title else target
    taken = bool(wanted) and wanted != target and state[wanted] != "dormant"

    leaves = state.get(target) == "kept" and wanted != target  # its own engine writes another one
    if leaves or (taken and state.get(target) != "live" and not (by_title and ask["new"])):
        with pytest.raises(CctError, match=names[target if leaves else wanted]) as e:
            resolve.resolve(iso.cfg, world, sa)
        assert e.value.exit_code == 3
        return
    res = resolve.resolve(iso.cfg, world, sa)
    assert res.name == names[target]
    if state.get(target) == "live":
        assert res.mode == "attach"
    elif taken:  # only `--new` gets past a live title, and only to an EMPTY conversation
        assert (res.mode, res.uuid) == ("fresh", "")
    else:  # nothing else is refused, and it opens the conversation that was asked for
        assert owner_of.get(res.uuid) == wanted


def _shared(iso, monkeypatch):
    """`mine` was resolved while dormant; `other` is live on the same (rolled) conversation."""
    old, new = write_chain(iso, 1, 1)
    mine, other = iso.name("mine"), iso.name("other")
    iso.write_mapping(mine, uuid=old)
    iso.write_mapping(other, uuid=new)
    touched = []
    monkeypatch.setattr(lifecycle, "_kill_and_wait", lambda *a, **k: touched.append(a))
    monkeypatch.setattr(lifecycle, "_launch_prepared", lambda *a, **k: touched.append(a))
    return mine, other, old, touched


@pytest.mark.parametrize("mode", ["resume", "fresh"])  # fresh: a uuid pinned with --session-id
def test_a_launch_that_skips_resolve_is_refused_too(iso, monkeypatch, mode):
    mine, other, uuid, touched = _shared(iso, monkeypatch)
    world = FakeWorld(iso.cfg, live=[other])
    res = Resolution(name=mine, mode=mode, uuid=uuid, cwd=iso.agent_root)
    with pytest.raises(CctError, match=other):
        lifecycle.create_session(iso.cfg, world, res, SpawnArgs(detach=True))
    assert touched == []


def test_a_refused_restart_leaves_the_running_pane_alone(iso, monkeypatch):
    mine, other, _uuid, touched = _shared(iso, monkeypatch)
    with pytest.raises(CctError, match=other):
        lifecycle.restart(iso.cfg, FakeWorld(iso.cfg, live=[mine, other]), mine)
    assert touched == []


@pytest.mark.parametrize("new", [False, True])
def test_the_two_arg_form_refuses_a_paneless_identity(iso, new):
    """B10: `cct <project> <role>` started a pane over a registered kind=call identity."""
    iso.write_mapping(iso.name("hl") + "-dev", kind="call", uuid="", cwd="")
    sa = SpawnArgs(positionals=[iso.name("hl"), "dev"], force_new=new)
    with pytest.raises(CctError, match="pane-less") as e:
        resolve.resolve(iso.cfg, FakeWorld(iso.cfg), sa)
    assert e.value.exit_code == 2


def test_the_two_arg_id_form_resumes_in_the_transcripts_folder(iso):
    repo = iso.repo("idcwd")
    uuid, _ = iso.seed_transcript(repo)
    sa = SpawnArgs(positionals=[iso.name("idnew"), "dev"], id_uuid=uuid)
    assert resolve.resolve(iso.cfg, FakeWorld(iso.cfg), sa).cwd == repo


def test_no_kept_engine_without_a_pty_folder_or_with_an_empty_one(iso, tmp_path):
    object.__setattr__(cfg := iso.cfg, "pty_dir", str(tmp_path / "pty"))
    assert resolve._held_names(cfg, {}) == []
    ptyholder.ensure_dir(cfg)
    assert resolve._held_names(cfg, {}) == []


def test_an_id_launch_never_moves_a_name_off_its_kept_engine(iso, monkeypatch):
    """Review of #1456: `alpha --id Y` recorded Y but reattached the engine that writes X, so
    `beta --id X` found no owner and became X's second writer. Driven through the launch too."""
    (x,), (y,) = write_chain(iso, 1), write_chain(iso, 1)
    alpha, beta = iso.name("alpha"), iso.name("beta")
    cfg, world = iso.cfg, FakeWorld(iso.cfg)
    mapping.upsert(cfg, alpha, cwd=iso.agent_root, uuid=x, engine="claude", pty=True)
    _keep_engine(iso, alpha)
    launched = []
    monkeypatch.setattr(lifecycle, "_launch_prepared", lambda *a, **k: launched.append(a))
    res = Resolution(name=alpha, mode="resume", uuid=y, cwd=iso.agent_root)
    with pytest.raises(CctError, match=f"cct kill {alpha}"):
        lifecycle.create_session(cfg, world, res, SpawnArgs(detach=True, id_uuid=y))
    assert launched == [] and mapping.load(cfg, alpha)["uuid"] == x
    with pytest.raises(CctError, match=alpha):
        resolve.resolve(cfg, world, SpawnArgs(positionals=[beta], id_uuid=x))


def test_a_rollback_never_moves_a_name_off_its_kept_engine(iso, monkeypatch):
    (x,) = write_chain(iso, 2)
    name = iso.name("rolled")
    iso.write_mapping(name, uuid=x, pty=True)
    _keep_engine(iso, name)
    monkeypatch.setattr(lifecycle, "self_session_id", lambda *a: ("", lifecycle.SELF_BARE))
    with pytest.raises(CctError, match="its engine still runs"):
        rollback._apply(iso.cfg, FakeWorld(iso.cfg), name, (1, ""), ("", "", None), None, None)
    assert iso.read_mapping(name)["uuid"] == x


@pytest.mark.parametrize("ends", [False, True])
def test_a_tmux_crash_a_moment_ago_never_moves_a_name_off_its_engine(iso, monkeypatch, ends):
    """Re-check of #1456: `alpha --id Y` while the record still says "attached"; the holder says
    "orphaned" during the launch's wait. Only an engine that really ENDED lets the move through."""
    (x,), (y,) = write_chain(iso, 1), write_chain(iso, 1)
    alpha, beta = iso.name("alpha"), iso.name("beta")
    cfg, world = iso.cfg, FakeWorld(iso.cfg)
    mapping.upsert(cfg, alpha, cwd=iso.agent_root, uuid=x, engine="claude", pty=True)
    _keep_engine(iso, alpha, "attached")
    real_wait, launched = lifecycle._wait_pty_engine_gone, []

    def wait(cfg, ident):
        if ends:
            os.unlink(ptyholder.record_path(cfg, ident))
        else:
            _keep_engine(iso, alpha)
        return real_wait(cfg, ident, 0)

    monkeypatch.setattr(lifecycle, "_wait_pty_engine_gone", wait)
    monkeypatch.setattr(lifecycle, "_launch_prepared", lambda *a, **k: launched.append(a) or {})
    monkeypatch.setattr(lifecycle, "_confirm_steps", lambda *a: iter(()))
    sa = SpawnArgs(positionals=[alpha], id_uuid=y, detach=True)
    res = resolve.resolve(cfg, world, sa)  # accepted: nothing says "orphaned" yet
    if ends:
        lifecycle.create_session(cfg, world, res, sa)
        assert len(launched) == 1
        return
    with pytest.raises(CctError, match=f"cct kill {alpha}"):
        lifecycle.create_session(cfg, world, res, sa)
    assert launched == [] and mapping.load(cfg, alpha)["uuid"] == x
    with pytest.raises(CctError, match=alpha):
        resolve.resolve(cfg, world, SpawnArgs(positionals=[beta], id_uuid=x))


def test_a_kept_engine_on_the_rolled_conversation_is_reattached_without_a_wait(iso, monkeypatch):
    old, new = write_chain(iso, 1, 1)
    name = iso.name("rolledkept")
    iso.write_mapping(name, uuid=old, pty=True)
    _keep_engine(iso, name)
    waits = []
    monkeypatch.setattr(lifecycle, "_wait_pty_engine_gone", lambda *a: waits.append(a))
    lifecycle._await_engine_left_behind(iso.cfg, name, mapping.load(iso.cfg, name), new)
    lifecycle._await_engine_left_behind(iso.cfg, name, {"uuid": old}, "other")  # no pty: no holder
    assert waits == []


@pytest.mark.parametrize(
    ("mode", "asks", "settles"),
    [("resume", True, True), ("resume", False, False), ("fresh", True, False)],
)
def test_only_a_resume_of_a_known_conversation_settles_the_pointer(iso, mode, asks, settles):
    """A fresh start, or a record without a conversation, leaves the recorded id as it is."""
    old, new = write_chain(iso, 1, 1)
    name = iso.name("settle")
    iso.write_mapping(name, uuid=old)
    res = Resolution(name=name, mode=mode, uuid=new if asks else "", cwd=iso.agent_root)
    resolve.settle_rolled_pointer(FakeWorld(iso.cfg), name, res)
    assert mapping.load(iso.cfg, name)["uuid"] == (new if settles else old)
