"""Which host am I: every reader gives one answer (Fable lane 4, invariants).

A machine has several names: `CCT_HOST` (environment or cct's config file), its hostname with and
without the domain, and `CCT_HOST_ALIASES` ("other names for THIS machine": the ssh alias the
other hosts use). `remote.self_labels` is the one function that knows all of them, and
`remote.strip_self` says why it exists: a target naming this machine "used to take the ssh hop
to itself", and where a machine cannot ssh to itself the send was queued and failed a day later.
The unwritten assumption: EVERY verb and EVERY reader asks that one function. Most carry their
own comparison (`host == cfg.host_label`, `items.local_host_labels`, the dashboard's two own
sets). Stated against the real verbs on a throwaway host whose hostname is patched, with every
hop and every process start recorded (nothing is started: no ssh, no tmux, no engine).

  R1  A NAME OF THIS MACHINE IN FRONT OF AN AGENT NEVER LEAVES THE MACHINE, for the verbs that
      share the relay rule (`peek`, `kill`), for any label, hostname and alias list, set in the
      environment or in the config file; another host's name does take the hop.
  R2  `--host <a name of this machine>` on a spawn is this host (`remote.spawn_target`).
  R3  An item posted on this host is closed on this host by `cct inbox done`, with and without
      `--host`, under the label, the hostname and the short hostname, also when `CCT_HOST` was
      set or renamed after the item was written. `cct ls --host` and
      `cct transcripts backup --host` under the label are this machine.

Six counterexamples, the last tests (strict xfail: no fix PR yet; write-up in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 14"):

  X71 Verbs that take the hop to their own machine for EVERY name it has, `CCT_HOST` included:
      `cct set-fleet <self>:<name>`, `cct who --host <self>` and `cct compact <self>:<name>`.
      (The attach `cct <self>:<name>` did too; it is fixed and checked plainly.)
  X72 `cct inbox done --host <alias>` does not know `CCT_HOST_ALIASES`: the item is in this
      host's own store and the close is refused ("poster host is not configured; item remains
      open"). Without `--host` the same item closes (the record also carries the hostname).
  X73 `cct transcripts backup --host <self>` knows only `CCT_HOST`: the hostname, the short
      hostname and an alias take the hop.
  X74 (fixed by the ls --host hop, #1929) `cct ls --host <self>` knew only `CCT_HOST`: under the
      hostname, the short hostname or an alias this machine's agents were not listed.
  X75 The dashboard's two sets of "this machine" (`statusdb.local_hosts`, the Inbox's
      `_local_host_labels`) do not know `CCT_HOST_ALIASES`, and the Inbox's lacks the full
      hostname: a typed item written under such a name is filed under another machine
      (`<host>:<name>`, no project folder) and answered over the relay.
  X76 (low) `CCT_HOST=` (set and empty) gives this machine NO label: records are written with an
      empty host and senders read `<name>@`. Every dashboard reader falls back to the hostname.
"""

import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from cct import cli, db, isolation, lifecycle, mapping, provenance, remote
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

_DASH = str(Path(__file__).resolve().parents[1] / "dash")
sys.path.insert(0, _DASH)
try:
    import statusdb as dash_statusdb
    from srv import inbox as dash_inbox  # the dashboard's own readers; they never import cct
finally:
    sys.path.remove(_DASH)

WHY = "counterexample, no fix PR yet (reviews/FABLE-INVARIANTS-2026-12-23.md, session 14): "
_seq = itertools.count()
NODE = "box7.lan"  # the patched hostname of the throwaway machine
OTHER = "hostb"  # the one other machine in the hosts registry
SELF = ("hosta", NODE, "box7", "oldname")  # label, hostname, short hostname, alias
NOT_THE_LABEL = SELF[1:]
UUID = "00000001-1111-4111-8111-111111111111"

LABEL = st.text("abcxyz0189-", min_size=1, max_size=8).filter(lambda s: s != OTHER)
NODES = st.sampled_from((NODE, "box7", "nb2", "node9.lab.example"))
SETUP = st.tuples(
    st.one_of(st.none(), LABEL),  # CCT_HOST, or unset
    st.sampled_from(("env", "profile")),  # where it is set
    st.lists(LABEL, max_size=2),  # CCT_HOST_ALIASES
    NODES,
)


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("wh")


class _Host:
    """One throwaway machine with one saved agent; every hop and process start is recorded."""

    def __init__(
        self, home, label="hosta", where="env", aliases=("oldname",), node=NODE, dbm=False
    ):
        self.dir = d = str(home / f"h{next(_seq)}")
        self.node = node
        os.makedirs(d + "/cct")
        Path(d, "cct", "hosts").write_text(OTHER + "\n")
        self.base = {
            "HOME": d,
            "CCT_ROOT": d + "/Agent",
            "CCT_DIR": d + "/cct",
            "CCT_PROFILE": d + "/config",
            "CCT_TEST_MODE": "1",
            "CCT_TMUX_SOCKET": "cct-test-whichhost",
            "PATH": os.environ["PATH"],
        } | (
            {
                "CCT_DB": "on",
                "CCT_DB_STORES": "orgs,agent_status,transcripts",
                "CCT_DB_PRIMARY": "local",
                "CCT_TRANSCRIPTS_DEST": d + "/backup",
            }
            if dbm
            else {}
        )
        self.hops = []  # the host of every ssh hop a verb asked for
        self.started = []  # argv of every process a verb tried to start
        self.tmux = mock.MagicMock()
        self.tmux.has_session.return_value = False
        self.tmux.list_session_names.return_value = []
        self.tmux.display.return_value = ""
        self.configure(label, where, aliases)
        if dbm:
            db.init(self.cfg)
        self.cwd = d + "/Agent/acme/proj"
        os.makedirs(self.cwd)
        mapping.upsert(self.cfg, "ann", cwd=self.cwd, uuid=UUID, engine="claude", fleet="web")

    def configure(self, label, where="env", aliases=("oldname",)):
        """(Re)name the machine: `CCT_HOST` and `CCT_HOST_ALIASES`, environment or file."""
        keys = {"CCT_HOST_ALIASES": ",".join(aliases)} | (
            {} if label is None else {"CCT_HOST": label}
        )
        in_file = keys if where == "profile" else {}
        Path(self.base["CCT_PROFILE"]).write_text("".join(f"{k}={v}\n" for k, v in in_file.items()))
        self.env = self.base | (keys if where == "env" else {})
        with self.machine():
            self.cfg = Config.from_env(self.env)
            self.names = remote.self_labels(self.cfg)
        # the written set, not asked of cct: the label, the hostname both ways, every alias
        self.written = {label or self.node, self.node, self.node.split(".")[0], *aliases}

    @contextlib.contextmanager
    def machine(self):
        """The patched hostname, this host's environment and nothing else."""
        with (
            mock.patch("socket.gethostname", return_value=self.node),
            mock.patch("platform.node", return_value=self.node),
            mock.patch.dict(os.environ, self.env | {"TMUX_TMPDIR": self.dir}, clear=True),
        ):
            yield

    def world(self, cfg):
        world = World(cfg)
        world.tmux = self.tmux
        return world

    def _hop(self, _cfg, host, *_args, **_kw):
        self.hops.append(host)
        return subprocess.CompletedProcess([], 255, "", "")  # as on a machine with no ssh to itself

    def _start(self, argv, *_args, **_kw):
        self.started.append(argv)
        raise OSError("no process is started from this file")

    def cct(self, *argv):
        """The real CLI: (exit code, stdout, stderr); a refusal as its code and message."""
        out, err = io.StringIO(), io.StringIO()
        with (
            self.machine(),
            mock.patch.object(cli, "World", self.world),
            # the caller is an agent in a pane, never whoever runs the tests; no real tmux
            mock.patch.object(isolation, "_not_human", return_value="inside a cct session"),
            mock.patch.object(remote, "run", self._hop),
            mock.patch.object(
                remote, "attach", lambda _c, host, *_a, **_k: self.hops.append(host) or 1
            ),
            # nothing leaves this process: no ssh, no detached helper, no session, no engine
            mock.patch.object(subprocess, "Popen", self._start),
            mock.patch.object(lifecycle, "_spawn_detached", self._start),
            mock.patch.object(lifecycle, "create_session", self._start),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                return cli._dispatch(self.cfg, list(argv)), out.getvalue(), err.getvalue()
            except CctError as e:
                return e.exit_code, out.getvalue(), str(e)
            except OSError as e:  # `_start`: a local start was tried (in `started`), not made
                return 1, out.getvalue(), str(e)

    def no_hop(self, *argv):
        """Run a verb: True when it asked for no ssh hop, to any name."""
        self.hops.clear()
        self.started.clear()
        self.cct(*argv)
        return not self.hops

    def stays(self, *argv):
        """Run a verb: True when it asked for no hop and started no process."""
        return self.no_hop(*argv) and not self.started

    def post(self):
        """`cct inbox post` as ann: the id of the open item."""
        code, out, err = self.cct("inbox", "post", "--q", "--name", "ann", "which branch?")
        assert code == 0, err
        return out.strip()

    def closes(self, item, *flags):
        """`cct inbox done <item> [--host h]`: the item is closed, here, without a hop."""
        # the caller is the item's poster, proven (only they or the human may close it, and no
        # process tree can be walked here): what is judged is which machine the item is on
        with mock.patch.object(provenance, "proven_name", return_value="ann"):
            ok = self.stays("inbox", "done", item, *flags)
        path = Path(self.cfg.inbox_items_dir, item + ".json")
        return ok and json.loads(path.read_text())["status"] != "open"

    def listed(self, *flags):
        """The names `cct ls --json [--host h]` lists on this machine."""
        got = json.loads(self.cct("ls", "--json", *flags)[1])
        return sorted(r["name"] for rows in got.values() if isinstance(rows, list) for r in rows)

    def card_owner(self, item_host):
        """Whom the dashboard on this machine files a typed item of `item_host` under."""
        items = Path(self.dir, "items")
        items.mkdir(exist_ok=True)
        rec = {"id": "it1", "kind": "q", "status": "open", "from": "ann", "host": item_host}
        (items / "it1.json").write_text(json.dumps(rec | {"text": "which branch?", "ts": 1.0}))
        with (
            self.machine(),
            mock.patch.object(dash_inbox, "CACHE", {"data": {"rows": []}}),
            mock.patch.object(dash_inbox, "_CLOSE_PENDING", {}, create=True),
        ):
            return [it["name"] for it in dash_inbox.typed_items(2e9, str(items)).values()]

    def dash_sets(self):
        """The dashboard's two answers to "which names are this machine", asked on this host."""
        with self.machine():
            return dash_statusdb.local_hosts(), dash_inbox._local_host_labels()


# -- the properties -------------------------------------------------------------------------------
@given(SETUP)
@example((None, "env", [], NODE))
@example(("hosta", "profile", ["oldname", "alias2"], "nb2"))
@example(("box7", "env", ["box7"], NODE))
def test_r1_a_name_of_this_machine_never_takes_the_hop(home, setup):
    host = _Host(home, *setup)
    assert host.written <= host.names
    for verb in ("peek", "kill"):
        for name in sorted(host.written | host.names):
            assert host.stays(verb, f"{name}:ann"), (verb, name, host.hops, host.started)
        assert not host.stays(verb, f"{OTHER}:ann")  # the recorder is live: another host hops
        assert host.hops == [OTHER]
        assert not host.started


@given(SETUP)
@example(("hosta", "profile", ["oldname"], NODE))
def test_r2_a_spawn_on_a_name_of_this_machine_is_a_spawn_here(home, setup):
    host = _Host(home, *setup)
    with host.machine(), contextlib.redirect_stderr(io.StringIO()):
        here = sorted(host.written | host.names)
        assert [remote.spawn_target(host.cfg, name) for name in here] == [""] * len(here)
        assert remote.spawn_target(host.cfg, OTHER) == OTHER


@pytest.mark.parametrize("label_then", [None, "hosta"])
@pytest.mark.parametrize("where", ["env", "profile"])
def test_r3_an_item_posted_here_is_closed_here(home, where, label_then):
    host = _Host(home, label_then, where)  # written under the hostname or under the label
    first, second = host.post(), host.post()
    host.configure("hosta", where)  # CCT_HOST set (or kept) after the items were written
    assert host.closes(first)
    for name in ("hosta", NODE, "box7"):
        again = host.post()
        assert host.closes(again, "--host", name), name
    host.configure("hostz", where, aliases=("hosta",))  # renamed; the old label stays an alias
    assert host.closes(second)


def test_r3_the_card_of_an_item_of_this_machine_is_filed_under_its_agent(home):
    host = _Host(home)
    assert host.card_owner("hosta") == ["ann"]
    assert host.card_owner("box7") == ["ann"]
    assert host.card_owner(OTHER) == [f"{OTHER}:ann"]


def test_r3_ls_under_the_label_lists_this_machine(home):
    host = _Host(home)
    assert host.listed() == ["ann"]
    assert host.listed("--host", "hosta") == ["ann"]
    # a host the replica has no row of is asked over ssh, not answered "no agents" for it
    assert not host.no_hop("ls", "--json", "--host", OTHER)
    assert host.hops == [OTHER]


def test_r3_a_transcript_backup_under_the_label_runs_here(home):
    host = _Host(home, dbm=True)
    assert host.stays("transcripts", "backup", "--host", "hosta", "--dry-run")
    assert not host.stays("transcripts", "backup", "--host", OTHER, "--dry-run")
    assert host.hops == [OTHER]


@pytest.mark.parametrize("me", SELF)
def test_x71_the_attach_of_a_saved_agent_here_takes_no_hop(home, me):
    host = _Host(home)
    # it rightly starts the agent here: only a hop would be wrong
    assert host.no_hop(f"{me}:ann") and host.started, (host.hops, host.started)


# -- the counterexamples (strict xfail) -----------------------------------------------------------
HOPPING = {
    "set-fleet": lambda me: ("set-fleet", f"{me}:ann", "web"),
    "who": lambda me: ("who", "--host", me),
    "compact": lambda me: ("compact", f"{me}:ann"),
}


@pytest.mark.xfail(strict=True, reason=WHY + "X71")
@pytest.mark.parametrize("me", SELF)
@pytest.mark.parametrize("verb", sorted(HOPPING))
def test_x71_no_verb_takes_the_hop_to_its_own_machine(home, verb, me):
    host = _Host(home)
    assert host.stays(*HOPPING[verb](me)), (host.hops, host.started)


@pytest.mark.xfail(strict=True, reason=WHY + "X72")
def test_x72_an_item_named_under_an_alias_of_this_machine_is_closed_here(home):
    host = _Host(home, "oldname", aliases=())
    item = host.post()
    host.configure("hosta", aliases=("oldname",))  # renamed; the old label stays an alias
    assert host.closes(item, "--host", "oldname")


@pytest.mark.xfail(strict=True, reason=WHY + "X73")
@pytest.mark.parametrize("me", NOT_THE_LABEL)
def test_x73_a_transcript_backup_of_this_machine_runs_here(home, me):
    host = _Host(home, dbm=True)
    assert host.stays("transcripts", "backup", "--host", me, "--dry-run"), host.hops


@pytest.mark.parametrize("me", NOT_THE_LABEL)  # X74, fixed: ls --host asks self_labels
def test_x74_ls_under_every_name_of_this_machine_lists_its_agents(home, me):
    host = _Host(home)
    assert host.listed("--host", me) == ["ann"]


@pytest.mark.xfail(strict=True, reason=WHY + "X75")
@pytest.mark.parametrize("reader", [0, 1])
def test_x75_the_dashboard_knows_every_name_of_its_machine(home, reader):
    host = _Host(home)
    assert host.written <= host.dash_sets()[reader]


@pytest.mark.xfail(strict=True, reason=WHY + "X75")
@pytest.mark.parametrize("me", [NODE, "oldname"])
def test_x75_the_card_of_an_item_under_any_name_of_this_machine_is_its_agents(home, me):
    host = _Host(home)
    assert host.card_owner(me) == ["ann"]


@pytest.mark.xfail(strict=True, reason=WHY + "X76")
@pytest.mark.parametrize("where", ["env", "profile"])
def test_x76_a_machine_always_has_a_label(home, where):
    host = _Host(home, "", where)
    assert host.cfg.host_label
