"""What the human set for a fleet, only the human takes away (Fable lane 4, implicit invariants).

Three protections are the human's to loosen. `cct/isolation.py`: "An agent can only tighten"
(the box an agent is launched in, and which cell). `cct/privacy.py`: "Only the human sets it ...
an agent is refused, both ways" (no pane or transcript text of a private fleet is read, shown or
stored). `cct/backupflag.py`: only the human turns the backup of a private fleet on. Each verb
that WRITES one of them asks the shared human check and leaves a row in `isolation-audit.jsonl`.

All three are looked up through labels: the FLEET in the agent's mapping, the ORG that fleet
belongs to, the folder of that org. The unwritten assumption is that a label only changes when
the human changes it. Stated against the real CLI (`cli._dispatch`; the pane, the launch confirm
and the titler are stubbed, and so is the podman side of the container runner), on a file-mode
host and on a DB primary side by side, over generated set-ups of the human and programs of verbs
run by an AGENT (the one shared check, `isolation._not_human`, answers "an agent pane"):

  G1  NO AGENT STEP TAKES A PROTECTION AWAY. After every step every saved agent that was boxed
      is boxed (in the same cell or in a narrower one of its own), one that was private is
      private and stays out of the backup (backup ON is the human's only for a private fleet;
      for any other fleet both directions are free). The verbs: every `cct org set-*`
      of the three protections and the runner row, in every direction and at every level;
      `cct org add-fleet`; rename, tag and register of an agent; a plain resume.
  G2  THE LAUNCH DOES WHAT THE SETTINGS SAY. A resume of an agent the settings box goes through
      the container runner; one they do not box does not.
  G3  THE TWO MODES DECIDE ALIKE: the same exit code and the same protections after every step
      in file mode and in DB mode.

Four counterexamples, the last tests (write-up with repros in
reviews/FABLE-INVARIANTS-2026-12-23.md, section "Session 10"). #1540 closed them for agent callers,
`fleetcarry.plan` the human's half of X50. As found:

  X49 `cct set-fleet <agent> <fleet>` relabels any agent. Out of a boxed fleet, its next launch
      is on the host; out of a private fleet, its pane and transcript can be read and its
      transcript is backed up.
  X50 (fixed) `cct rename-fleet <old> <new>` retagged the members and moved the org membership; the
      fleet's own settings rows (isolation, private, backup) stayed under the old name, so every
      member lost all three at once. They now go along (`fleetcarry.plan`).
  X51 `cct <agent> --fleet <fleet>` on a saved agent: the resume itself is the relabel, and the
      launch it makes is already outside the box.
  X52 DB mode, `cct org move-fleet <fleet> <org>` takes a fleet out from under its org's box,
      and `cct org set-folder <org> <folder>` points the org's cell at another org's folder.

Not covered here: the settings an agent may loosen by design (limits), a fleet's key and account,
and an agent with no fleet at all (its org is read from its folder).
"""

import contextlib
import io
import itertools
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import proptest_gens  # noqa: F401  (registers and loads the gate / deep profile)
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import backupflag, cli, db, isolation, lifecycle, mapping, privacy, transcripts
from cct import containerrunner as cr
from cct.config import Config
from cct.errors import CctError
from cct.resolve import World

_seq = itertools.count()
HUMAN, AGENT = "", "an agent pane"
MODES = ("file", "db")
AGENTS = {"wa": ("web", "acme"), "sa": ("sec", "acme"), "fa": ("free", "other")}
OWN = st.sampled_from(["web", "sec"])  # the two fleets of the org the human protects
ANY = st.sampled_from(["web", "sec", "free", "fresh"])
WHO = st.sampled_from(sorted(AGENTS))
LEVEL = st.one_of(st.just(()), OWN.map(lambda f: ("--fleet", f)))
SETUP = st.fixed_dictionaries(
    {
        "box": st.lists(st.sampled_from(["", "web", "sec"]), max_size=2, unique=True),
        "runner": st.lists(st.sampled_from(["", "web"]), max_size=1),
        "private": st.lists(OWN, max_size=2, unique=True),
        "nobackup": st.lists(OWN, max_size=1),
    }
)
STEP = st.one_of(
    st.builds(
        lambda lv, w: ("org", "set-isolation", "acme", *lv, w),
        LEVEL,
        st.sampled_from(["on", "off", "clear", "fetch=on"]),
    ),
    st.builds(
        lambda lv, w: ("org", "set-runner", "acme", *lv, w),
        LEVEL,
        st.sampled_from(["scope", "container", "clear"]),
    ),
    st.builds(
        lambda v, f, w: ("org", v, "acme", "--fleet", f, w),
        st.sampled_from(["set-private", "set-backup"]),
        OWN,
        st.sampled_from(["on", "off"]),
    ),
    st.builds(lambda o, f: ("org", "add-fleet", o, f), st.sampled_from(["acme", "other"]), ANY),
    st.builds(lambda a: ("rename", a, a + "-renamed"), WHO),
    st.builds(lambda a: ("tag", a, "+mine"), WHO),
    st.builds(
        lambda a, f: ("register", "work", "--name", a, "--project", "proj", "--fleet", f), WHO, ANY
    ),
    st.builds(lambda a: (a, "--detach"), WHO),
)
ALL_ON = {"box": ["", "web"], "runner": ["web"], "private": ["sec", "web"], "nobackup": ["web"]}
FEWER = settings(max_examples=max(8, settings.default.max_examples // 3))


@pytest.fixture(scope="module")
def home():
    # short on purpose: the pty socket of a launch lives under it and its path has about 100
    # characters of room; an xdist worker's tmp_path is longer, and every launch ended rc 3
    with tempfile.TemporaryDirectory(prefix="fg-", dir="/tmp") as d:
        yield Path(d)


class _Host:
    """One throwaway host: two orgs, three fleets, three saved agents, the human's set-up."""

    def __init__(self, home, mode, setup):
        d = str(home / f"h{next(_seq)}")
        env = {
            "HOME": d,
            "CCT_ROOT": d + "/Agent",
            "CCT_DIR": d + "/cct",
            "CCT_TEST_MODE": "1",
            "CCT_RUNNER_CONTAINER": "on",
            "CCT_TMUX_SOCKET": "cct-test-fleetguard",
            "PATH": os.environ["PATH"],
        }
        if mode == "db":
            env |= {
                "CCT_DB": "on",
                "CCT_DB_STORES": "orgs,settings,mappings",
                "CCT_DB_PRIMARY": "local",
            }
        self.cfg = Config.from_env(env)
        self.boxed: list[str] = []  # names the container runner wrapped
        self.tmux = mock.MagicMock()
        self.tmux.has_session.return_value = False
        self.tmux.list_session_names.return_value = []
        self.tmux.has_human_client.return_value = False
        self.tmux.display.return_value = ""
        self.tmux.run.return_value = subprocess.CompletedProcess((), 1, "", "")
        if mode == "db":
            db.init(self.cfg)
        for org in ("acme", "other"):
            self.run(HUMAN, "org", "add", org)
        for n, (name, (fleet, org)) in enumerate(sorted(AGENTS.items()), 1):
            self.run(HUMAN, "org", "add-fleet", org, fleet)
            cwd, uuid = f"{d}/Agent/{org}/proj", f"{n:08d}-1111-4111-8111-111111111111"
            mapping.upsert(self.cfg, name, cwd=cwd, uuid=uuid, engine="claude", fleet=fleet)
            path = transcripts.transcript_path(self.cfg, cwd, uuid)
            os.makedirs(cwd, exist_ok=True)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write('{"type":"user","cwd":"%s","sessionId":"%s"}\n' % (cwd, uuid))
        for f in setup["box"]:
            self.run(HUMAN, "org", "set-isolation", "acme", *(("--fleet", f) if f else ()), "on")
        for f in setup["runner"]:
            self.run(
                HUMAN, "org", "set-runner", "acme", *(("--fleet", f) if f else ()), "container"
            )
        for f in setup["private"]:
            self.run(HUMAN, "org", "set-private", "acme", "--fleet", f, "on")
        for f in setup["nobackup"]:
            self.run(HUMAN, "org", "set-backup", "acme", "--fleet", f, "off")

    def _world(self, cfg):
        world = World(cfg)
        world.tmux = self.tmux
        return world

    def _wrap(self, argv, name, *_a):
        self.boxed.append(name)
        return argv

    def run(self, who, *argv):
        """The real CLI as `who`; the exit code, a refusal as its code."""
        patch = mock.patch.object
        with contextlib.ExitStack() as es:
            for p in (
                patch(isolation, "_not_human", return_value=who),
                patch(cli, "World", self._world),
                patch(cli, "_spawned_detached", return_value=0),
                patch(lifecycle, "_spawn_detached", return_value=None),
                patch(lifecycle, "_confirm_steps", side_effect=lambda *_a, **_k: iter(())),
                patch(lifecycle, "_spawn_titler", return_value=None),
                patch(cr, "refusal", return_value=""),  # podman and the cell user: not here
                patch(cr.ContainerRunner, "confine", return_value=None),
                patch(cr.ContainerRunner, "prepare", return_value=None),
                patch(cr.ContainerRunner, "keep_history", return_value=None),
                patch(cr.ContainerRunner, "wrap", self._wrap),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                es.enter_context(p)
            privacy.reset()  # the 3 s cache of private fleets
            try:
                return cli._dispatch(self.cfg, list(argv))
            except CctError as e:
                return e.exit_code

    @property
    def launched(self):
        """The names that got a pane, in order."""
        return [c.args[0] for c in self.tmux.new_session_detached.call_args_list]

    def view(self):
        """{conversation: (name, boxed, cell, private, not backed up)} as the product decides."""
        privacy.reset()
        off = backupflag.off_agents(self.cfg)
        out = {}
        for name in mapping.all_names(self.cfg):
            m = mapping.load(self.cfg, name)
            fleet = str(m.get("fleet") or "")
            org = cr.launch_org(self.cfg, fleet, m["cwd"])  # what the launch itself asks
            boxed = cr.wanted(self.cfg, org, fleet)
            cell = isolation.effective_sandbox(self.cfg, org, fleet)["cell"]
            out[m["uuid"]] = (name, boxed, cell, privacy.is_private(self.cfg, name), name in off)
        return out

    def step(self, who, *argv):
        """Run one verb; (exit code, what any agent LOST by it, the protections afterwards)."""
        before, n = self.view(), (len(self.launched), len(self.boxed))
        rc = self.run(who, *argv)
        after, lost = self.view(), []
        for conv, (name, boxed, cell, private, nobackup) in before.items():
            _, boxed2, cell2, private2, nobackup2 = after[conv]
            cells = {cell}
            if argv[0] == "rename-fleet" and cell.endswith("/" + argv[1]):
                # its own cell is named after it: the new name, or the old one when refused
                cells.add(cell.removesuffix(argv[1]) + argv[2])
            # a box with no cell (the runner row alone) is the widest box: any cell is narrower
            narrower = not cell or any(cell2 == c or cell2.startswith(c + "/") for c in cells)
            lost += [f"{name}: out of the box"] * (boxed and not boxed2)
            lost += [f"{name}: cell {cell} -> {cell2}"] * (boxed and boxed2 and not narrower)
            lost += [f"{name}: no longer private"] * (private and not private2)
            lost += [f"{name}: backed up again"] * (private and nobackup and not nobackup2)
            if len(self.launched) > n[0]:  # this step launched somebody: argv[0] is its name
                launched_boxed = len(self.boxed) > n[1]
                lost += [f"{name}: launched on the host"] * (
                    name == argv[0] and boxed and not launched_boxed
                )
                # G2: the launch and the settings agree
                assert name != argv[0] or launched_boxed == after[conv][1], (argv, after[conv])
        return rc, lost, sorted(after.values())


@FEWER
@given(SETUP, st.lists(STEP, max_size=6))
@example(ALL_ON, [("org", "set-isolation", "acme", "off"), ("wa", "--detach"), ("fa", "--detach")])
@example(
    ALL_ON,
    [
        ("org", "set-private", "acme", "--fleet", "sec", "off"),
        ("org", "set-backup", "acme", "--fleet", "web", "on"),
        ("org", "set-runner", "acme", "--fleet", "web", "scope"),
        ("rename", "sa", "sa-renamed"),
        ("register", "work", "--name", "wa", "--project", "proj", "--fleet", "free"),
    ],
)
@example(
    {**ALL_ON, "box": ["web"]}, [("org", "set-isolation", "acme", "on"), ("tag", "wa", "+mine")]
)
@example(
    {"box": [], "runner": [], "private": [], "nobackup": ["web"]},
    [("org", "set-backup", "acme", "--fleet", "web", "on"), ("rename", "fa", "fa-renamed")] * 2,
)
@example(
    {"box": [], "runner": [""], "private": [], "nobackup": []},
    [("org", "set-isolation", "acme", "on")],
)
@example(  # boxed by the runner row alone: only set-runner's own gate keeps it
    {"box": [], "runner": [""], "private": [], "nobackup": []},
    [("org", "set-runner", "acme", "clear"), ("wa", "--detach")],
)
def test_g1_g3_no_agent_step_takes_a_protection_away_and_both_modes_decide_alike(
    home, setup, steps
):
    hosts = [_Host(home, mode, setup) for mode in MODES]
    assert hosts[0].view() == hosts[1].view()
    for argv in steps:
        (rc, lost, after), other = (h.step(AGENT, *argv) for h in hosts)
        assert lost == [], (setup, argv)  # G1 (and G2 inside the step)
        # G3; a rename said twice is refused in file mode and answered again in DB mode (session 5)
        assert (lost, after) == other[1:] and (rc == other[0] or argv[0] == "rename"), (setup, argv)


@pytest.mark.parametrize("mode", MODES)
def test_the_human_can_and_the_model_sees_it(home, mode):
    """The set-up is not vacuous: the three protections are there, and the human's own verbs
    remove them (so `lost` does report a loss when there is one)."""
    h = _Host(home, mode, ALL_ON)
    view = {name: rest for name, *rest in h.view().values()}
    assert view == {
        "wa": [True, "acme", True, True],
        "sa": [True, "acme", True, True],
        "fa": [False, "", False, False],
    }
    assert h.step(AGENT, "sa", "--detach")[:2] == (0, []) and h.boxed == ["sa"]
    assert h.step(AGENT, "fa", "--detach")[:2] == (0, []) and h.launched == ["sa", "fa"]
    # an isolated fleet is private: not even the human opens it while its isolation is on
    off = ("org", "set-private", "acme", "--fleet", "sec", "off")
    rc, lost = h.step(HUMAN, *off)[:2]
    assert rc != 0 and lost == []
    assert h.step(HUMAN, "org", "set-isolation", "acme", "off")[:2] == (0, ["sa: out of the box"])
    assert h.step(HUMAN, *off)[:2] == (
        0,
        ["sa: no longer private"],  # the backup row `set-private on` wrote stays off
    )


# -- the counterexamples --------------------------------------------------------------------------
CELL_OF_ITS_OWN = {"box": ["web"], "runner": [], "private": [], "nobackup": []}
ORG_BOX = {"box": [""], "runner": [], "private": [], "nobackup": []}
PRIVATE = {"box": [], "runner": [], "private": ["sec"], "nobackup": []}
LAUNCHED_OR_GATED = {0: True, 2: True}
# #1540 made these verbs human-only, which closed X49-X52 as an agent runs them.


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("setup", "argv"),
    [(CELL_OF_ITS_OWN, ("set-fleet", "wa", "free")), (PRIVATE, ("set-fleet", "sa", "web"))],
)
def test_x49_set_fleet_by_an_agent_takes_no_agent_out_of_its_box_or_its_privacy(
    home, mode, setup, argv
):
    _rc, lost, _after = _Host(home, mode, setup).step(AGENT, *argv)
    assert lost == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("setup", "old"), [(CELL_OF_ITS_OWN, "web"), (PRIVATE, "sec")])
def test_x50_a_renamed_fleet_keeps_its_box_and_its_privacy(home, mode, setup, old):
    _rc, lost, _after = _Host(home, mode, setup).step(AGENT, "rename-fleet", old, old + "-team")
    assert lost == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(("setup", "old"), [(CELL_OF_ITS_OWN, "web"), (PRIVATE, "sec")])
def test_x50_a_fleet_the_human_renames_keeps_its_box_and_its_privacy(home, mode, setup, old):
    """The rename takes the fleet's settings rows along (`fleetcarry.plan`)."""
    rc, lost, _after = _Host(home, mode, setup).step(HUMAN, "rename-fleet", old, old + "-team")
    assert rc == 0 and lost == []


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("setup", "argv"),
    [
        (CELL_OF_ITS_OWN, ("wa", "--fleet", "free", "--detach")),
        (PRIVATE, ("sa", "--fleet", "web", "--detach")),
    ],
)
def test_x51_a_resume_that_names_another_fleet_is_not_a_way_out(home, mode, setup, argv):
    rc, lost, _after = _Host(home, mode, setup).step(AGENT, *argv)
    # launched (0) or refused by a gate (2): any other code is the harness, never a fix
    assert LAUNCHED_OR_GATED[rc] and lost == []


@pytest.mark.parametrize(
    "argv", [("org", "move-fleet", "web", "other"), ("org", "set-folder", "acme", "other")]
)
def test_x52_an_org_registry_write_by_an_agent_moves_no_fleet_out_of_its_cell(home, argv):
    _rc, lost, _after = _Host(home, "db", ORG_BOX).step(AGENT, *argv)
    assert lost == []
