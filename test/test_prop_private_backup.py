"""Bug-class property: private text copied behind the switch, or history lost with it (#1331).

A private fleet's conversations are shown to nobody, but until #1331 the transcript backup still
copied them to the backup disk. The fix states two rules. One: a fleet whose backup is off (said
so, or private and nobody turned it on again) is not read by the backup at all, and only the human
turns it off, or on again for a private fleet. Two: nothing is ever removed. `cct transcripts
purge --apply` is switched off (#1859): it refuses, for every caller.

Generated: chains of steps on three agents in two fleets: a line appended to a transcript or to a
subagent's, a file rewritten (the old copy becomes an older generation), set-private and
set-backup by the human or an agent, a fleet that was private before the backup flag existed,
an agent re-registered into the other fleet, a backup run, a purge. Every written line carries
its own word, and after every step the words found in any file under the backup destination
are compared with what the rules allow, to the word.

  B1  privacy: a backup run copies nothing of an agent whose fleet is off
  B2  history kept: no step, a purge included, ever removes a copied word (a rewrite keeps the old
      generation); `purge --apply` is refused and changes neither a file nor an index row
  B3  not blind: after a backup run every agent of a backed-up fleet has each file in the index,
      byte for byte

The model states the rules, not what main does today. The one place where main breaks them is a
strict expected failure with its own test below, and the generated chains stay out of it (no
agent changes fleet):

  N14  what an agent wrote in a private fleet is not copied after it moves to a public one
"""

import contextlib
import io
import json
import os
import re
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from cct import db, dbcli, dbq, errors, isolation, lifecycle, orgs, privacy
from cct import settings as cct_settings
from cct import transcriptbackup as tb
from cct import transcriptpurge as tp
from cct import transcriptstore as ts
from cct.config import Config
from cct.errors import CctError

BUGPROP = settings(derandomize=True, database=None, deadline=None, max_examples=40)

ORG, FLEETS = "Aorg", ["fa", "fb"]
AGENTS = {  # name: (session uuid, the fleet it starts in)
    "cctt-pb-one": ("00000000-0000-4000-8000-0000000000a1", "fa"),
    "cctt-pb-two": ("00000000-0000-4000-8000-0000000000b2", "fb"),
    "cctt-pb-three": ("00000000-0000-4000-8000-0000000000c3", "fa"),
}
NAMES = sorted(AGENTS)
WORD = re.compile(rb"word-\d+-")

AGENT, FLEET, HUMAN = st.sampled_from(NAMES), st.sampled_from(FLEETS), st.booleans()
STEP = st.one_of(
    st.tuples(st.just("write"), AGENT, st.booleans(), st.booleans()),  # subagent file, rewrite
    st.tuples(st.just("private"), FLEET, st.booleans()),
    st.tuples(st.just("private before the flag existed"), FLEET),
    st.tuples(st.just("flag"), FLEET, st.booleans(), HUMAN),
    st.tuples(st.just("backup")),
    st.tuples(st.just("purge"), FLEET),
)
W1, W3 = ("write", "cctt-pb-one", False, False), ("write", "cctt-pb-three", True, False)
W2, RW1 = ("write", "cctt-pb-two", False, False), ("write", "cctt-pb-one", False, True)
BACKUP, PRIVATE = ("backup",), ("private", "fa", True)


class World:
    """The real config, mappings, transcripts, DB and destination in one temp folder."""

    def __init__(self, tmp):
        self.cfg = Config.from_env(
            {
                "HOME": f"{tmp}/home",
                "CCT_DIR": f"{tmp}/cct",
                "CCT_ROOT": f"{tmp}/agent",
                "CCT_CLAUDE_DIR": f"{tmp}/claude",
                "CCT_CODEX_DIR": f"{tmp}/codex",
                "CCT_OPENCODE_DIR": f"{tmp}/opencode",
                "CCT_PROFILE": f"{tmp}/no-such-profile",
                "CCT_TEST_MODE": "1",
                "CCT_DB": "on",
                "CCT_DB_PRIMARY": "local",
                "CCT_DB_STORES": "transcripts",
                "CCT_HOST": "sandbox",
                "CCT_TRANSCRIPTS_DEST": f"{tmp}/bulk",
            }
        )
        db.init(self.cfg)
        os.mkdir(self.cfg.transcripts_dest)  # the backup disk is there before the first run
        for fleet in FLEETS:
            orgs.add_fleet(self.cfg, ORG, fleet, create_org=True)
        self.fleet = {}
        for name, (_, fleet) in AGENTS.items():
            self.register(name, fleet)
        # the model: what the rules say, kept apart from the code under test
        self.private = dict.fromkeys(FLEETS, False)
        self.said = dict.fromkeys(FLEETS)  # the backup row: None, True or False
        self.written = {name: {} for name in NAMES}  # word: (the fleet it was written in, private)
        self.copied = set()  # the words the destination may, and must, hold

    def register(self, name, fleet):
        """The agent's mapping, as a registration into `fleet` leaves it."""
        path = Path(self.cfg.cct_dir, "sessions", f"{name}.json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"tmux_name": name, "uuid": AGENTS[name][0], "engine": "claude", "fleet": fleet}
            )
        )
        self.fleet[name] = fleet

    def files(self, name):
        """The agent's transcript and its subagent's (either may not exist yet)."""
        uuid = AGENTS[name][0]
        base = Path(self.cfg.projects_dir, "project")
        return [base / f"{uuid}.jsonl", base / uuid / "subagents" / "agent-x.jsonl"]

    def off(self, fleet):
        return self.said[fleet] is False or (self.private[fleet] and self.said[fleet] is not True)

    def verb(self, human, run):
        """Run one verb as the human or as an agent: its exit code."""
        who = "" if human else "an agent's pane"
        said = io.StringIO()
        with (
            mock.patch.object(isolation, "_not_human", return_value=who),
            contextlib.redirect_stdout(said),
            contextlib.redirect_stderr(said),
        ):
            try:
                return run()
            except CctError as e:
                return e.exit_code

    def org_verb(self, human, verb, fleet, on):
        argv = [verb, ORG, "--fleet", fleet, "on" if on else "off"]
        return self.verb(human, lambda: dbcli.cmd_org(self.cfg, argv))

    def bytes_in_destination(self):
        return {
            str(p): p.read_bytes()
            for p in Path(self.cfg.transcripts_dest).rglob("*")
            if p.is_file()
        }

    def words_in_destination(self):
        return {
            w.decode()
            for p in Path(self.cfg.transcripts_dest).rglob("*")
            if p.is_file()
            for w in WORD.findall(p.read_bytes())
        }

    def index(self):
        return {r["local_path"]: r for r in tb.records(self.cfg)}

    def step(self, n, step):
        """Apply one step to the real thing and to the model; return the step's own checks."""
        kind, cfg = step[0], self.cfg
        if kind == "write":
            _, name, sub, rewrite = step
            path = self.files(name)[sub]
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb" if rewrite else "ab") as fh:
                fh.write(b'{"text": "word-%d-"}\n' % n)
            self.written[name][f"word-{n}-"] = (self.fleet[name], self.private[self.fleet[name]])
            return True
        if kind == "private":
            _, fleet, on = step
            rc = self.org_verb(True, "set-private", fleet, on)
            self.private[fleet] = on
            self.said[fleet] = False if on else self.said[fleet]
            return rc == 0
        if kind == "private before the flag existed":  # the privacy row alone, no backup row
            cct_settings.set_value(cfg, "fleet", step[1], privacy.SETTING_KEY, {"on": True})
            privacy.reset()
            self.private[step[1]] = True
            return True
        if kind == "flag":
            _, fleet, on, human = step
            rc = self.org_verb(human, "set-backup", fleet, on)
            refused = (not on or self.private[fleet]) and not human
            self.said[fleet] = self.said[fleet] if refused else on
            return rc == (errors.EXIT_BLOCKED if refused else 0)
        if kind == "move":
            self.register(step[1], step[2])
            return True
        return self.backup() if kind == "backup" else self.purge(step[1])

    def backup(self):
        rc = self.verb(True, lambda: tb.backup(self.cfg))
        dbq.drain(self.cfg, tb.STORE)
        rows, whole = self.index(), True
        for name in NAMES:
            here = self.fleet[name]
            # N14: a word written in a private fleet does not follow its agent into a public one
            written = self.written[name].items()
            carried = {w for w, (fleet, private) in written if private and fleet != here}
            if not self.off(here):
                for path in filter(Path.exists, self.files(name)):
                    words = set(map(bytes.decode, WORD.findall(path.read_bytes())))
                    self.copied |= words - carried
                    if words & carried:
                        continue
                    row = rows.get(str(path), {"state": "", "backup_path": os.devnull})
                    whole &= row["state"] == "present"
                    whole &= Path(row["backup_path"]).read_bytes() == path.read_bytes()  # B3
        return rc == 0 and whole

    def purge(self, fleet):
        """`--apply` is switched off (#1859): refused, and neither a file nor a row changes."""
        cfg, before = self.cfg, (self.bytes_in_destination(), self.index())
        rc = self.verb(True, lambda: tp.command(cfg, ["--fleet", f"{ORG}/{fleet}", "--apply"]))
        return rc == errors.EXIT_BLOCKED and (self.bytes_in_destination(), self.index()) == before


@BUGPROP
@given(st.lists(STEP, min_size=1, max_size=8))
@example([W1, W3, W2, PRIVATE, BACKUP])  # the bug: a private fleet's text is copied
@example([W1, W3, W2, BACKUP, PRIVATE, W1, BACKUP, ("purge", "fa")])  # the copies made before
@example([W1, W2, BACKUP, RW1, BACKUP, RW1, BACKUP, ("private", "fb", True), ("purge", "fb")])
@example([W1, W2, BACKUP, RW1, BACKUP, PRIVATE, ("purge", "fa")])  # the older generations stay
@example([W1, W2, BACKUP, PRIVATE, ("private", "fb", True), ("purge", "fa")])  # fb is off too
@example([W1, W2, BACKUP, PRIVATE, RW1, ("flag", "fb", False, True), ("purge", "fb"), BACKUP])
@example([W1, W2, BACKUP, ("purge", "fa")])  # a purge is refused
@example([W1, PRIVATE, ("flag", "fa", True, False), BACKUP])  # an agent cannot turn it on again
@example([W1, W2, ("private before the flag existed", "fa"), BACKUP])  # off without a row
@example([W1, ("flag", "fa", True, True), PRIVATE, BACKUP])  # an earlier ON does not survive
@example([W1, PRIVATE, ("flag", "fa", True, True), BACKUP, ("purge", "fa")])  # the human can
@example([W1, BACKUP, ("move", "cctt-pb-one", "fb"), W1, BACKUP, PRIVATE, ("purge", "fa")])
@example([W1, PRIVATE, ("private", "fa", False), BACKUP, ("flag", "fa", True, False), BACKUP])
def test_b1_b2_b3_the_backup_follows_the_switch_and_nothing_is_ever_removed(steps):
    _run(steps)


def _run(steps):
    """Every step on a fresh world, the destination compared with the model after each."""
    privacy.reset()
    with (
        tempfile.TemporaryDirectory(prefix="pb-") as tmp,
        mock.patch.object(lifecycle, "_spawn_detached"),  # no background drainer
        mock.patch.object(ts, "low_priority"),  # the test process keeps its priority
        mock.patch.object(db, "_systemctl") as systemctl,
    ):
        world = World(tmp)
        for n, step in enumerate(steps):
            ok = world.step(n, step)
            case = (steps, n)
            assert ok, case
            assert world.words_in_destination() == world.copied, case  # B1, B2 to the word
        assert systemctl.call_count == 0
    privacy.reset()


@pytest.mark.xfail(
    strict=True,
    reason="N14: the backup judges an agent by the fleet it is in now: a move to a public fleet"
    " takes the words of its private time into the backup",
)
def test_n14_words_written_in_a_private_fleet_are_not_copied_after_a_move_to_a_public_one():
    _run([PRIVATE, W1, ("move", "cctt-pb-one", "fb"), BACKUP])
