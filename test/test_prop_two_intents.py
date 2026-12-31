"""Two intents in one verb (Fable lane 4, implicit invariants; theme: the archive guard's write).

Two spawns are two writes. `cct <name> --force-new-identity` on an archived name first sets the
archived identity aside (`<name>-archived-<time>`) and then writes the new one; `cct <name> --id
<uuid>` on the tombstone of a move first supersedes the tombstone (DB mode: it is unarchived;
file mode: renamed `<name>-moved-<time>`) and then writes the returning conversation. The first
write is made by the GUARD (`mapping.refuse_archived`, called from `resolve`), the second by the
launch, and everything a spawn can still refuse sits between them. Nothing says what a caller may
assume when the verb stops there. Stated against the real `cct.mapping` facade on a replica host
(the real `dbq` journal and `dbmappingmirror`, `db.apply_lines` on an in-process primary, only the
ssh transport is a function), with the same verb run once on a primary as the oracle:

  T1  THE PREFLIGHT IS THE GUARD. `--would-accept` (the `cct move` preflight) answers exactly as
      the real guard does, in file mode and in DB mode, and changes nothing.
  T2  NOTHING IS LOST. Wherever the verb stops (either hop unreached, dropped once or twice, its
      answer lost, the writer killed after the commit, the spawn refused between the two writes)
      every archived identity is still there with its conversation.
  T3  SAID AGAIN, IT ENDS WHERE ONE CLEAN RUN ENDS. After the fault, one drain, one pull and the
      same verb once more leave the names, conversations and tombstones a fault-free run leaves,
      nothing pending, the files equal to the rows.

Two counterexamples, the last two tests (strict xfail: no fix PR yet; write-up with the repro in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 5"). Both run the real `cct` spawn verb
with a `--cwd` that is not there, which is refused as a usage error:

  X18 A refused move back leaves the tombstone as it was: FALSE in both modes. DB mode leaves the
      name ACTIVE here with the conversation (the mover can then not take its source back: the
      name is claimed); file mode leaves the name free and the tombstone under another name.
  X19 A refused `--force-new-identity` leaves the archived name reserved: FALSE in both modes.
      The archived identity is set aside, and a plain `cct <name>` now mints a new one.

Not covered here: `cct move` itself (two hosts and ssh), and a move back in file mode past the
guard (X9 refuses it).
"""

import contextlib
import io
import itertools
import re
from types import SimpleNamespace
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, db, dbmappings, dbq, ids, journal, lifecycle, mapping, outbox, remote
from cct.config import Config
from cct.errors import EXIT_FAILED, CctError
from cct.resolve import World

_seq = itertools.count()
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2)]
NAME = st.sampled_from(["a", "b"])
STEP = st.one_of(
    st.tuples(st.sampled_from(["spawn", "new", "fields"]), NAME, st.sampled_from(["", *UUIDS])),
    st.tuples(st.just("archive"), NAME, st.sampled_from(["", "hostb"])),
    st.tuples(st.sampled_from(["unarchive", "pull"]), NAME, st.just("")),
)
# what the link does on each try of one hop; `kill` ends the writer after the commit
LINK = {"drop": ["drop"], "lost": ["lost", "lost"], "drop2": ["drop", "drop"], "kill": ["kill"]}
LINK["down"] = ["down", "down"]
# where a spawn stops: at its first write (the guard's) or its second, and how; `refused` is the
# spawn refusing between the two (a folder that is gone, an engine that does not start)
CUT = st.tuples(st.sampled_from([1, 2]), st.sampled_from(["", *LINK, "refused"]))
ASIDE = re.compile(r"-archived-\w+(-\d+)?$")  # `<name>-archived-<UTC time>[-<n>]`, set aside
# three databases per example: a third of the profile's examples, with long programs
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("twointents")


class _Link:
    """The ssh hop to the primary as a function, with the mishaps planned for the next tries."""

    def __init__(self, primary):
        self.primary, self.plan = primary, []

    def run_io(self, _cfg, _host, _argv, *, input, deadline):  # noqa: A002 - transport
        mishap = self.plan.pop(0) if self.plan else ""
        if mishap == "down":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"connect refused")
        answer = db.apply_lines(self.primary, input.decode(), atomic=False, snapshot=False)
        if mishap == "kill":
            raise SystemExit("the writer was killed after the primary committed")
        if mishap == "lost":
            raise remote._lost_answer("no answer within the deadline")
        if mishap == "drop":
            return SimpleNamespace(returncode=255, stdout=b"", stderr=b"connection reset")
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")


class _World(World):
    """The real world with no tmux host live (and none asked)."""

    def has_live(self, _name):
        return False


def _env(d):
    return {"HOME": str(d), "CCT_ROOT": str(d), "CCT_TEST_MODE": "1", "CCT_DIR": str(d / "cct")}


def _cfg(home, *, db_mode):
    """One host on its own: its mappings in files, or in a database it is the primary of."""
    d = home / f"w{next(_seq)}"
    if not db_mode:
        return Config.from_env(_env(d))
    on = {"CCT_DB": "on", "CCT_DB_PRIMARY": "local", "CCT_DB_STORES": "mappings"}
    cfg = Config.from_env({**_env(d), **on})
    db.init(cfg)
    return cfg


def _worlds(home):
    """(primary, a replica host of it, the same host as its own primary: the reference)."""
    d = home / f"w{next(_seq)}"
    env = {**_env(d), "CCT_DB": "on", "CCT_DB_STORES": "mappings", "CCT_HOST": "replica"}
    primary = Config.from_env(
        {**env, "CCT_DIR": str(d / "p"), "CCT_HOST": "primary", "CCT_DB_PRIMARY": "local"}
    )
    replica = Config.from_env({**env, "CCT_DIR": str(d / "r"), "CCT_DB_PRIMARY": "primaryhost"})
    reference = Config.from_env({**env, "CCT_DIR": str(d / "x"), "CCT_DB_PRIMARY": "local"})
    db.init(primary)
    db.init(reference)
    _pull(primary, replica)
    return primary, replica, reference


def _pull(primary, replica):
    body = db.snapshot_bytes(primary)
    db.install_replica(replica, body, db.snapshot_header(primary, body), out=io.StringIO())


def _guard(cfg, step, *, check=False):
    """The archive guard of a spawn, as `resolve` asks it: the FIRST write of a two-intent verb."""
    verb, name, arg = step
    new = verb == "new"
    mapping.refuse_archived(
        cfg, name, force_new=new, new_identity=new, ident="" if new else arg, check=check
    )


def _do(cfg, step, link=None, cut=(0, "")):
    """One verb the way its caller runs it, a spawn stopped at `cut` (which write, how)."""
    verb, name, arg = step
    where, how = cut
    if verb in ("spawn", "new"):  # `cct <name> [--id <uuid>]`, `cct <name> --force-new-identity`
        if where == 1:
            link.plan = list(LINK.get(how, []))
        _guard(cfg, step)
        if how == "refused":
            raise CctError("the spawn is refused after its guard", EXIT_FAILED)
        if where == 2:
            link.plan = list(LINK.get(how, []))
        back = verb == "new" or mapping.comes_back(cfg, name, arg)
        mapping.upsert(cfg, name, cwd="/w", uuid=arg, engine="claude", allow_archived=back)
    elif verb == "fields":
        mapping.set_fields(cfg, name, **({"uuid": arg} if arg else {"model": "m"}))
    else:  # archive (arg: the host of a move, or "") and unarchive
        mapping.archive_mapping(
            cfg, name, restore=verb == "unarchive", moved_to=arg, check=lambda _m: None
        )


def _answer(fn, *args, **kw):
    """ "ok", "killed", or the rc of the refusal."""
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            fn(*args, **kw)
    except SystemExit:
        return "killed"
    except CctError as e:
        return f"rc{e.exit_code}"
    return "ok"


def _view(cfg, aside=ASIDE):
    """What a user can see: names with their conversation, archived names with where they went."""
    active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
    archived = sorted(
        (aside.sub("-archived-<time>", n), m["uuid"], m["archive"].get("moved_to", ""))
        for n in mapping.archived_names(cfg)
        for m in [mapping.load_archived(cfg, n)]
    )
    return active, archived


def _identities(primary, *, archived=0):
    """(cct id, conversation) of every identity the primary holds (or of the archived ones)."""
    query = "SELECT cct_uuid, engine_uuid FROM mappings WHERE archived >= ?"
    with contextlib.closing(db.open_local(primary)) as con:
        return set(con.execute(query, (archived,)))


def _files_are_the_rows(cfg):
    disk = dict(ids.iter_raw_records(cfg))
    rows = {r["cct_uuid"]: r for r in dbmappings._records(cfg) if not mapping.is_archived(r)}
    return journal.replay(cfg) == disk and {
        cid: {**rec, "journal_seq": 0} for cid, rec in disk.items()
    } == {cid: {**rec, "journal_seq": 0} for cid, rec in rows.items()}


@given(st.lists(STEP, max_size=8), st.booleans())
@example(
    [("spawn", "a", UUIDS[0]), ("archive", "a", "hostb"), ("spawn", "a", UUIDS[1]),
     ("spawn", "a", UUIDS[0]), ("archive", "a", ""), ("new", "a", ""), ("pull", "a", "")],
    True,
)  # fmt: skip
@example([("spawn", "a", ""), ("archive", "a", ""), ("spawn", "a", ""), ("new", "a", "")], False)
def test_t1_the_preflight_answers_as_the_guard_and_changes_nothing(home, steps, db_mode):
    cfg = _cfg(home, db_mode=db_mode)
    for step in steps:
        if step[0] in ("spawn", "new"):
            seen = _view(cfg, aside=re.compile("$^"))  # the names as they are stored
            asked = _answer(_guard, cfg, step, check=True)
            assert _view(cfg, aside=re.compile("$^")) == seen, step  # asking changes nothing
            assert asked == _answer(_guard, cfg, step), step  # the same answer as the real guard
        if step[0] != "pull":
            _answer(_do, cfg, step)


@FEWER
@given(st.lists(st.tuples(STEP, CUT), max_size=8))
@example(
    [(("spawn", "b", ""), (2, "")), (("spawn", "a", UUIDS[0]), (2, "lost")),
     (("archive", "a", "hostb"), (0, "")),
     (("spawn", "a", UUIDS[0]), (1, "kill")), (("archive", "a", "hostb"), (0, "")),
     (("spawn", "a", UUIDS[0]), (2, "refused")), (("archive", "a", ""), (0, "")),
     (("new", "a", ""), (1, "drop2")), (("archive", "a", ""), (0, "")),
     (("new", "a", UUIDS[1]), (2, "down")), (("archive", "a", ""), (0, "")),
     (("new", "a", ""), (1, "lost")), (("fields", "a", UUIDS[1]), (0, "")),
     (("pull", "a", ""), (0, "")), (("archive", "a", "hostb"), (0, "")),
     (("spawn", "a", UUIDS[1]), (1, "down")), (("spawn", "b", UUIDS[1]), (2, "drop")),
     (("spawn", "a", UUIDS[1]), (1, "drop")), (("unarchive", "b", ""), (0, "")),
     (("archive", "a", ""), (0, "")), (("new", "a", ""), (2, "kill")),
     (("archive", "a", ""), (0, "")), (("new", "a", ""), (2, "refused"))],
)  # fmt: skip
def test_t2_t3_a_spawn_stopped_between_its_two_writes_loses_nothing_and_can_be_said_again(
    home, prog
):
    primary, replica, reference = _worlds(home)
    link = _Link(primary)
    with (
        mock.patch.object(remote, "run_io", link.run_io),
        mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
    ):
        for step, cut in prog:
            if step[0] == "pull":
                _pull(primary, replica)
                continue
            if step[0] not in ("spawn", "new"):
                assert _answer(_do, replica, step) == _answer(_do, reference, step), step
                continue
            kept = _identities(primary, archived=1)
            got = _answer(_do, replica, step, link, cut)
            link.plan = []
            assert kept <= _identities(primary), (step, cut)  # T2
            if got != "ok":  # T3: settle what is in flight, look, say it again
                with mock.patch.object(outbox, "writer_alive", return_value=False):
                    dbq.drain(replica, "mappings", out=io.StringIO())
                _pull(primary, replica)
                got = _answer(_do, replica, step)
            assert got == _answer(_do, reference, step), (step, cut)
            assert _view(replica) == _view(reference), (step, cut)
            assert dbq.pending(replica, "mappings") == [], (step, cut)
            assert _files_are_the_rows(replica), (step, cut)


def _spawn_with_a_folder_that_is_not_there(cfg, home, *flags):
    """The real `cct a ... --cwd <typo>`: refused as a usage error, after the guard has run."""
    argv = ["a", *flags, "--cwd", str(home / "no-such-folder"), "--detach"]
    with mock.patch.object(cli, "World", _World), contextlib.redirect_stderr(io.StringIO()):
        return _answer(cli.cmd_spawn, cfg, argv)


@pytest.mark.xfail(strict=True, reason="X18: a refused move back supersedes the tombstone")
@given(st.booleans())
def test_x18_a_refused_move_back_leaves_the_tombstone_as_it_was(home, db_mode):
    cfg = _cfg(home, db_mode=db_mode)
    _do(cfg, ("spawn", "a", UUIDS[0]))
    _do(cfg, ("archive", "a", "hostb"))  # `cct move a hostb`: here is the tombstone
    seen = _view(cfg)
    refused = _spawn_with_a_folder_that_is_not_there(cfg, home, "--id", UUIDS[0])
    assert (refused, _view(cfg)) == ("rc1", seen)


@pytest.mark.xfail(strict=True, reason="X19: a refused forced new identity frees the name")
@given(st.booleans())
def test_x19_a_refused_forced_new_identity_leaves_the_archived_name_reserved(home, db_mode):
    cfg = _cfg(home, db_mode=db_mode)
    _do(cfg, ("spawn", "a", UUIDS[0]))
    _do(cfg, ("archive", "a", ""))
    refused = _spawn_with_a_folder_that_is_not_there(cfg, home, "--new", "--force-new-identity")
    assert (refused, _answer(_guard, cfg, ("spawn", "a", ""))) == ("rc1", "rc2")
