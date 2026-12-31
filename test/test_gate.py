"""GATE section — the gate runner's own contracts (TEST_SPEC §42).

These are static contracts, not integration cases: they assert the things `_scripts/gate.sh`
depends on to measure anything at all. The runner itself cannot be exercised from here (it
needs the remote box), so what is pinned here is the part that lives in this tree and that
a well-meaning edit would otherwise quietly undo.
"""

import json
import os
import pathlib
import re
import shutil
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.srcscan  # source-scanning test: runs in `make prepush`

REPO = Path(__file__).resolve().parent.parent
MAKEFILE = (REPO / "Makefile").read_text()
GATE_SH = (REPO / "_scripts" / "gate.sh").read_text()
MUTATIONS = REPO / "test" / "mutations"
QUARANTINE = REPO / "test" / "quarantine.txt"
_INERT_KINDS = {
    "EQUIVALENT-UNDER-CURRENT-DATA",
    "COVERED-BY-ANOTHER-GATE",
    "GENUINELY-UNOBSERVABLE",
}


def _runner():
    """The mutation runner itself, imported from _scripts (not a package).

    These cases call ITS helpers rather than re-implementing them: a copy of the rule in the
    test is a second source of the same belief, and the whole lesson of this section is that a
    test written from the same belief as the code cannot falsify it.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("cct_mutate", REPO / "_scripts" / "mutate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MUTATE = _runner()
_hunks = MUTATE.arm_hunks
_trailing = MUTATE.trailing_context


def _quarantine_entries(text):
    """Active node ids in a quarantine file: every line that is not blank and not a comment."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.append(line.split()[0])
    return out


def _dead_entries(nodes):
    """Every node id in `nodes` that no longer names a test that exists.

    A trailing `[param]` is stripped before the lookup: an arm may name ONE case of a
    parametrized test, which is the only way to pin a guard whose siblings would otherwise
    answer a coarse mutation on its behalf (§42 DEBLOAD).
    """
    dead = []
    for node in nodes:
        path, _, name = node.partition("::")
        name = name.split("[", 1)[0]
        target = REPO / path
        whole_dash_file = not name and path.startswith("dash/tests/")
        if not target.exists() or not (whole_dash_file or f"def {name}(" in target.read_text()):
            dead.append(node)
    return dead


def test_gr_01_the_gate_pins_its_pytest_plugin_set():
    """The gate's plugin set is PINNED, never whatever the box has installed.

    Measured while building the runner: the dev box autoloads 10 pytest plugins from its
    shared user site, 7 of them declared nowhere in pyproject [dev] — pytest-rerunfailures
    among them, which RETRIES a failing test. A clean pinned runner loads 3. Unpinned, the
    gate measures a different suite on every box, and the one plugin that would hurt most
    is the one that hides exactly what the gate is for.
    """
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in MAKEFILE
    for plugin in ("-p xdist.plugin", "-p xdist.looponfail", "-p pytest_cov.plugin"):
        assert plugin in MAKEFILE, f"autoload is off but {plugin} is not named — it will not load"
    for target in ("test:", "cov:", "contract:"):
        i = MAKEFILE.index(f"\n{target}")
        recipe = MAKEFILE[i : MAKEFILE.index("\n\n", i)]
        assert "$(PYTEST)" in recipe, f"`make {target[:-1]}` does not go through the pinned runner"


def test_gr_24_the_gate_disarms_setproctitles_environ_rewrite():
    """`SPT_NOENV=1` is pinned for the same reason the plugin set is: an OPTIONAL package must not
    change what the suite measures.

    xdist sets each worker's process title, and `setproctitle` does that by rewriting the
    argv/environ area, which CLOBBERS `/proc/<worker>/environ` down to COLUMNS and LINES.
    `clip._read_environ` reads precisely that file, so `test_read_environ_own_and_missing` is RED on
    any host where the optional `setproctitle` is installed and GREEN where it is not. That is the
    worst shape a red can have: it is a property of the box, so it travels between agents as "works
    for me".

    WHAT THIS TEST CAN AND CANNOT SEE, stated because this box cannot see all of it: this box has
    no `setproctitle` installed, so the failure does not reproduce here and no test here can
    observe the clobbering. What IS checkable here is the two links that carry the fix: the gate
    SETS the knob, and a worker actually RECEIVES it. Running under xdist, this assertion executes
    IN a worker, so the value read below is the inherited one. The remaining link, that
    setproctitle honours SPT_NOENV, is upstream's documented contract and was confirmed on the host
    where the red reproduces: the identical `-n2` run passes with the knob set.
    """
    assert "SPT_NOENV=1" in MAKEFILE
    i = MAKEFILE.index("PYTEST :=")
    assert "SPT_NOENV=1" in MAKEFILE[i : MAKEFILE.index("\n", MAKEFILE.index("pytest_cov", i))], (
        "SPT_NOENV must sit on the PYTEST variable, so every leg inherits it rather than each "
        "target remembering to set it"
    )
    # and the value this process ACTUALLY got: under -n this runs in a worker, so it is the
    # inherited value, which is the link a box without setproctitle can still measure.
    assert os.environ.get("SPT_NOENV") == "1"


def test_gr_02_the_coverage_recipe_appends_to_pythonpath():
    """`cov` must APPEND to PYTHONPATH, never replace it.

    A remote runner installs its pinned tooling with `pip install --target` and carries that
    directory on PYTHONPATH — the only shape in which a symlinked `python3` under a stripped
    PATH can still import coverage (docs/GATE.md, silent failure 3). A bare
    `PYTHONPATH=$(CURDIR)` drops it: measured, the leg died `No module named pytest`, and
    with a venv on PATH it would instead have run and quietly stopped recording one case.
    """
    # the line must be the one feeding `cov`'s pytest: dash-cov spells the same append
    feeds = "\tPYTHONPATH=$(CURDIR)$(if $(PYTHONPATH),:$(PYTHONPATH)) \\\n"
    assert feeds + "\t\t$(PY) scripts/quarantine.py run -- env $(PYTEST)" in MAKEFILE


def test_gr_03_every_mutation_arm_is_anchored_and_names_live_tests():
    """The mutation manifest cannot rot into theatre.

    An arm whose anchor no longer matches patches nothing: the named test stays green and
    the arm reads as "this guard is not pinned" when the truth is "the manifest is stale".
    `_scripts/mutate.py` treats that as a hard error at run time; this case catches it at
    gate time, on every commit, without needing the runner.

    THE THREE INSTRUMENTS AND WHAT THEY DO NOT COVER, stated here because believing them
    exhaustive is the real hazard:
      * gr_03 / gr_11, MANIFEST-WIDE: every arm RESOLVES once and still ends where it did.
        Only a manifest-wide check catches an edit near an arm nobody touched -- `inb-09`, an
        insertion immediately BELOW an anchor, went red here and nowhere else.
      * `select_by_diff` by LINES: every arm anchored on a touched line KILLS.
      * `select_by_diff` by MANIFEST (GR-12): every arm this sha ADDS OR EDITS kills. A new
        arm's manifest is always in its own diff, which is what closes `inb-20`.
    IRREDUCIBLE REMAINDER: an arm whose anchor lines are untouched, whose manifest is
    untouched, and whose property was broken by a change somewhere else entirely. Nothing but
    `--all` closes that, and `--all` over 200+ arms is not a per-sha cost. So a green mutation
    leg means "no arm this sha touched or aimed at is unpinned", never "every guard holds".
    """
    arms = sorted(MUTATIONS.glob("*.json"))
    assert arms, "the mutation manifest is empty"
    _seen_numbers: dict[str, str] = {}
    for path in arms:
        arm = json.loads(path.read_text())
        assert arm["id"] == path.stem, f"{path.name}: id must match the filename"
        assert arm["kind"] in ("removal", "widening"), f"{arm['id']}: unknown kind {arm['kind']}"
        # An arm may carry HUNKS (one guard spanning several lines); every hunk is anchored
        # the same way, because a half-applied revert is a state the product never had.
        hunks = _hunks(arm)
        source = (REPO / arm["file"]).read_text()
        for h in hunks:
            assert h["old"] != h["new"], f"{arm['id']}: a hunk changes nothing"
            hits = source.count(h["old"])
            assert hits == 1, f"{arm['id']}: anchor matches {hits}x in {arm['file']}, must be 1"
        for h in hunks:
            # G4 (Fable review, 2026-12-07): `after` is REGENERATED by `make mutations-refresh`
            # (mutate.py --record-context) whenever the anchor still matches exactly once, and the
            # dev commits the regenerated JSON. This gate therefore no longer compares it: four
            # REDs in one night were hand edits of `after` after a neighbouring edit. What it
            # still guarantees is that the field exists and the anchor resolves ONCE (above); that
            # the arm still KILLS is the mutation leg's job, not this test's. The PREFIX-SURVIVAL
            # drift (an anchor that outlived an edit to its own line as a strict prefix) is now
            # caught by the refresh showing a diff in review, and by the kill check.
            assert "after" in h, f"{arm['id']}: hunk has no `after` (run `make mutations-refresh`)"
        for idx, inert in (arm.get("inert_hunks") or {}).items():
            # A hunk that kills nothing must say WHICH KIND of nothing. The three carry
            # different follow-ups and look identical in free text — a missing pin wearing
            # GENUINELY-UNOBSERVABLE's clothes is how a silently-lost-message half stayed
            # unpinned (rev-03): observable, merely unobserved.
            assert isinstance(inert, dict), f"{arm['id']}: inert hunk {idx} needs kind + why"
            assert inert.get("kind") in _INERT_KINDS, (
                f"{arm['id']}: inert hunk {idx} kind {inert.get('kind')!r} not in {_INERT_KINDS}"
            )
            assert len(inert.get("why") or "") > 40, (
                f"{arm['id']}: inert hunk {idx} needs a real reason, not a label"
            )
        assert arm["tests"], f"{arm['id']}: names no test to go RED"
        # THE ARM NUMBER MUST BE UNIQUE, because the leg line prints it ALONE: "gate-0N KILLED"
        # has to say which arm, and with gate-06 landing it is the line you would read to decide
        # whether the fail-closedness half was ever exercised. Nothing checked this until a second
        # `gate-04` landed GREEN -- full ids differ, so anchoring and selection were both fine, and
        # only the human-facing label was ambiguous.
        #
        # THE KEY IS <unit>-<NN><letter>, AND THE OTHER TWO CANDIDATES ARE BOTH WRONG
        # (cct-rev-lastact measured all three):
        #   NUMERIC  <unit>-<NN>          225 distinct, 5 collisions -- it fires on stk-02/stk-02b,
        #     stk-04/04b, stk-06/06b, stk-13/13e, stk-15/15b, which are a DELIBERATE convention: a
        #     lettered sibling arm on the same numbered concern. A numeric key cannot tell that
        #     from a real reuse, so the rule would go red on five arms nobody touched.
        #   FULL STEM                     230 of 230 by construction -- VACUOUS. The two gate-04
        #     files had different stems, so it would NOT have caught the collision it exists for: a
        #     rule that passes while its own defect sits in the manifest.
        #   SUFFIXED <unit>-<NN><letter>  230 distinct today, and it WAS the single gate-04
        #     collision before the rename. The only key that is both true now and load-bearing.
        prefix = re.match(r"([a-z0-9]+)-(\d+)([a-z]*)", arm["id"])
        assert prefix, f"{arm['id']}: id must start <unit>-<NN>[letter]"
        number = f"{prefix.group(1)}-{prefix.group(2)}{prefix.group(3)}"
        assert number not in _seen_numbers, (
            f"{arm['id']}: arm number {number} is already used by {_seen_numbers[number]} — a leg "
            f"line prints the number alone and could not say which"
        )
        _seen_numbers[number] = arm["id"]
        assert _dead_entries(arm["tests"]) == [], f"{arm['id']}: names tests that do not exist"


def test_gr_15_the_mutation_runner_never_combines_dash_x_with_xdist():
    """`-x` and `-n` are MUTUALLY EXCLUSIVE in the runner's own argv, asserted from the argv.

    THE DEFECT THIS ARMS was shipped and then fixed UNARMED. Under xdist, `-x` turns a FAILED
    session into INTERRUPTED (rc 2), and scoring is on the exit code with anything outside (0, 1)
    read as UNSCORED -- so `mutate --workers 4` reported EVERY KILLED ARM as UNSCORED. A reviewer's
    leg printed "12 arm(s) NOT killed" while all 12 mutants had in fact failed their tests. A
    documented flag that silently inverts the tool's verdict, in the alarming direction.

    IT WAS UNENFORCED BY ALL THREE MECHANISMS (cct-rev-lastact measured it): the fix added 0 arms,
    no test asserted the exclusivity, and `mutate.py` sits in test_qa's `_SCRIPTS_ALLOWED` so the
    100% floor does not measure it either. Putting `-x` back unconditionally broke NOTHING. That is
    the same hole gate.sh's ssh probe had before GR-14, and it gets the same treatment: a rule plus
    an arm (gate-07), because a serial reviewer leg cannot cover a flag it never passes.

    ASSERTED ON THE ARGV, not on the source text: a comment or a refactor can preserve the words
    while losing the property, and the thing that matters is what reaches pytest.
    """
    import subprocess as _sp

    seen = []

    def _rec(argv, **kw):
        seen.append(argv)
        return _sp.CompletedProcess(argv, 1, "", "")

    real = MUTATE.subprocess.run
    MUTATE.subprocess.run = _rec
    try:
        MUTATE.run_tests(["test/test_gate.py"], 0)
        MUTATE.run_tests(["test/test_gate.py"], 4)
    finally:
        MUTATE.subprocess.run = real

    serial, parallel = seen[0], seen[1]
    assert "-x" in serial, "serial scoring relies on -x, and rc 1 is unambiguous there"
    assert "-n" not in serial
    assert "-n" in parallel and "4" in parallel, "the workers flag must still reach pytest"
    assert "-x" not in parallel, (
        "-x under xdist makes every KILLED arm report UNSCORED (rc 2 INTERRUPTED, not 1 FAILED)"
    )


def test_gr_25_the_runner_refuses_an_exit_code_that_no_test_produced(tmp_path, monkeypatch):
    """GR-25 rc 1 with ZERO `FAILED` lines is a crash BANKING AS A KILL, at BOTH scoring sites.

    Scoring is on the exit code and that is the right choice, but rc 1 means "collected and ran,
    some failed" and a fault in a SESSION-SCOPED HOOK breaks that reading: it exits 1 while every
    test passed. Measured on this repo's own conftest before #163, where `pytest_sessionfinish`
    raised FileNotFoundError and the run reported `62 passed`, rc 1, ZERO FAILED lines. Every arm
    scored in that tree banked KILLED without one test having objected to the mutant.

    THE DIRECTIONS ARE NOT SYMMETRIC, which is why this is refused rather than interpreted: a
    false KILLED certifies a guard nobody tested and is silent forever, while a false UNSCORED is
    noisy and costs one rerun. `mutate.py` is outside all three of this repo's enforcement
    mechanisms -- it is in test_qa's `_SCRIPTS_ALLOWED` so the 100% floor does not measure it,
    mypy's `files` is `["cct"]` so the type leg does not either, and no arm was anchored in it --
    so this test and `mutaterc-01` are the only things standing on the rule. Same hole and same
    treatment as GR-15.

    ASSERTED AT BOTH SITES ON PURPOSE. The whole-arm pass refused `rc not in (0, 1)` while the
    per-hunk pass asked `hrc == 0` and credited everything else, so an INTERRUPTED per-hunk run
    read as "this hunk earns its place" -- two sites answering one question separately, the shape
    cwm-28 was written for. They now share one predicate, and the per-hunk half is asserted here
    because it is the half nobody would think to look at.

    FIX-REVERT: let either site score rc 1 without consulting `failed` -> RED.
    """
    # THE WHOLE TABLE, including the two codes that must stay SCOREABLE. A predicate that only
    # ever answered UNSCORED would pass the fix-revert while quietly disabling the tool, so the
    # negative cases are load-bearing rather than decoration.
    assert MUTATE.unscorable_run(0, 0) is None, "a clean pass must still reach SURVIVED"
    assert MUTATE.unscorable_run(1, 3) is None, "rc 1 WITH objections is the ordinary kill"
    assert MUTATE.unscorable_run(1, 0)[0] == "UNSCORED", "rc 1 + no objection is a hook fault"
    assert MUTATE.unscorable_run(2, 5)[0] == "UNSCORED", "xdist INTERRUPTED is not a kill"
    assert "no objection lines" in MUTATE.unscorable_run(1, 0)[1], "the reason travels with it"

    # AND NOW THROUGH THE RUNNER, because the table above is a belief about a helper until
    # something proves `score_arm` consults it. `_apply_and_run` is replaced so no pytest runs:
    # what is under test is the SCORING, and a real run could only reach rc 1 + 0 failed by
    # breaking the harness on purpose.
    src = "line one\nGUARD = True\nSECOND = True\nline four\n"
    (tmp_path / "subject.py").write_text(src)
    monkeypatch.setattr(MUTATE, "REPO", str(tmp_path))
    seen = []

    def _canned(results):
        def _run(target, original, hunks, arm, workers):
            # (rc, failed, errored, wall) -- the arity is part of the contract, and GR-26 pins
            # that `errored` is real rather than padding.
            seen.append(len(hunks))
            return results.pop(0)

        return _run

    base = {"file": "subject.py", "tests": ["test/test_gate.py"]}
    monkeypatch.setattr(MUTATE, "_apply_and_run", _canned([(1, 0, 0, 0.1)]))
    rec = MUTATE.score_arm(
        {**base, "id": "probe-1", "old": "GUARD = True", "new": "GUARD = False", "after": ""},
        0,
        False,
    )
    assert rec["verdict"] == "UNSCORED", rec
    assert "no objection lines" in rec["detail"], rec

    # THE PER-HUNK SITE. The whole-arm run is a genuine kill (rc 1, 2 failed) so the per-hunk
    # pass is reached, and hunk 0's own rc 1 with nothing failed must not be credited as pinned.
    monkeypatch.setattr(MUTATE, "_apply_and_run", _canned([(1, 2, 0, 0.1), (1, 0, 0, 0.1)]))
    rec2 = MUTATE.score_arm(
        {
            **base,
            "id": "probe-2",
            "hunks": [
                {"old": "GUARD = True", "new": "GUARD = False", "after": ""},
                {"old": "SECOND = True", "new": "SECOND = False", "after": ""},
            ],
        },
        0,
        False,
    )
    assert rec2["verdict"] == "UNSCORED", rec2
    assert rec2["detail"].startswith("hunk 0:"), rec2["detail"]
    assert rec2["verdict"] != "HUNK_UNPINNED", "a faulted run is not a finding about the manifest"
    # 1 hunk (probe-1), then 2 (probe-2 whole-arm), then 1 (hunk 0 alone) and no further pass:
    # the refusal must STOP the per-hunk walk, not merely annotate it.
    assert seen == [1, 2, 1], seen

    # THE FILE IS RESTORED EVEN THOUGH THE ARM WAS NEVER SCORED, which is `score_arm`'s `finally`
    # and the reason a faulted run is safe to re-run at all.
    assert (tmp_path / "subject.py").read_text() == src


def test_gr_26_both_of_pytests_objection_channels_are_counted(tmp_path, monkeypatch):
    """GR-26 a mutant caught by a SETUP ERROR has objected, and the runner must count it.

    pytest objects through TWO channels. A failing test prints `FAILED <nodeid>`; a test whose
    fixture or setup raises prints `ERROR <nodeid>` and NO FAILED line. `objections` counted only
    the first, so an arm whose mutant breaks a fixture produced rc 1 with zero counted objections
    and scored UNSCORED although a named test had objected.

    FOUND POST-MERGE BY cct-rev-lastact, against the commit that introduced the refusal. The
    direction is safe -- it can never produce a false KILLED -- but it is DETERMINISTIC rather
    than transient, and that is what made it worth fixing: the justification for refusing on
    rc 1 + nothing-objected is that a false UNSCORED merely costs one rerun, which assumes the
    misreading goes away when you run it again. This one does not. Such an arm can never score at
    all, and the natural response to a permanently unscoreable arm is to weaken it or ignore it.

    DRIVEN THROUGH `run_tests` AGAINST REAL PYTEST OUTPUT, not against hand-written summary text:
    the claim is about what pytest actually prints, so a test that asserts my belief about its
    format would be the same mistake one level up. The subject files are generated in a tmp dir
    and `REPO` is pointed at it, so this exercises the production call path.

    FIX-REVERT: count only `^FAILED ` lines -> RED.
    """
    (tmp_path / "test_plain_failure.py").write_text(
        "def test_an_ordinary_objection():\n    assert False, 'ordinary'\n"
    )
    (tmp_path / "test_setup_error.py").write_text(
        "import pytest\n\n\n"
        "@pytest.fixture\n"
        "def broken():\n"
        "    raise RuntimeError('the fixture itself blew up')\n\n\n"
        "def test_mutant_caught_by_setup(broken):\n"
        "    assert True\n"
    )
    monkeypatch.setattr(MUTATE, "REPO", str(tmp_path))

    rc, failed, errored, _wall = MUTATE.run_tests(["test_plain_failure.py"], 0)
    assert (rc, failed, errored) == (1, 1, 0), "an ordinary failure is the FAILED channel"

    rc2, failed2, errored2, _w2 = MUTATE.run_tests(["test_setup_error.py"], 0)
    assert (rc2, failed2, errored2) == (1, 0, 1), (
        "a fixture error prints ERROR and no FAILED line -- this is the whole point"
    )

    # THE CONSEQUENCE, asserted in BOTH directions so the sum is pinned rather than the parse.
    assert MUTATE.unscorable_run(rc2, failed2 + errored2) is None, (
        "an ERROR-caught mutant objected, so the arm must remain scoreable"
    )
    assert MUTATE.unscorable_run(rc2, failed2) is not None, (
        "and the pre-fix input DID refuse it -- this is the defect, pinned by its own input"
    )

    # A mid-line "ERROR" in a traceback or in a test's own output is not a summary row.
    assert MUTATE.objections("    raise ERROR here\nE   ERROR boom\n") == (0, 0)
    assert MUTATE.objections("FAILED a::b - x\nERROR c::d - y\n") == (1, 1)


def test_gr_14_the_gate_preflight_probes_for_the_ssh_client():
    """GR-14 the ssh-client probe cannot EVAPORATE from gate.sh, which nothing else enforces.

    `_scripts/gate.sh` sits outside all three of this repo's content enforcement mechanisms
    (cct-rev-lastact): the 100% floor does not measure it -- it is in test_qa.py's
    `_SCRIPTS_ALLOWED`, deliberately -- no arm anchored in it, and no GR rule read its text. The
    asymmetry was concrete: delete the Makefile's plugin pin and GR-01 fails; delete its
    PYTHONPATH append and GR-02 fails; delete preflight's ssh probe and `make check` stayed GREEN
    while the remote gate silently stopped probing, whose first symptom is the opaque
    `assert '' == '127.0.0.1'` the probe exists to prevent -- on a box where nobody will
    connect the two.

    This is the Makefile pattern applied to the gate runner, not a new one: GR-01 greps MAKEFILE
    for the pins it depends on, and test_gate.py's own section docstring says it asserts "the
    things _scripts/gate.sh relies on". It asserts PRESENCE and FAIL-CLOSEDNESS only. It does NOT
    assert that the probe fires: the environment half cannot be staged from inside pytest, it was
    demonstrated by hand with PATH stripped, and the lane re-measures it on every run.
    """
    i = GATE_SH.index("\npreflight () {")
    body = GATE_SH[i : GATE_SH.index("\n}", i)]
    assert "command -v ssh" in body, (
        "gate.sh's preflight no longer probes for an ssh client. IDN-08/IDN-17 invoke `ssh -G` for "
        "real, and without the binary the gate fails as `assert '' == '127.0.0.1'` with nothing "
        "naming the cause -- which is the shape preflight exists to catch BEFORE a leg runs."
    )
    # BOUNDED AT THE PROBE'S OWN BRACE GROUP, not at the next blank line. The blank-line version
    # was correct only because the probe happens to be the LAST check before `echo "PREFLIGHT ok"`
    # (cct-rev-lastact): add a mode 6 below it with no blank line between, and the window would
    # swallow mode 6's own PREFLIGHT FAIL and return 1 -- so downgrading THIS probe to a warning
    # would still pass. A predicate correct because of what the file happens to look like, which
    # is the family of the hardcoded kind="send" and test_cov_top's fixture order. The first
    # `; }` ends the probe's own `|| { ...; }` and cannot reach a later mode.
    after = body.split("command -v ssh", 1)[1].split("; }", 1)[0]
    assert "PREFLIGHT FAIL" in after and "return 1" in after, (
        "the ssh probe no longer FAILS CLOSED: a warning would let the leg run and report the "
        "opaque assertion instead of the missing binary."
    )


def test_gr_04_quarantine_entries_name_a_live_test():
    """Quarantine is a holding pattern with a deadline, so a stale entry must be visible.

    The negative controls matter more than the positive one here: today the file is empty,
    so `_dead_entries([]) == []` would pass whether the check works or not. Pinning both
    failure shapes proves the empty result means "every entry names a live test" rather
    than "the check never looked".
    """
    assert _quarantine_entries("# c\n\n test/test_x.py::test_a   # 2026-01-01 owner why\n") == [
        "test/test_x.py::test_a"
    ]
    assert _dead_entries(_quarantine_entries(QUARANTINE.read_text())) == []
    assert (
        _dead_entries(
            [f"test/test_gate.py::{test_gr_04_quarantine_entries_name_a_live_test.__name__}"]
        )
        == []
    )
    assert _dead_entries(["test/test_gate.py::test_no_such_test"]) == [
        "test/test_gate.py::test_no_such_test"
    ]
    assert _dead_entries(["test/test_gone.py::test_x"]) == ["test/test_gone.py::test_x"]
    # a dash entry is a whole file; a python file with no test name is not an entry
    assert _dead_entries(["dash/tests/test_favicon.py", "test/test_gate.py"]) == [
        "test/test_gate.py"
    ]
    # a [param] suffix is stripped for the lookup, but a bogus base name still fails
    assert (
        _dead_entries(["test/test_dlg.py::test_dlg_01_all_six_dialogs_classify_blocked[exitplan]"])
        == []
    )
    assert _dead_entries(["test/test_dlg.py::test_no_such_test[exitplan]"]) == [
        "test/test_dlg.py::test_no_such_test[exitplan]"
    ]


def test_gr_10_the_quiet_prefix_survival_is_caught_and_compile_is_blind_to_it():
    """THE CLASS, not the instance — and the instance was the lucky one.

    `chain-13` anchored on a block ending `return nxt`; the line became `return nxt, when`, so
    the anchor survived as a strict PREFIX, matched once, applied, and left `, when` dangling.
    That one happened to produce a SyntaxError, which is the LOUD variant, and compile() catches
    it. The reviewer built the QUIET variant: with a simple-expression replacement the leftover
    splices in, the mutant PARSES, runs, and scores a verdict on behaviour the arm was never
    written to test — with nothing at all to flag it.

    Both shapes are asserted here, because the whole point is that the cheap belt does not cover
    the class. No purely structural rule can: "a multi-line anchor must end at a line boundary"
    looked exact and flags 30 of this manifest's 36 multi-line anchors. The stored trailing
    context is the price, and for an anchor already ending at a line boundary it is "" and free.
    """
    authored, grown = "def f():\n    return nxt\n", "def f():\n    return nxt, when\n"
    anchor, repl = "    return nxt", "    return None"
    hunk = {"old": anchor, "new": repl, "after": _trailing(authored, anchor)}
    assert hunk["after"] == "", "authored at a line boundary, so the check costs nothing"

    assert grown.count(anchor) == 1, "the existing anchor check is satisfied"
    mutant = grown.replace(anchor, repl, 1)
    assert mutant.splitlines()[1] == "    return None, when"
    compile(mutant, "<quiet>", "exec")  # PARSES: compile() cannot see this one
    assert MUTATE.context_drift(grown, [hunk]), "the runner's own check must flag it"
    assert not MUTATE.context_drift(authored, [hunk]), "and must not cry wolf on the real thing"

    # the other shape the reviewer named: a grown expression, still valid, wrong target
    h2 = {"old": "x = 1", "new": "x = 2", "after": _trailing("x = 1\n", "x = 1")}
    compile("x = 1 + y\n".replace("x = 1", "x = 2", 1), "<quiet2>", "exec")
    assert MUTATE.context_drift("x = 1 + y\n", [h2])

    # a hunk with NO `after` at all must not read as "empty trailing context"
    assert MUTATE.context_drift(authored, [{"old": anchor, "new": repl}])


def _send_kinds_rule():
    """The send-kinds check from _scripts, imported the same way as the mutation runner."""
    import importlib.util

    path = REPO / "scripts" / "send_kinds_check.py"
    body = path.read_text(encoding="utf-8")
    # GUARD BEFORE CONCLUSION (cct-rev-lastact): an EMPTY FILE IS VALID PYTHON, so `ast.parse`
    # cannot distinguish empty from correct. I truncated this rule to 0 bytes once and my own
    # syntax check reported "parses OK". Silence is not success, and it is not failure either --
    # it says nothing until the instrument is proven present and runnable.
    assert body.strip(), f"{path} is EMPTY"
    assert len(body) > 4000, f"{path} is suspiciously small ({len(body)} bytes)"
    spec = importlib.util.spec_from_file_location("cct_send_kinds", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_gr_13_the_allow_list_equals_what_the_send_path_can_emit():
    """GR-13 [U] the metric's `_SEND_KINDS` must equal the kinds `send()` can actually emit.

    `_SEND_KINDS` was a list that was correct when written, and it stopped being correct without
    anything noticing: `dm` sat in it while being the HUMAN FEED, so all 779 dm rows on the live
    bus landed in the `confirmed` remainder. Both halves derive from existing code -- the bucket
    keys from the metric script, the kinds from `send()`'s default plus every override -- so
    neither side is hand-maintained.

    THE DISCRIMINATOR IS A DELIVERY-OUTCOME STATUS, NOT ANY STATUS. "Kinds at any status-carrying
    log_message site" yields `inbox-drain` too, because four of the six such sites are drain rows
    with `drain-refused`/`drain-delivered`, and that readmits the defect f7dd088 removed.
    """
    assert _send_kinds_rule().check(str(REPO)) == 0


def test_gr_13c_the_rules_cli_entry_runs(monkeypatch):
    """GR-13 [U] `main()` is the shape a human and the Makefile use, and GR-13/13b drive
    `check()` directly -- so the argv wrapper was the one path no test reached. It defaults to
    "." and passes argv[1] through; both are asserted here because a CLI entry that cannot be
    invoked is dead code wearing a public name. `check` is recorded, not run: GR-13 above already
    pays for the whole-tree scan."""
    mod = _send_kinds_rule()
    seen = []
    monkeypatch.setattr(mod, "check", lambda repo: seen.append(repo) or 7)
    monkeypatch.setattr(mod.sys, "argv", ["send_kinds_check.py", str(REPO)])
    assert mod.main() == 7  # check's verdict is main's
    monkeypatch.setattr(mod.sys, "argv", ["send_kinds_check.py"])
    assert mod.main() == 7
    assert seen == [str(REPO), "."]


def test_gr_13b_the_rule_is_verified_by_a_positive_and_negative_control_set(tmp_path):
    """GR-13 [U] the RULE's own acceptance test: five dirty trees and one clean control.

    A rule verified once by hand and never again is the shape it exists to police. Each dirty
    tree is dirty in EXACTLY ONE WAY and its allow-list is what the tree emits ABSENT the defect,
    so the only possible source of a report is the defect under test -- an earlier version listed
    an unreachable kind in three cases and so passed for the wrong reason, certifying four
    regressions.

    EXACT EXPECTED CODES, not `rc > 0`: adding `EXIT_PRECONDITION = 2` would otherwise be
    absorbed, counting a COULD-NOT-EVALUATE as a successful detection. Measured on a live
    per-case regression: `rc > 0` wrongly passes three of six, and cannot express case F at all.

    INDEPENDENCE OF ROUTE DOES NOT BUY INDEPENDENCE OF INPUT (cct-rev-lastact): two
    implementations of this rule, written independently, agreed to the character on the real tree
    and were BOTH wrong about a positional `kind`, because the real tree's only override is a
    KEYWORD so neither ever exercised that path.
    """
    mod = _send_kinds_rule()
    metric = (
        "_SEND_KINDS = frozenset({%s})\ndef main():\n"
        '    if status == "delivered-unconfirmed": pass\n'
        '    elif status == "delivered-queued": pass\n'
        '    elif status == "parked-on-wake": pass\n'
    )
    # the ordinary messaging.py: `kind` positional-or-keyword with a literal default
    msg_pos = (
        '_PARKED = "parked-on-wake"\n'
        'def send(cfg, world, target, msg, high=False, transport=None, kind="send"):\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=_PARKED)\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=status)\n'
    )
    # KEYWORD-ONLY `kind`: a different signature shape the resolver must also read
    msg_kwonly = (
        '_PARKED = "parked-on-wake"\n'
        'def send(cfg, world, target, msg, *, high=False, kind="send"):\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=_PARKED)\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=status)\n'
    )
    # NO `kind` default at all: the rule cannot run and must say so
    msg_nodefault = (
        '_PARKED = "parked-on-wake"\n'
        "def send(cfg, world, target, msg):\n"
        '    log_message(cfg, "a", target, "p", "normal", "send", msg, status=_PARKED)\n'
    )
    # a status argument that is neither a literal nor a name, so it resolves to <expr>
    msg_expr = (
        '_PARKED = "parked-on-wake"\n'
        'def send(cfg, world, target, msg, high=False, transport=None, kind="send"):\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=f"{_PARKED}")\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=_PARKED)\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=status)\n'
    )
    # only ONE bucketed site, so assertion 1 must fail
    msg_onesite = (
        '_PARKED = "parked-on-wake"\n'
        'def send(cfg, world, target, msg, high=False, transport=None, kind="send"):\n'
        '    log_message(cfg, "a", target, "p", "normal", kind, msg, status=_PARKED)\n'
    )
    send = "from .messaging import send\n"
    go_kw = send + 'def go(c, w): send(c, w, "t", "m", kind="broadcast")\n'
    cases = [
        (
            "positional kind, caller sorts BEFORE messaging.py",
            '"send"',
            msg_pos,
            send + 'def go(c, w): send(c, w, "t", "m", False, None, "sneaky")\n',
            1,
        ),
        ("args splat", '"send"', msg_pos, send + "def go(c, r): send(c, *r)\n", 1),
        ("kwargs splat", '"send"', msg_pos, send + "def go(c, o): send(c, **o)\n", 1),
        (
            "positional non-literal",
            '"send"',
            msg_pos,
            send + 'def go(c, w, k): send(c, w, "t", "m", False, None, k)\n',
            1,
        ),
        (
            "keyword non-literal",
            '"send"',
            msg_pos,
            send + "def go(c, w, k): send(c, w, kind=k)\n",
            1,
        ),
        ("CLEAN control", '"send", "broadcast"', msg_pos, go_kw, 0),
        ("CLEAN control with a KEYWORD-ONLY kind", '"send", "broadcast"', msg_kwonly, go_kw, 0),
        (
            "CLEAN control with a non-literal status expression",
            '"send", "broadcast"',
            msg_expr,
            go_kw,
            0,
        ),
        ("only ONE bucketed site: assertion 1 fails", '"send", "broadcast"', msg_onesite, go_kw, 1),
        ("no kind default: PRECONDITION", '"send"', msg_nodefault, go_kw, 2),
        ("no send() call anywhere: PRECONDITION", '"send"', msg_pos, "def go(c, w): pass\n", 2),
    ]
    for name, allow, messaging, caller, want in cases:
        tree = tmp_path / name.split(",")[0].replace(" ", "_").replace(":", "")
        (tree / "cct").mkdir(parents=True)
        (tree / "_scripts").mkdir()
        (tree / "_scripts" / "bus_unconfirmed_rate.py").write_text(metric % allow)
        (tree / "cct" / "messaging.py").write_text(messaging)
        # aaa_ so the caller sorts BEFORE messaging.py: the one-pass ordering defect's case
        (tree / "cct" / "aaa_caller.py").write_text(caller)
        assert mod.check(str(tree)) == want, name


def test_gr_12_an_added_or_edited_arm_is_selected_by_its_own_manifest():
    """GR-12 [U] `--base` must run the arms a sha ADDS, not only those aimed at touched code.

    The line predicate asks "did the diff touch the code this arm is aimed at", which misses an
    arm added AWAY FROM the diff. Live instance: `inb-20`'s anchor is the park log site, and the
    sha that introduced it only added a test and a manifest — so the leg reported rc 0 with
    every arm killed while the new arm had never run once. A new arm's own manifest is ALWAYS in
    its own diff, so selecting on the manifest closes that case completely.

    Sibling of the blind spot the same runner already had: `inb-09` was an INSERTION BELOW an
    anchor, caught only by the manifest-wide gr_03/gr_11. Three instruments, and the
    IRREDUCIBLE REMAINDER is written down in gr_03's docstring rather than left to inference:
    an arm whose anchor lines are untouched, whose manifest is untouched, and whose property was
    broken by a change somewhere else. Only `--all` closes that, which is not a per-sha cost.
    """
    src = (REPO / "cct" / "inbox.py").read_text()
    anchor_text = "def has_mail(cfg: Config, name: str) -> bool:"
    assert src.count(anchor_text) == 1, "the synthetic arm needs a unique anchor"
    arm = {
        "id": "zz-synthetic-not-on-disk",
        "unit": "GATE-SELF-TEST",
        "kind": "removal",
        "file": "cct/inbox.py",
        "old": anchor_text,
        "new": "def has_mail(cfg: Config, name: str) -> bool:  # mutated",
        "tests": ["test/test_inb.py::test_inb_05_an_empty_inbox_file_is_not_mail"],
        "after": "",
    }
    manifest = f"test/mutations/{arm['id']}.json"

    # THE TRUTH TABLE HAS FOUR CELLS. My first version of this case asserted three and left out
    # the LINE predicate's own POSITIVE cell -- the one every `mutate --base` leg has always
    # depended on, and which the reviewer found was pinned NOWHERE in the tree. It matters more
    # now than it did an hour ago, and the real symptom is WORSE than predicted. MEASURED by
    # disabling only the line predicate and leaving the manifest one intact: this case goes RED,
    # and `mutate --base b58ed0b` reports rc 0 with 14 arm(s) selected -- a leg that looks
    # entirely healthy, because the manifest predicate alone keeps the count plausible. Not
    # "fewer arms" and not rc 4 NOTHING MEASURED; a NORMAL-looking green. So nothing downstream
    # of this assert can see the line predicate break at all.
    #
    #                        manifest touched    manifest untouched
    #   anchor lines hit   |  select            |  SELECT   <- the cell that was missing
    #   anchor lines miss  |  select            |  skip
    first, _last = MUTATE.arm_span(src, arm["old"])  # computed, never a hardcoded line number
    assert MUTATE.select_by_diff([arm], {"cct/inbox.py": {first}}) == [arm]
    assert MUTATE.select_by_diff([arm], {manifest: {1, 2, 3}}) == [arm]
    # and the two predicates are INDEPENDENT in BOTH directions, so neither can later be read as
    # implying the other: my original three covered manifest-independent-of-lines only.
    assert MUTATE.select_by_diff([arm], {}) == []
    far = set(range(1, 6))  # lines nowhere near the anchor
    # the SPAN, not its endpoints: `arm_span` returns first == last for a single-line anchor,
    # so {first, _last} and range(first, _last + 1) coincide TODAY and the guard is exact only
    # by accident of this fixture. Measured on a 5-line anchor (first 47, last 51) with
    # far = {48}: the endpoint form PASSES while select_by_diff really does select, which is
    # the negative-cell-that-is-secretly-positive this assert exists to prevent. Same class as
    # the hardcoded `"kind": "send"` -- a property holding because of what the fixture happens
    # to be, with nothing noticing when the fixture changes (cct-rev-lastact, 2026-10-20).
    assert far.isdisjoint(range(first, _last + 1)), "the negative cell must miss the SPAN"
    assert MUTATE.select_by_diff([arm], {"cct/inbox.py": far}) == []


def test_gr_11_every_arm_anchor_still_resolves_once():
    """The manifest-wide form of GR-10, stated as a count so a silent regression to zero
    checked arms is visible: most anchors end at a line boundary (free), and the rest carry
    real trailing context that is now pinned."""
    arms = sorted(MUTATIONS.glob("*.json"))
    free = pinned = 0
    for path in arms:
        arm = json.loads(path.read_text())
        source = (REPO / arm["file"]).read_text()
        for h in _hunks(arm):
            assert source.count(h["old"]) == 1, arm["id"]  # G4: match once; `after` is regenerated
            if h["after"]:
                pinned += 1
            else:
                free += 1
    # NOT a hardcoded total: that is brittle the moment an arm is added, and it already failed
    # for exactly that reason. What must be true is that the loop SAW every hunk in the manifest
    # (so a filter or an early return cannot quietly check nothing) and that the manifest has not
    # collapsed to a handful.
    expected = sum(len(_hunks(json.loads(p.read_text()))) for p in arms)
    assert free + pinned == expected, f"checked {free + pinned} hunks, manifest has {expected}"
    assert expected >= 70, f"only {expected} hunks in the manifest — did a glob break?"
    assert pinned >= 15, (
        f"only {pinned} hunks carry real trailing context — did a migration drop it?"
    )


def test_gr_16_the_sandbox_bin_teardown_is_symmetric_with_its_creation():
    """GR-16 [U] conftest's `cct-sbxbin-*` teardown is registered where the dir is CREATED.

    LEAK F4, 2026-10-22: 4299 of these directories had accumulated with no teardown anywhere,
    ~208 per gate lane. The fix is not "an rmtree exists" -- it is that teardown REACHABILITY
    matches creation reachability. `os.makedirs(_SANDBOX_BIN)` runs at conftest IMPORT,
    unconditionally, while the pre-existing `atexit.register(_sweep_and_report)` sits inside
    `pytest_configure`. A removal placed in that hook -- even ahead of its `X07 is None` guard,
    which was the first recommendation -- inherits the gap and cannot reach the paths that leak
    MOST: a conftest import error, a plugin failure or an abort during collection creates the
    directory and never registers the hook at all. Measured: a `--collect-only` run executes
    zero tests and still paid one directory before the fix, zero after.

    Asserted structurally rather than by counting /tmp, because /tmp is SHARED -- a peer's
    concurrent lane creating its own dirs inside the measurement window briefly convinced me the
    fix had failed. A controlled per-run count needs a private TMPDIR; the invariant does not.
    """
    import ast

    src = (REPO / "test" / "conftest.py").read_text()
    tree = ast.parse(src)

    def _enclosing(lineno: int):
        # max() over a comprehension rather than a running "best", because the running version
        # left an arc the floor could never satisfy: ast.walk yields outer defs before inner
        # ones, so `n.lineno > best.lineno` is never FALSE and 617->613 stayed partial. Both
        # arms of the conditional below ARE driven -- a module-level line gives no candidates,
        # a nested one gives some.
        cands = [
            n
            for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and n.lineno <= lineno <= (n.end_lineno or n.lineno)
        ]
        return max(cands, key=lambda n: n.lineno) if cands else None

    creates = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and getattr(n.func, "attr", "") == "makedirs"
        and any(isinstance(a, ast.Name) and a.id == "_SANDBOX_BIN" for a in n.args)
    ]
    assert creates, "no makedirs(_SANDBOX_BIN) in conftest -- this check has lost its subject"
    for ln in creates:
        assert _enclosing(ln) is None, f"creation moved into a function at line {ln}"

    touchers = {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(isinstance(x, ast.Name) and x.id == "_SANDBOX_BIN" for x in ast.walk(n))
    }
    regs: dict[str, str | None] = {}
    for n in ast.walk(tree):
        if (
            isinstance(n, ast.Call)
            and getattr(n.func, "attr", "") == "register"
            and getattr(getattr(n.func, "value", None), "id", "") == "atexit"
            and n.args
            and isinstance(n.args[0], ast.Name)
        ):
            enc = _enclosing(n.lineno)
            regs[n.args[0].id] = enc.name if enc else None

    teardowns = {k: v for k, v in regs.items() if k in touchers}
    assert teardowns, (
        "nothing registered with atexit touches _SANDBOX_BIN, so the F4 leak is unfixed: every "
        "run creates a cct-sbxbin-<RUNID> dir that nothing removes"
    )
    for fn, enc in teardowns.items():
        assert enc is None, (
            f"atexit.register({fn}) is nested inside {enc}(), so it is not registered on the "
            f"import/collection-failure paths -- exactly the ones that leak most. Register it at "
            f"MODULE LEVEL beside the makedirs."
        )

    # POSITIVE CONTROL: the walk must still be able to SEE a nested registration, or the pass
    # above is vacuous -- a broken matcher reports "module level" for everything.
    assert regs.get("_sweep_and_report") == "pytest_configure", (
        f"control lost: _sweep_and_report reads as {regs.get('_sweep_and_report')!r}, so this "
        f"check can no longer tell nested from module-level and its PASS above is empty"
    )


def test_gr_17_the_sandbox_bin_teardown_refuses_a_path_outside_its_own_prefix(
    tmp_path, monkeypatch
):
    """GR-17 [U] `_rm_sandbox_bin` removes its OWN dir and refuses anything else.

    GR-16 pins WHERE the teardown is registered; this pins WHAT it is willing to delete, and it
    exists for a second reason worth stating: the function body is otherwise UNREACHABLE BY
    COVERAGE. It runs from `atexit`, i.e. at interpreter exit, long after pytest-cov has stopped
    collecting — so the one fix that HAD to be registered at module level to be reachable is the
    one the suite running it cannot measure. A `# pragma: no cover` would have silenced that
    honestly enough and tested nothing; calling it directly covers the body AND pins the guard.

    THE GUARD MATTERS BECAUSE THIS IS THE FUNCTION THAT DELETES. The same structural
    blast-radius shape `_retire_sandbox` uses: refuse anything that is not a DIRECT CHILD of the
    temp dir carrying this harness's own prefix. Both refusal arcs are driven with real
    directories, so neither is an unreachable guard.
    """
    import conftest

    # OURS: direct child of gettempdir with the harness prefix -> removed
    mine = pathlib.Path(tempfile.gettempdir()) / f"cct-sbxbin-{os.getpid()}-gr17"
    mine.mkdir(exist_ok=True)
    (mine / "cct").write_text("#!/bin/sh\n")
    monkeypatch.setattr(conftest, "_SANDBOX_BIN", str(mine))
    conftest._rm_sandbox_bin()
    assert not mine.exists(), "its own dir survived"

    # NOT A DIRECT CHILD of the temp dir -> refused, even with the right prefix
    nested = tmp_path / "cct-sbxbin-nested-gr17"
    nested.mkdir()
    monkeypatch.setattr(conftest, "_SANDBOX_BIN", str(nested))
    conftest._rm_sandbox_bin()
    assert nested.exists(), "removed a path outside the temp dir"

    # RIGHT PLACE, WRONG PREFIX -> refused
    foreign = pathlib.Path(tempfile.gettempdir()) / f"not-a-sandbox-{os.getpid()}-gr17"
    foreign.mkdir(exist_ok=True)
    try:
        monkeypatch.setattr(conftest, "_SANDBOX_BIN", str(foreign))
        conftest._rm_sandbox_bin()
        assert foreign.exists(), "removed a temp dir that is not this harness's"
    finally:
        shutil.rmtree(foreign, ignore_errors=True)
