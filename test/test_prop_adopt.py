"""Adopt as properties (Fable lane 4, implicit invariants; theme: adopt).

`cct adopt <uuid> --as <name>` brings a conversation born outside cct under a name. Its module
says "a uuid already held by a mapping is never adopted twice", and everything after it (resume,
branch, send) leans on the stronger, unwritten reading: ONE CONVERSATION HAS ONE NAME, whichever
of its files a caller names. Stated against the real `cct.adopt.adopt` (the real
`create_session` under it; only the tmux pane, the launch confirm and the titler are stubbed),
over generated worlds of rolled conversations and programs of adopts, `--id` spawns, archives,
kills and wakes, and resumes that settle a rolled pointer, each run in file mode AND in DB mode:

  A1  THE LIST IS THE COMPLEMENT. A transcript is offered for adoption exactly when it is in no
      saved mapping's lineage, active or archived: the recorded history, the stored uuid and
      every file from there to the end of its chain.
  A2  ADOPT DECIDES BY THE SAME RULE, asked of the target's whole chain. An adopt is accepted
      exactly when neither its target nor a file the target rolled into is held, and the `--as`
      name is free (no mapping, no archive, nothing live). The list does not walk the chain of
      every unowned file, so it can still show a file that rolled into an owned conversation
      whose mapping has no history of it; adopt refuses that one.
      A file the conversation of a LIVE name is in is refused whichever file is named (#1456).
  A3  A REFUSED ADOPT CHANGES NOTHING: no record, no journal row, no new host.
  A4  AN ACCEPTED ADOPT IS ONE WRITE: one new name holding exactly that uuid as a resumed
      conversation in the transcript's own folder, one store event, and the journal still
      replays to the records on disk. The target is then no longer offered.
  A5  THE TWO MODES DECIDE ALIKE (the differential oracle of this lane): every step is accepted
      or refused in file mode exactly as in DB mode, with the same names, conversations and
      offer list afterwards.

Three counterexamples this file found, now fixed; the last three tests keep them that way:

  X14 A conversation that rolled keeps its older files. Only the stored uuid and the END of its
      chain counted as held, so a file BETWEEN the two (the owner rolled twice while live) and
      every file BEHIND a settled pointer (the owner's own `history`) was offered and adopted.
      The new name then resolved forward into the owner's conversation. Both modes. (A live
      owner's conversation was refused since #1456; the file was still offered.)
  X15 A live codex agent whose conversation id has not been captured yet holds no uuid, so its
      own rollout was offered and adopted: a second engine on a conversation that is running.
  X16 The journal had an `adopt` op that replays, and no writer: an adopt was journaled as a
      plain `spawn`, so the log could not tell an adopted conversation from one cct started.

Not covered here: adopt by title (test_adp.py), the opencode refusal, the `/proc` holder scan
(ADP-09), and what the engine itself does when asked to resume a file that rolled.
"""

import contextlib
import io
import itertools
import json
import os
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import adopt, db, ids, journal, lifecycle, mapping, transcripts
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World, _record_res, settle_rolled_pointer

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2, 3, 4)]
NAME = st.sampled_from(["a", "b", "c"])
CONV = st.sampled_from(UUIDS)
# which of the four files ends in a `continued-in` row naming the next one
LINKS = st.tuples(st.booleans(), st.booleans(), st.booleans())
STEP = st.one_of(
    st.tuples(st.just("adopt"), NAME, CONV),
    st.tuples(st.just("spawn"), NAME, CONV),
    st.tuples(st.sampled_from(["archive", "live", "settle"]), NAME, st.just("")),
)
# two worlds per example, one of them with a database: a third of the profile's examples
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("adopt")


class _World(World):
    """The real world, with the set of live tmux hosts held in memory."""

    def __init__(self, cfg):
        super().__init__(cfg)
        self.live = set()

    def has_live(self, name):
        return name in self.live

    def live_names(self):
        return sorted(self.live)


def _world(home, *, db_mode, links=(False, False, False)):
    d = home / f"w{next(_seq)}"
    env = {
        "HOME": str(d),
        "CCT_DIR": str(d / "cct"),
        "CCT_ROOT": str(d),
        "CCT_TEST_MODE": "1",
        "CCT_PTY_DEFAULT": "off",
        "PATH": os.environ["PATH"],
    }
    if db_mode:
        on = {"CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "mappings"}
        env = {**env, **on, "CCT_DB_DIR": str(d / "db")}
    cfg = Config.from_env(env)
    if db_mode:
        db.init(cfg)
    for i, uuid in enumerate(UUIDS):
        _transcript(cfg, uuid, UUIDS[i + 1] if i < len(links) and links[i] else "")
    return _World(cfg)


def _transcript(cfg, uuid, rolled_into):
    """One claude transcript: a turn, then (rolled) the row that names its successor."""
    jf = transcripts.transcript_path(cfg, cfg.env["HOME"], uuid)
    os.makedirs(os.path.dirname(jf), exist_ok=True)
    rows = [
        {"type": "user", "sessionId": uuid, "cwd": cfg.env["HOME"], "timestamp": "2026-10-04T00"},
        {"type": "assistant", "sessionId": uuid, "timestamp": "2026-10-04T01"},
    ]
    if rolled_into:
        rows.append(
            {
                "type": "continued-in",
                "sessionId": uuid,
                "continuedInSessionId": rolled_into,
                "timestamp": "2026-10-04T02",
            }
        )
    with open(jf, "w") as fh:
        fh.write("".join(json.dumps(r) + "\n" for r in rows))


def _adopt(world, uuid, name):
    """`cct adopt <uuid> --as <name>` with everything real except the pane."""

    def pane(_cfg, _world, launched, *_a, **_k):
        world.live.add(launched)

    quiet = io.StringIO()
    with (
        mock.patch.object(lifecycle, "_launch_pane", pane),
        mock.patch.object(lifecycle, "_confirm_steps", return_value=iter(())),
        mock.patch.object(lifecycle, "_spawn_titler", return_value=None),
        contextlib.redirect_stdout(quiet),
        contextlib.redirect_stderr(quiet),
    ):
        adopt.adopt(world.cfg, world, uuid, name)


def _do(world, step):
    verb, name, arg = step
    cfg = world.cfg
    if verb == "adopt":
        _adopt(world, arg, name)
    elif verb == "spawn":  # `cct <name> --id <uuid>`, dormant afterwards
        mapping.refuse_archived(cfg, name, ident=arg)
        mapping.upsert(cfg, name, cwd=cfg.env["HOME"], uuid=arg, engine="claude")
    elif verb == "archive":
        mapping.archive_mapping(cfg, name, check=lambda _m: None)
        world.live.discard(name)
    elif verb == "live":  # a kill, or a wake
        world.live.symmetric_difference_update({name})
    else:  # settle: what every resume does first, follow the chain and repoint when dormant
        res = _record_res(cfg, name, mapping.load(cfg, name), force_new=False)
        settle_rolled_pointer(world, name, res)


def _try(world, step):
    """True when the step was accepted."""
    try:
        _do(world, step)
    except CctError:
        return False
    return True


def _onward(links, uuid):
    """`uuid` and every file its conversation rolled into (the model's own walk)."""
    first = i = UUIDS.index(uuid)
    while i < len(links) and links[i]:
        i += 1
    return UUIDS[first : i + 1]


def _stored(cfg):
    """name -> stored uuid, over the active and the archived mappings."""
    active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
    archived = {n: mapping.load_archived(cfg, n)["uuid"] for n in mapping.archived_names(cfg)}
    return active, archived


def _held(cfg, links):
    saved = [mapping.load(cfg, n) for n in mapping.all_names(cfg)]
    saved += [mapping.load_archived(cfg, n) for n in mapping.archived_names(cfg)]
    behind = {h["uuid"] for m in saved for h in m.get("history", [])}
    return behind.union(*(_onward(links, m["uuid"]) for m in saved))


def _written(world, links):
    """The last file of every conversation a live name is on: its engine writes there."""
    active, _archived = _stored(world.cfg)
    return {_onward(links, u)[-1] for n, u in active.items() if n in world.live}


def _offered(cfg):
    return {e["uuid"] for e in adopt.unmanaged_transcripts(cfg, with_preview=False)}


def _snapshot(world):
    cfg = world.cfg
    events = [e["op"] for e in journal.read_events(cfg) if e.get("op") in journal.STORE_OPS]
    return dict(ids.iter_raw_records(cfg)), events, set(world.live)


def _skipped(world, links, step):
    """Steps left out: nothing to act on, or file mode is known to differ (earlier X numbers)."""
    verb, name, _arg = step
    active, archived = _stored(world.cfg)
    if verb in ("adopt", "spawn"):
        return False
    if name not in active:
        return True  # nothing to archive (X11), wake or resume
    end = _onward(links, active[name])[-1]
    others = [u for n, u in {**archived, **active}.items() if n != name]
    return verb == "settle" and end in others  # X5: file mode repoints onto an owned uuid


@FEWER
@given(LINKS, st.lists(STEP, max_size=8))
@example(
    (True, True, False),
    [("adopt", "a", UUIDS[2]), ("adopt", "b", UUIDS[0]), ("adopt", "a", UUIDS[3]),
     ("adopt", "b", UUIDS[3]), ("live", "a", ""), ("spawn", "b", UUIDS[0]), ("settle", "b", ""),
     ("archive", "b", ""), ("adopt", "b", UUIDS[3]), ("adopt", "c", UUIDS[2]),
     ("archive", "a", ""), ("spawn", "c", UUIDS[3]), ("adopt", "c", UUIDS[3]),
     ("live", "c", ""), ("settle", "c", ""), ("live", "c", ""), ("settle", "c", "")],
)  # fmt: skip
# the same with the owner stopped first: then its older file is taken (X14)
@example(
    (True, True, False),
    [("adopt", "a", UUIDS[2]), ("live", "a", ""), ("adopt", "b", UUIDS[0]),
     ("adopt", "a", UUIDS[3]), ("adopt", "b", UUIDS[3]), ("spawn", "b", UUIDS[0]),
     ("settle", "b", ""),
     ("archive", "b", ""), ("adopt", "b", UUIDS[3]), ("adopt", "c", UUIDS[2]),
     ("archive", "a", ""), ("spawn", "c", UUIDS[3]), ("adopt", "c", UUIDS[3]),
     ("live", "c", ""), ("settle", "c", ""), ("live", "c", ""), ("settle", "c", "")],
)  # fmt: skip
def test_a1_to_a5_adopt_takes_exactly_what_nobody_holds_in_both_modes(home, links, steps):
    files = _world(home, db_mode=False, links=links)
    base = _world(home, db_mode=True, links=links)
    for step in steps:
        if _skipped(base, links, step):
            continue
        verb, name, uuid = step
        active, archived = _stored(base.cfg)
        chain = set(_onward(links, uuid or UUIDS[0]))
        free = not chain & _held(base.cfg, links) and name not in {*active, *archived}
        free = free and not (uuid and _onward(links, uuid)[-1] in _written(base, links))
        before = _snapshot(files), _snapshot(base)
        accepted = _try(base, step)
        assert _try(files, step) == accepted, step  # A5: the same decision ...
        assert _stored(files.cfg) == _stored(base.cfg), step  # ... and the same names
        assert files.live == base.live, step
        for world in (files, base):
            cfg = world.cfg
            assert _offered(cfg) == set(UUIDS) - _held(cfg, links), step  # A1
            assert journal.replay(cfg) == dict(ids.iter_raw_records(cfg)), step  # A4
        if verb != "adopt":
            continue
        assert accepted == free, step  # A2
        after = _snapshot(files), _snapshot(base)
        if not accepted:
            assert after == before, step  # A3
            continue
        for world, (records, events, live), (_, events_before, live_before) in zip(
            (files, base), after, before, strict=True
        ):
            m = mapping.load(world.cfg, name)
            assert (m["uuid"], m["engine"], m["resume_status"], m["cwd"]) == (
                uuid, "claude", "resumed", world.cfg.env["HOME"],
            )  # fmt: skip
            assert len(events) == len(events_before) + 1 and live == live_before | {name}
            assert sum(r["name"] == name for r in records.values()) == 1


def _rolled_owner(home, *, db_mode, stored_at):
    """Owner `a` of ONE conversation in three files, its pointer on file `stored_at`.

    Built the way it happens: the conversation is adopted in its first file, each resume
    settles the pointer onto the file it has reached so far, and it rolls on while live.
    """
    world = _world(home, db_mode=db_mode)
    _do(world, ("adopt", "a", UUIDS[0]))
    for i in range(2):
        _transcript(world.cfg, UUIDS[i], UUIDS[i + 1])
        if i < stored_at:
            world.live.discard("a")
            _do(world, ("settle", "a", ""))
            world.live.add("a")
    return world


@given(st.booleans(), st.sampled_from([0, 1, 2]), st.sampled_from([0, 1, 2]), st.booleans())
@example(False, 0, 1, True)  # between the stored file and the end, the owner live
@example(True, 2, 0, False)  # behind a settled pointer, in the owner's own history
def test_x14_no_file_of_a_held_conversation_is_offered_or_adopted(home, db_mode, at, file, up):
    world = _rolled_owner(home, db_mode=db_mode, stored_at=at)
    world.live = {"a"} if up else set()
    offered = _offered(world.cfg) & set(UUIDS[:3])
    taken = _try(world, ("adopt", "b", UUIDS[file]))
    assert (offered, taken, mapping.all_names(world.cfg)) == (set(), False, ["a"])


def test_x15_the_rollout_of_a_live_codex_agent_is_not_adopted(home):
    world = _world(home, db_mode=False)
    cfg = world.cfg
    day = os.path.join(cfg.codex_dir, "sessions", "2026", "12", "23")
    os.makedirs(day)
    with open(os.path.join(day, "rollout-1.jsonl"), "w") as fh:
        meta = {"type": "session_meta", "payload": {"id": UUIDS[0], "cwd": cfg.env["HOME"]}}
        fh.write(json.dumps(meta) + "\n")
    mapping.upsert(cfg, "a", cwd=cfg.env["HOME"], engine="codex")  # launched, id not captured
    world.live.add("a")
    listed = [r["uuid"] for r in adopt.unmanaged_all(cfg, unscoped=True) if r["engine"] == "codex"]
    taken = _try(world, ("adopt", "b", UUIDS[0]))
    assert (listed, taken) == ([], False)


def test_x16_the_journal_says_a_conversation_was_adopted(home):
    world = _world(home, db_mode=False)
    _do(world, ("adopt", "a", UUIDS[0]))
    ops = _snapshot(world)[1]
    assert ops[-1] == "adopt" or "adopt" not in journal.STORE_OPS
