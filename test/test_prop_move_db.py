"""`cct move` end to end in DB mode: two replica hosts on one primary (Fable lane 4, theme 21).

The file-mode run of a whole move (two hosts as two home folders, the hop a function that runs
the target's own `cct` spawn in this process, real rsync) is joined here with the DB harness of
the two-replica properties: both hosts keep their identities on one in-process primary (real
`dbq`, `dbmappingmirror`, `db.apply_lines`; the ssh transport of a write is a function), a
`cct db pull` on a host installs the primary's snapshot, and `cct db where` is answered by the
primary's own rows. Only the pane, the launch confirm and the titler are stubbed; `ls`, `peek`,
`kill` and `send` on the target answer from the set of live names.

Over generated programs of moves (a live or a stopped source, verified by a reply or `--dormant`,
there and BACK, a name the target holds archived for another conversation):

  W1  AN ACCEPTED MOVE IS WHOLE: active on the target with the same conversation and nowhere
      else, a tombstone on the source that names the target, the same transcript bytes and
      folder files there; running there exactly when the move was not `--dormant`.
  W2  A REFUSED MOVE CHANGES NOTHING on either host, and stops nobody.
  W3  ONE CONVERSATION, ONE HOST: never active on both hosts, never running where not active.
  W4  NOTHING IS DELETED: the source folder and the source transcript stay.
  W5  THE PRIMARY AGREES: no name is active twice, and after a move each host's own files are
      its rows on the primary (the move pulls both ends).
  W6  A CONVERSATION THAT MOVED AWAY CAN COME BACK (file mode cannot: X9).

Three counterexamples, among the last four tests (strict xfail; write-up with the runs in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 7"):

  X18 (session 5, now through `cct move` itself) A move back that the target refuses AFTER its
      spawn guard has unarchived the tombstone: the name is then active on the target, which
      could not launch it, so the mover cannot take the name back. The agent runs nowhere.
  X24 (session 6, the same in DB mode) The preflight does not ask what the launch needs, so a
      running agent is stopped for a move the target cannot take.
  X26 (holds now, a plain test) In the X18 state the restore of the stopped source starts
      nothing: the move says restoring it FAILED, never "RESTORED here".
  X27 A move whose target came up but never answered the probe must put the claim back and say
      that a copy may be live there. The primary refuses the unarchive (the target holds the
      name), so the explanation is never printed; the user reads a mapping refusal.
"""

import contextlib
import io
import itertools
import json
import os
import subprocess
from types import SimpleNamespace
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, db, dbmappings, ids, lifecycle, mapping, remote, remotels, transcripts
from cct import move as M
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

CP = subprocess.CompletedProcess
_seq = itertools.count()
HOSTS = ("box-a", "box-b")
UUIDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in (1, 2, 3, 4)]
STEP = st.tuples(
    st.sampled_from(["a", "b", "d"]), st.sampled_from(HOSTS), st.booleans(), st.booleans()
)
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("movedb")


class _Tmux:
    """tmux as a set of live names: nobody is attached, no pane can be asked who it is."""

    def __init__(self, live):
        self.live = live

    def has_human_client(self, _name):
        return False

    def display(self, _name, _fmt):
        return ""

    def run(self, *argv, **_kw):
        return CP(argv, 1, "", "")


class _World(World):
    """The real world of one host over that set."""

    def __init__(self, cfg):
        self.cfg, self.tmux = cfg, _Tmux(cfg.live)

    def has_live(self, name):
        return name in self.cfg.live

    def live_names(self):
        return sorted(self.cfg.live)


class _Net:
    """A primary, two replica hosts and the wires between them."""

    def __init__(self, home):
        root = home / f"w{next(_seq)}"
        self.hosts, self.kills, self.mute, self.said = {}, [], False, ""
        env = {"CCT_TEST_MODE": "1", "CCT_PTY_DEFAULT": "off", "PATH": os.environ["PATH"]}
        env |= {"CCT_DB": "on", "CCT_DB_STORES": "mappings"}
        for label in ("primary", *HOSTS):
            d = root / label
            (d / "work").mkdir(parents=True)
            own = {"HOME": str(d), "CCT_ROOT": str(d / "Agent"), "CCT_DIR": str(d / "cct")}
            own |= {"CCT_HOST": label, "CCT_DB_PRIMARY": "primaryhost"}
            self.hosts[label] = Config.from_env({**env, **own})
        self.primary = Config.from_env({**self.hosts.pop("primary").env, "CCT_DB_PRIMARY": "local"})
        db.init(self.primary)
        for label, cfg in self.hosts.items():
            object.__setattr__(cfg, "live", set())
            self.pull(label)
        self.ssh = root / "ssh"
        self.ssh.write_text('#!/bin/sh\nshift\nexec "$@"\n')
        self.ssh.chmod(0o755)

    def pull(self, label):
        body = db.snapshot_bytes(self.primary)
        header = db.snapshot_header(self.primary, body)
        db.install_replica(self.hosts[label], body, header, out=io.StringIO())

    def write(self, _cfg, _host, _argv, *, input, deadline):  # noqa: A002 - transport
        """The ssh hop of a mapping write to the primary."""
        answer = db.apply_lines(self.primary, input.decode(), atomic=False, snapshot=False)
        return SimpleNamespace(returncode=0, stdout=answer.encode(), stderr=b"")

    @contextlib.contextmanager
    def wired(self):
        with (
            mock.patch.object(remote, "run_io", self.write),
            mock.patch.object(lifecycle, "_spawn_detached", return_value=None),  # no real drainer
        ):
            yield

    def agent(self, label, name, uuid, **fields):
        """A stopped agent with a folder, a file in it and one turn of conversation."""
        cfg = self.hosts[label]
        cwd = os.path.join(cfg.env["HOME"], "work", f"{name}-{uuid[:2]}")
        os.makedirs(cwd)
        with open(os.path.join(cwd, "notes.txt"), "w") as fh:
            fh.write(f"{name} on {label}\n")
        jf = transcripts.transcript_path(cfg, cwd, uuid)
        os.makedirs(os.path.dirname(jf))
        with open(jf, "w") as fh:
            row = {"type": "user", "sessionId": uuid, "cwd": cwd, "timestamp": "2026-10-04T00"}
            fh.write(json.dumps(row) + "\n")
        with self.wired():
            mapping.upsert(cfg, name, cwd=cwd, uuid=uuid, engine="claude", **fields)

    def account(self, label, name):
        """`label` has the account `name`; the other host does not."""
        creds = os.path.join(self.hosts[label].env["HOME"], f".claude-{name}", ".credentials.json")
        os.makedirs(os.path.dirname(creds))
        with open(creds, "w") as fh:
            fh.write("{}")

    def run(self, _cfg, host, args, **_kw):
        """`cct <args>` on `host`: the spawn is the target's real one, the rest reads `live`."""
        if host == "primaryhost":  # `cct db where <name> --json`
            rows = remotels.remote_agents(self.primary, name=args[2], all_hosts=True)
            return CP(args, 0, json.dumps(rows), "")
        cfg = self.hosts[host]
        if args[0] == "db":
            self.pull(host)
        if args[0] in ("--version", "db"):
            return CP(args, 0, "cct 9.9.9\n", "")
        if args[0] == "ls":
            return CP(args, 0, "\n".join({*mapping.all_names(cfg), *cfg.live}) + "\n", "")
        if args[0] in ("peek", "kill", "send"):
            name = args[args.index("--") + 1]
            up = name in cfg.live and not (self.mute and args[0] == "send")
            if args[0] == "kill":
                cfg.live.discard(name)
            return CP(args, 0 if up else 3, "", "")
        err = io.StringIO()
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = cli.cmd_spawn(cfg, list(args))
        except CctError as e:
            return CP(args, e.exit_code, "", err.getvalue() + str(e))
        return CP(args, rc, "", err.getvalue())

    def sh(self, _cfg, host, script, **_kw):
        """A shell command on `host`: this machine, with the target's HOME and its name."""
        env = {**os.environ, "HOME": self.hosts[host].env["HOME"]}
        script = script.replace("hostname;", f"echo {host};")
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True, check=False, env=env
        )

    def kill(self, cfg, _world, name):
        self.kills.append(name)
        cfg.live.discard(name)
        return 0

    def move(self, src, name, *, live=False, **flags):
        """`cct move <name> <the other host> --apply` said on `src`. True: moved."""

        def pane(cfg, _world, launched, *_a, **_k):
            cfg.live.add(launched)

        cfg, there = self.hosts[src], self.hosts[_other(src)].env["HOME"]
        cfg.live.symmetric_difference_update({name} if live != (name in cfg.live) else ())
        m = mapping.load(cfg, name) or {"cwd": ""}
        flags["merge"] = os.path.isdir(m["cwd"].replace(cfg.env["HOME"], there))  # a way back
        quiet = io.StringIO()
        with (
            self.wired(),
            mock.patch.object(remote, "run", self.run),
            mock.patch.object(remote, "ssh_prefix", return_value=[str(self.ssh)]),
            mock.patch.object(M, "_sh", self.sh),
            mock.patch.object(M, "remote_kill", self.kill),
            mock.patch.object(M.monitor, "classify", return_value="idle"),
            mock.patch.object(cli, "World", _World),
            mock.patch.object(cli, "_spawned_detached", return_value=0),
            mock.patch.object(lifecycle, "_launch_pane", pane),
            mock.patch.object(lifecycle, "_confirm_steps", return_value=iter(())),
            mock.patch.object(lifecycle, "_spawn_titler", return_value=None),
            contextlib.redirect_stdout(quiet),
            contextlib.redirect_stderr(quiet),
        ):
            try:
                rc = M.run(
                    cfg, _World(cfg), [name], _other(src), apply=True, sleep=lambda _s: None,
                    out=quiet, **flags,
                )  # fmt: skip
            except CctError as e:
                rc = e.exit_code
        self.said = quiet.getvalue()
        return rc == 0

    def view(self):
        """Per host: active names, tombstones with where they point, and what runs."""
        out = {}
        for label, cfg in self.hosts.items():
            active = {n: mapping.load(cfg, n)["uuid"] for n in mapping.all_names(cfg)}
            gone = {}
            for n in mapping.archived_names(cfg):
                m = mapping.load_archived(cfg, n)
                gone[n] = (m["uuid"], m["archive"].get("moved_to", ""))
            out[label] = (active, gone, sorted(cfg.live))
        return out

    def agrees(self):
        """W5: no name is active twice; each host's own files are its rows on the primary."""
        twice = "SELECT name FROM mappings WHERE archived = 0 GROUP BY name HAVING COUNT(*) > 1"
        with contextlib.closing(db.open_local(self.primary)) as con:
            ok = not con.execute(twice).fetchall()
        for cfg in self.hosts.values():
            rows = [r for r in dbmappings._records(cfg) if not mapping.is_archived(r)]
            disk = {c: {**r, "journal_seq": 0} for c, r in ids.iter_raw_records(cfg)}
            ok = ok and disk == {r["cct_uuid"]: {**r, "journal_seq": 0} for r in rows}
        return ok


def _other(label):
    return HOSTS[1 - HOSTS.index(label)]


def _files(cfg, name):
    """What a host has of an agent: its folder's files and its transcript's bytes."""
    m = mapping.load(cfg, name) or mapping.load_archived(cfg, name)
    with open(transcripts.find_transcript(cfg, m["uuid"]), "rb") as fh:
        return sorted(os.listdir(m["cwd"])), fh.read()


def _one_host_each(view):
    """W3: no conversation is active on both hosts; what runs on a host is active there."""
    (a, _, live_a), (b, _, live_b) = view[HOSTS[0]], view[HOSTS[1]]
    return not set(a.values()) & set(b.values()) and set(live_a) <= set(a) and set(live_b) <= set(b)


def _world(home):
    """`a` and `d` on box-a, `b` on box-b; box-b holds an ARCHIVED `d` of its own."""
    net = _Net(home)
    net.agent("box-b", "d", UUIDS[3])
    with net.wired():
        mapping.archive_mapping(net.hosts["box-b"], "d", check=lambda _m: None)
    for label, name, uuid in (("box-a", "a", 0), ("box-b", "b", 1), ("box-a", "d", 2)):
        net.agent(label, name, UUIDS[uuid])
    return net


@FEWER
@given(st.lists(STEP, max_size=5))
@example([("a", "box-a", True, False), ("a", "box-b", True, False), ("a", "box-a", False, True),
          ("a", "box-b", False, False), ("d", "box-a", False, False), ("d", "box-a", True, False),
          ("b", "box-a", True, True), ("b", "box-b", True, True)])  # fmt: skip
def test_w1_to_w6_a_move_is_whole_or_changes_nothing(home, steps):
    net = _world(home)
    for name, src, wake, dormant in steps:
        cfg, target = net.hosts[src], net.hosts[_other(src)]
        before = net.view()
        here = name in before[src][0]
        live = wake and here
        back = before[_other(src)][1].get(name, ("", ""))  # a tombstone there: W6 when it is ours
        taken = bool(back[0]) and back != (before[src][0].get(name), src)
        had = _files(cfg, name) if here else None
        net.kills.clear()
        moved = net.move(src, name, live=live, dormant=dormant)
        after = net.view()
        assert moved == (here and not taken and not (live and dormant)), (name, src, net.said)
        assert _one_host_each(after), (name, src)  # W3
        if not moved:
            ran = set(before[src][2])  # the step itself woke or stopped the source first
            before[src][2][:] = sorted(ran | {name} if live else ran - {name})
            assert (after, net.kills) == (before, []), (name, src)  # W2
            continue
        uuid = before[src][0][name]
        assert after[src][1][name] == (uuid, _other(src)), (name, src)  # W1: the tombstone
        assert name not in after[src][0] and after[_other(src)][0][name] == uuid
        assert (name in after[_other(src)][2], name in after[src][2]) == (not dormant, False)
        assert _files(target, name) == had == _files(cfg, name), (name, src)  # W1 and W4
        assert net.agrees(), (name, src)  # W5


def _moved_away_with_an_account_only_the_other_host_has(home, live):
    """`a` moved box-a -> box-b and runs there under an account box-a does not have."""
    net = _Net(home)
    net.agent("box-a", "a", UUIDS[0])
    assert net.move("box-a", "a", live=live)
    net.account("box-b", "zz")
    with net.wired():
        mapping.set_fields(net.hosts["box-b"], "a", account="zz")
    return net


@pytest.mark.xfail(strict=True, reason="X18: the target's guard took the name, then refused")
@pytest.mark.parametrize("live", [False, True])
def test_x18_a_refused_move_back_leaves_the_agent_where_it_was(home, live):
    net = _moved_away_with_an_account_only_the_other_host_has(home, live)
    before = net.view()
    back = net.move("box-b", "a", live=live)
    assert (back, net.view()) == (False, before)


def test_x26_restored_is_said_only_when_the_source_runs_again(home):
    net = _moved_away_with_an_account_only_the_other_host_has(home, True)
    net.move("box-b", "a", live=True)
    assert "a" not in net.hosts["box-b"].live
    assert "restoring it here FAILED" in net.said and "RESTORED here" not in net.said


@pytest.mark.xfail(strict=True, reason="X24: the preflight does not ask what the launch needs")
def test_x24_a_running_agent_is_not_stopped_for_a_move_the_target_cannot_take(home):
    net = _Net(home)
    net.account("box-a", "zz")
    net.agent("box-a", "a", UUIDS[0], account="zz")
    before = net.view()
    moved = net.move("box-a", "a", live=True)
    before["box-a"][2][:] = ["a"]
    assert (moved, net.view(), net.kills) == (False, before, [])


@pytest.mark.xfail(strict=True, reason="X27: a failed verify cannot give the claim back")
@pytest.mark.parametrize("live", [False, True])
def test_x27_a_move_that_did_not_verify_says_a_copy_may_be_live(home, live):
    net = _Net(home)
    net.agent("box-a", "a", UUIDS[0])
    net.mute = True  # the target comes up and never answers the probe
    moved = net.move("box-a", "a", live=live)
    assert (moved, "did NOT verify" in net.said) == (False, True)
