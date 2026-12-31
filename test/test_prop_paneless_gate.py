"""The gate around a pane-less identity (Fable lane 4, theme 26).

A pane-less identity (`cct register --headless`, kind=call) is where a whole fleet's replies
land. `headless.py` states what every other module is trusted to keep: only the human creates,
removes or restores it; "every verb that would rewrite the identity's mapping behind the gate
... refuses it instead"; a retired name stays reserved; a send is stored, never typed. Nothing
checks the verbs together, and nothing ran them in DB mode. The real CLI dispatch
(`cli._dispatch`; only the human check, the pane and the launch confirm are stubbed) on one host
in file mode and on a DB primary that imported the same registration, side by side, over
generated programs of agent verbs and the human's archive and unarchive:

  G1  ONLY THE HUMAN REMOVES AND RESTORES. An agent's archive, unarchive, re-register, rename
      (either way), set-fleet, plain register, spawn (bare, `--id`, `--force-new-identity`) and
      adopt onto the name are refused and change nothing: mapping, roster row, inbox, names.
  G2  A SEND IS STORED ONCE, in order, under the next seq, while the identity is active; to a
      retired name it is refused and stored nowhere.
  G3  RETIRE AND RESTORE ARE WHOLE. Archived, the roster row and the inbox go with the mapping;
      unarchived, the mapping and the roster row are what they were and the inbox is empty.
  G4  FILE MODE AND DB MODE AGREE at every step.
  G5  THE CURSOR IS EXACT AND NOTHING ACCEPTED IS LOST: through any retention window a seq is
      never reissued, `messages(since)` is what is kept after `since`, and every accepted text
      is on the bus whatever the inbox dropped.

Four counterexamples this lane found, now fixed; the last four tests pin them in both modes
(write-up with the runs in reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 8"; the
refusals and crash windows of the fix are in test_paneless_register.py):

  X35 In DB mode the identity could not be registered at all: `headless.register` created it
      with a field write, and the primary refuses a field write on a name that does not exist
      (what X7 asks of file mode too). The audit row of the attempt said "ok".
  X36 In DB mode the human's archive -> re-register workflow gave the name away: the retired
      record was set aside first, the creating write failed second, and the next agent that
      asked for the name got it, with a pane: the fleet's replies were typed there.
  X37 `cct tag` and `cct role` (a role that adds nothing) rewrote the identity's mapping for
      any agent, in both modes: two writers the gate did not know.
  X40 In DB mode `cct rename <retired name> <new>` answered rc 0 and "renamed", and renamed
      nothing; file mode refuses it as archived. Any archived name, not only this kind.
"""

import contextlib
import io
import itertools
import json
import os
from types import SimpleNamespace
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import cli, db, dbmappingimport, headless, isolation, lifecycle, mapping, registry
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

_seq = itertools.count()
NAME = "desk-oncall"
UUID = "11111111-1111-4111-8111-111111111111"
ON = {"CCT_DB": "on", "CCT_DB_STORES": "mappings", "CCT_DB_PRIMARY": "local"}
REGISTER = ["register", "--headless", "--name", NAME, "--project", "proj-a", "--fleet", "f1"]
# what an agent may try; none of it is the agent's to do but the send
AGENT = {
    "archive": ["archive", NAME],
    "unarchive": ["unarchive", NAME],
    "re-register": REGISTER,
    "register": ["register", "mine now", "--name", NAME, "--project", "proj-a", "--fleet", "f2"],
    "set-fleet": ["set-fleet", NAME, "f2"],
    "rename-away": ["rename", NAME, "other"],
    "rename-onto": ["rename", "other", NAME],
    "spawn": [NAME, "--detach"],
    "spawn-id": [NAME, "--id", UUID, "--detach"],
    "spawn-new": [NAME, "--force-new-identity", "--detach"],
    "adopt": ["adopt", UUID, "--as", NAME],
}
STEP = st.one_of(
    st.tuples(st.just("agent"), st.sampled_from(sorted(AGENT))),
    st.tuples(st.just("send"), st.sampled_from(["one", "two"])),
    st.tuples(st.just("human"), st.sampled_from(["archive", "unarchive"])),
)
FEWER = settings(max_examples=max(8, settings.default.max_examples // 2))


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    return tmp_path_factory.mktemp("paneless")


class _World(World):
    """The real world of one host over a set of live names (no tmux server is asked)."""

    def __init__(self, cfg):
        self.cfg = cfg
        none = SimpleNamespace(returncode=1, stdout="", stderr="")
        self.tmux = SimpleNamespace(
            has_session=cfg.live.__contains__,
            list_session_names=lambda: sorted(cfg.live),
            run=lambda *_a, **_k: none,
        )

    def has_live(self, name):
        return name in self.cfg.live


def _env(home):
    d = home / f"w{next(_seq)}"
    env = {"HOME": str(d), "CCT_ROOT": str(d / "Agent"), "CCT_DIR": str(d / "cct")}
    env |= {"CCT_TEST_MODE": "1", "CCT_PTY_DEFAULT": "off", "PATH": os.environ["PATH"]}
    env |= {"CCT_PROFILE": "/nonexistent/paneless-prop", "CCT_SEND_ORIGIN": "member-a"}
    return env | {"CCT_TMUX_SOCKET": "cct-prop-paneless-no-server"}


def _cfg(env):
    cfg = Config.from_env(env)
    object.__setattr__(cfg, "live", set())
    os.makedirs(os.path.join(cfg.agent_root, "proj-a"), exist_ok=True)
    return cfg


def _cct(cfg, *argv, human=False):
    """`cct <argv>` as the human at the terminal or as an agent: its exit code."""

    def pane(cfg, _world, launched, *_a, **_k):
        # the breach recorder: reached only if an agent got a pane, which the properties catch
        cfg.live.add(launched)  # pragma: no cover  # defensive-unreachable

    quiet = io.StringIO()
    who = "" if human else "inside a cct session"
    with (
        mock.patch.object(isolation, "_not_human", return_value=who),
        mock.patch.object(cli, "World", _World),
        mock.patch.object(cli, "_spawned_detached", return_value=0),
        mock.patch.object(lifecycle, "_launch_pane", pane),
        mock.patch.object(lifecycle, "_confirm_steps", return_value=iter(())),
        mock.patch.object(lifecycle, "_spawn_titler", return_value=None),
        contextlib.redirect_stdout(quiet),
        contextlib.redirect_stderr(quiet),
    ):
        try:
            return cli._dispatch(cfg, list(argv))
        except CctError as e:
            return e.exit_code


def _host(home, mode):
    """One host with the identity registered by the human; `db`: a primary that imported it."""
    env = _env(home)
    cfg = _cfg(env)
    assert _cct(cfg, *REGISTER, "the desk", human=True) == 0
    if mode == "db":
        cfg = _cfg(env | ON)
        db.init(cfg)
        assert dbmappingimport.run(cfg, apply=True, out=io.StringIO()) == 0
    return cfg


FIELDS = ("kind", "project", "fleet", "engine", "uuid", "cwd", "working_on", "tags", "role")


def _view(cfg):
    """The identity as the host holds it: mapping, roster rows, inbox, every name, panes."""
    m = mapping.load(cfg, NAME)
    held = m and {k: m.get(k) for k in FIELDS}
    rows = registry.registry_index(cfg).get(NAME, [])
    roster = sorted((e.get("fleet"), e.get("role"), e.get("working_on")) for _r, _k, e in rows)
    inbox = [(r["seq"], r["from"], r["text"]) for r in headless.messages(cfg, NAME)]
    names = sorted(mapping.all_names(cfg)), sorted(mapping.archived_names(cfg))
    return held, roster, inbox, names, sorted(cfg.live)


@FEWER
@given(st.lists(STEP, max_size=10))
@example([("send", "one"), ("agent", "archive"), ("human", "unarchive"), ("human", "archive"),
          ("send", "two"), ("agent", "spawn-new"), ("agent", "rename-away"),
          ("human", "archive"), ("human", "unarchive"),
          ("send", "two"), ("agent", "rename-onto")])  # fmt: skip
def test_g1_to_g4_only_the_human_removes_and_only_a_send_adds(home, steps):
    file, base = _host(home, "file"), _host(home, "db")
    first = _view(file)
    assert (first, first[0]["kind"]) == (_view(base), "call")
    assert first[1] == [("f1", "oncall", "the desk")]
    active = True
    for who, what in steps:
        before = _view(file)
        argv = ["send", NAME, what] if who == "send" else AGENT.get(what, [what, NAME])
        rcs = _cct(file, *argv, human=who == "human"), _cct(base, *argv, human=who == "human")
        after = _view(file)
        assert (rcs[0] == 0, after) == (rcs[1] == 0, _view(base)), (who, what)  # G4
        if who == "send" and active:  # G2
            row = (len(before[2]) + 1, "member-a", what)
            assert (rcs[0], after) == (0, (before[0], before[1], [*before[2], row], *before[3:]))
        elif who == "human" and active == (what == "archive"):  # G3
            active = not active
            want = (*first[:2], [], first[3]) if active else (None, [], [], ([], [NAME]))
            assert (rcs[0], after) == (0, (*want, [])), what
        else:  # G1; the human's archive of a retired identity is said again, rc 0
            refused = who != "human" or what == "unarchive"
            assert (rcs[0] != 0, after) == (refused, before), (who, what)


class _Clock:
    """The clock `headless` reads, set by the test."""

    def __init__(self):
        self.now = 1_800_000_000

    def time(self):
        return self.now

    def gmtime(self, at=None):
        return self.now if at is None else int(at)

    def strftime(self, _fmt, at):
        return f"{at:012d}"


@given(st.integers(0, 3), st.lists(st.integers(0, 3), min_size=1, max_size=8))
@example(1, [0, 1, 1, 2, 0])
def test_g5_the_cursor_is_exact_and_nothing_accepted_is_lost(home, keep_hours, gaps):
    cfg = _cfg(_env(home) | {"CCT_HEADLESS_RETENTION_HOURS": str(keep_hours)})
    assert _cct(cfg, *REGISTER, human=True) == 0
    clock, sent = _Clock(), []
    for n, gap in enumerate(gaps, 1):
        clock.now += gap * 3600
        with mock.patch.object(headless, "time", clock):
            assert _cct(cfg, "send", NAME, f"text {n}") == 0
        sent.append((n, clock.now))
        kept = [seq for seq, at in sent if at >= clock.now - keep_hours * 3600]
        for since in range(n + 1):
            rows = [r["seq"] for r in headless.messages(cfg, NAME, since)]
            assert rows == [seq for seq in kept if seq > since], (n, since)
    with open(cfg.bus, encoding="utf-8") as fh:
        stored = [json.loads(line) for line in fh]
    stored = [r["text"] for r in stored if r["to"] == NAME and r["status"] == headless.STATUS]
    assert stored == [f"text {n}" for n, _at in sent]


def _fresh(home, mode):
    """One host on which nothing is registered yet."""
    cfg = _cfg(_env(home) | (ON if mode == "db" else {}))
    if mode == "db":
        db.init(cfg)
    return cfg


def _verdicts(cfg):
    with open(os.path.join(cfg.cct_dir, "isolation-audit.jsonl"), encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    return [r["verdict"] for r in rows if r["verb"] == "register-headless"]


MODES = pytest.mark.parametrize("mode", ["file", "db"])


@MODES
def test_x35_the_human_registers_the_identity(home, mode):
    host = _fresh(home, mode)
    assert _cct(host, *REGISTER, "the desk") != 0  # an agent
    assert _cct(host, *REGISTER, "the desk", human=True) == 0
    assert _view(host) == _view(_host(home, "file"))
    assert _cct(host, *REGISTER, human=True) != 0  # never overwritten
    assert _verdicts(host) == ["refused", "ok", "refused"]


@MODES
def test_x36_a_retired_name_stays_reserved_through_the_re_register(home, mode):
    host = _fresh(home, mode)
    assert _cct(host, *REGISTER, "the desk", human=True) == 0
    assert _cct(host, "archive", NAME, human=True) == 0
    retired = _view(host)
    broken = mock.patch.object(mapping, "_readable_retired", side_effect=OSError("disk full"))
    if mode == "db":
        broken = mock.patch.object(db, "make_op", side_effect=OSError("disk full"))
    with broken, pytest.raises(OSError, match="disk full"):
        _cct(host, *REGISTER, human=True)
    assert (_verdicts(host)[-1], _view(host)) == ("failed", retired)  # nothing happened
    for verb in ("spawn", "spawn-new", "spawn-id", "adopt", "rename-onto"):
        assert _cct(host, *AGENT[verb]) != 0, verb
    assert _view(host) == retired
    again = ["f2" if a == "f1" else a for a in REGISTER]
    assert _cct(host, *again, "new desk", human=True) == 0
    held, roster, _inbox, (active, archived), live = _view(host)
    assert (held["kind"], held["fleet"], roster) == ("call", "f2", [("f2", "oncall", "new desk")])
    assert (active, live, len(archived)) == ([NAME], [], 1)
    assert archived[0].startswith(f"{NAME}-archived-")  # kept, never deleted
    assert _cct(host, NAME, "--force-new-identity", "--detach") != 0
    assert _cct(host, "archive", NAME, human=True) == 0  # and it can be retired again


@pytest.mark.parametrize("road", ["spawn", "spawn-new", "rename-onto", "unarchive", "import"])
@pytest.mark.parametrize("back", [["unarchive", NAME], REGISTER])
def test_x36_a_retired_name_is_reserved_on_every_host_of_the_primary(home, road, back):
    host = _fresh(home, "db")
    env = _env(home) | {"CCT_HOST": "box-b"}
    # its own files, the same primary
    far = _cfg(env | ON | {"CCT_DB_DIR": host.db_dir})
    name = NAME if road in ("unarchive", "import") else "other"
    store = _cfg(env) if road == "import" else far  # import: an agent from before the cutover
    mapping.upsert(store, name, cwd=far.agent_root, engine="claude")
    if road == "unarchive":  # an ordinary agent of that name, retired before the identity came
        assert _cct(far, "archive", NAME) == 0
    assert _cct(host, *REGISTER, "the desk", human=True) == 0
    assert _cct(host, "archive", NAME, human=True) == 0
    before = _view(host), _view(far)
    if road == "import":
        with contextlib.suppress(CctError):
            dbmappingimport.run(far, apply=True, out=io.StringIO())
    else:
        assert _cct(far, *AGENT[road]) != 0
    assert (_view(host), _view(far)) == before
    assert _cct(host, *back, human=True) == 0  # still the human's
    assert _view(host)[0]["kind"] == "call"


@MODES
@pytest.mark.parametrize("verb", [["tag", "+mine"], ["role", "dev"]])
def test_x37_no_agent_verb_rewrites_the_identity(home, mode, verb):
    host = _host(home, mode)
    before = _view(host)
    assert _cct(host, verb[0], NAME, verb[1]) != 0
    assert _view(host) == before
    assert _cct(host, verb[0], NAME, verb[1], human=True) == 0
    assert _view(host) != before


@MODES
def test_x40_the_rename_of_a_retired_name_is_refused(home, mode):
    host = _host(home, mode)
    assert _cct(host, "archive", NAME, human=True) == 0
    before = _view(host)
    assert _cct(host, *AGENT["rename-away"]) != 0
    assert _view(host) == before
    mapping.upsert(host, "plain", cwd=host.agent_root, engine="claude")  # any archived name
    assert _cct(host, "archive", "plain") == 0
    assert _cct(host, "rename", "plain", "other") != 0
    assert mapping.archived_names(host) == [NAME, "plain"]
