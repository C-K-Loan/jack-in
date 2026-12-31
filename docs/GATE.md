# The gate: what runs, where, and how it proves it measured anything

`_scripts/gate.sh` is the gate. It is driven from the dev box and executes on a remote
runner (`host-b2` by default) over ssh. This document is the contract; the script is the
implementation.

## Why remote at all

Measured at `229aab2` on host-b2 (16 cores, py3.12.3): the full suite is **386 s serial** and
**51 s at `-n 12`**, same commit, same box, clean exit. The suite is serial-bound, not
slow. The dev box is where the human works and where the render jobs land; the runner is a box
that is idle more often than not. Moving the gate there costs no product change.

## Preflight (#58)

`scripts/gate_preflight.py --sha <sha> --ref <branch> --repo <path> --log <file>` runs first:
the sha is recorded, a ref that moved since the request refuses (naming both commits), a dirty
tree at that sha refuses, and the verdict line lands in the log (`GATE_PREFLIGHT_LOG`, default
`~/.cct-gate/preflight.log`) so a later reader knows which commit a gate line was about.

## Lanes

| lane | legs | when |
|---|---|---|
| `push` | `fast` + `suite` | before you push. Target ~2 min. |
| `review` | `fast` + `coverage` + `mutation` + `flake` | dev self-gate, and the reviewer's independent run. **Measured ~2 min**, not the ~10 the plan projected — the coverage leg is parallel. |
| `nightly` | `fast` + `coverage` + `mutation --all` + `flakefull` | unattended, on a schedule. |

```
_scripts/gate.sh                      # review lane on HEAD
_scripts/gate.sh --lane push          # ~2 min, before pushing
_scripts/gate.sh <sha> --base <tip>   # gate a specific commit, mutations scoped to its diff
_scripts/gate.sh --lane nightly       # 20x full suite + the whole mutation matrix
```

Exit code is the worst leg's. `2` means BLOCKED — the runner was too busy to measure and
nothing ran; retry later rather than treating it as a failure.

### Why the review lane has no `suite` leg

Two `-n 12` legs do not fit a 16-core box, and oversubscription does not merely slow a leg
down — **it changes its answer**. Measured while building this runner: a coverage leg that
overlapped a foreign `ffmpeg` render took 227 s instead of 117 s and produced two failures
that did not reproduce on a quiet box. `make cov` already runs the whole suite, instrumented,
so a `suite` leg beside it would be the same tests twice, fighting for the same cores. The
push lane runs the fast uninstrumented suite; the review lane runs the instrumented one and
spends the remaining cores on cheap legs.

For the same reason the runner **refuses to measure a busy box**. `prepare` measures IDLE
CPU directly — a one-second delta off `/proc/stat` — and exits `2`, naming the top consumers,
unless at least `workers + 1` cores are actually free. `--force-load` overrides it and says
out loud that the numbers are not comparable.

It deliberately does **not** gate on `/proc/loadavg`. The 1-minute average decays over
minutes, so it reports history rather than capacity: measured here, a push lane finished at
load 4.19 and the review lane seven seconds later was refused against a budget of 3 on a box
that was by then idle. Loadavg is still printed, as context.

### The invariant has a NAME, and this is why

```
spare = need - NWORK        # headroom for tmux servers, sshd, the coverage writers
```

The workers consume `NWORK` of the idle cores the guard demanded, so that subtraction is the
whole of the headroom. This was gotten wrong once, in a commit message written to explain a
correction: it claimed `need = NWORK + 1` "leaves three", which is `cores - need` — the number
of cores allowed to be BUSY with other work. A different quantity that happens to sound
reassuring. At that threshold the harness had ONE spare core.

An unnamed invariant gets re-derived by whoever touches it next, and a plausible wrong number
survives review precisely because it sounds like the right one. Hence the name.

**`GATE_SPARE_CORES = 2` is a ruling, not a default** (architect, 2026-08-27). It is chosen
deliberately rather than inherited from the research report's budget of 4, and the reasoning is
worth keeping because it generalises:

* spare 2 makes `need = 14`, which **refuses the exact measured incident** — 13/16 idle admitted
  a bad run at the old threshold. The guard now fails the case it actually failed.
* spare 4 makes `need = 16` at `-n 12`: a fully-idle bar this shared box practically never
  meets. **A nightly that never runs protects nothing.**
* Buy more spare only if another at-threshold red appears WITH the new guard. That would be
  data, and the ~15-20 s of dropping `NWORK` to 10 would then be cheap.

## The four ways a green gate measures nothing (now six — see below)

All four exit 0. Three were found by the research agent running the gate on host-b2 and
noticing that a green run was measuring almost nothing; the fourth was found building this
runner. `scripts/cov_canary.py` catches only the first. Every one is now a preflight probe
or an assertion in the `coverage` leg, because **a gate that exits 0 while measuring nothing
is the X-07 lesson in a different costume**.

**1. `python3` on the runner is not the runner's Python.** `bin/cct` starts
`#!/usr/bin/env python3`, and `sitecustomize.py` swallows the failure by design:

```python
if os.environ.get("COVERAGE_PROCESS_START"):
    try:
        import coverage
        coverage.process_startup()
    except ImportError:
        pass                      # <-- silent
```

If the tooling is somewhere the shebang cannot reach, every cct subprocess starts
uninstrumented. The tell is the data-file count: **5 versus 1124**, and the run exits 0
either way. → `export PATH="$LIBS/bin:$PATH"`, and assert the peak `.coverage.*` count.

**2. xdist workers do not load `sitecustomize.py`.** execnet spawns them from the pytest
master's environment; `conftest.base_env` cannot reach them. Without `PYTHONPATH` all
coverage attributable to test code running in-process is lost — **92 %**, and unstable: a
repeat run of the same commit said 95 %. → `export PYTHONPATH="$LIBS:$legdir"`.

**3. A venv runner silently loses coverage a system-python runner keeps.**
`test_ux_n1.py::test_n1_missing_tmux_fails_cleanly` builds a deliberately minimal PATH with
`python3` symlinked to `sys.executable`. Under a venv, PEP 405 resolves `pyvenv.cfg` beside
the **symlink**, not the target, so the child cannot import coverage and `cct/tmuxctl.py:46`
stops being recorded. **The test still passes.** Only the total moves, 100 % → 99 %, with
nothing anywhere saying why. → install with `pip install --target`, **never a venv**, and put
that directory on `PYTHONPATH` so a bare symlinked `python3` still finds coverage.

**4. The pytest plugin set was ambient.** Measured on the dev box: **10 plugins autoloaded**
from the shared user site, **7 declared nowhere** in `pyproject [dev]` — `pytest-rerunfailures`
(which RETRIES a failing test), `pytest-timeout`, `pytest-asyncio`, `anyio`, `typeguard`,
`faker`, `langsmith`. A clean pinned runner loads 3. The gate was measuring a different
suite on every box. → the Makefile sets `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1` and names the
three pinned plugins; preflight asserts the Makefile still does, and reports what the box
would otherwise have pulled in.

### What the coverage leg asserts about itself

| assertion | floor | measured (host-b2, 5fa14ba, n=12) | broken shape |
|---|---:|---:|---:|
| peak `.coverage.*` data files | 500 | 1560 / 1574 | 5 |
| rows in the coverage report | 100 | 119 | — |
| `TOTAL` | exactly 100 % | 100 % | 92 % / 95 % / 99 % |
| `scripts/cov_canary.py` | rc 0 | rc 0 | passed in all three broken configs |

The floors are floors, not targets. Raise them as the suite grows; never lower one to make
a leg pass.

## The transport

The input is a **sha**, never a working tree — an rsync of a dirty tree is exactly the
crossed-commits phantom-green the reviewer playbook exists to catch. The dev box pushes the
commit into a bare mirror on the runner (`~/.cct-gate/repo.git`) as
`refs/heads/gate/<sha>`, and each leg gets its **own clone**, so no two legs share a
`.git/index`.

Two traps, both hit here:

* **A ref is not the objects.** Pushing to `refs/gate/<sha>` (outside `refs/heads/`) and
  cloning looked like it worked: `git clone` of a *local path* copies the object store
  wholesale, so the clone had the commit even though `clone` had fetched no ref and warned
  `you appear to have cloned an empty repository`. It would have kept working right up until
  a `gc` pruned what nothing pointed at. Push to `refs/heads/`, clone `--branch`.
* **ssh re-splits arguments.** `ssh host bash -s -- "$A" "$B"` joins its arguments into one
  string and the *remote* shell re-splits it: a pin list with spaces arrived as six
  arguments, and an empty `--base` vanished, shifting every later parameter into the wrong
  slot. Parameters travel as a `printf %q` preamble on stdin instead.

The pins come from `pyproject.toml [dev]` and nowhere else. The exact pin is what keeps
coverage's denominator identical across clones, so a second copy of the list in the runner
would be a second source of truth for the one thing that must not drift. The bootstrap is
keyed by a hash of that list: bump a pin and the runner reinstalls, leave it and it costs
nothing.

## Mutation testing: single arm, named test

`_scripts/mutate.py` reads `test/mutations/*.json`. Each arm is one guard, one literal
substitution, and the test ids that must go RED.

Measured: killing a guard and running only its named test costs **2.4 s**, against 386 s for
the suite — 160x. At ~157 guard sites, whole-suite-per-arm is **16.8 h** and named-test-per-arm
is **~7 min**. The named-test result is also strictly better evidence: a full-suite RED says
*something* broke, a named-test RED says *that test* pins *that guard*. Coarse reverts cannot
tell the two apart. Reproduced here on the eight BRANCH-AS arms: **8 killed, 18 s total**.

Three things the runner refuses to do quietly, because each turns a mutation pass into
theatre:

* an arm whose anchor does not match **exactly once** is a HARD ERROR, never a survivor — a
  stale anchor patches nothing, the named test stays green, and the arm reads as "this guard
  is not pinned" when the truth is "the manifest is out of date";
* `__pycache__` is cleared either side of every arm, because the suite drives cct as a
  subprocess and a stale `.pyc` serves the unmutated module;
* scoring is on the runner's **exit code**, not on parsed `FAILED` lines — a collection error
  prints no `FAILED` line at all, and a harness that counts lines reads that as 0 RED.

The gate lane mutates only arms whose anchor overlaps lines the diff touched
(`cr-filter-git`'s rule, applied by hand). `--mutations all` runs the whole matrix; the
nightly lane does. **Budget both directions per arm**: a narrowing mutation is caught by any
test that exercised the removed branch, but only a *widening* one — letting through what the
guard should reject — proves the guard is not decorative.

## Protocol: what replaced the 3x ritual

Three green full runs bound the suite's spurious-failure rate at **63 %** with 95 %
confidence. That is the exact rule of three, and it is not a meaningful bound — it rules out
only "this suite fails at random more often than not". Against a realistic 10 % flake it has
**27 % power**, and it costs two extra suite-equivalents to get it.

The same budget spent where the change is does better. Twenty runs of the tests a diff
touches bounds *those* at 14 % and detects a 10 % per-test flake with **88 %** power.
Measured: `test_spn.py` (18 spawn-heavy tests) 20x serially = 195 s, half a suite-equivalent.

| | old | new |
|---|---|---|
| dev self-gate | 3x full suite, serial, by hand | **1x** full suite + coverage + diff-scoped mutations, all via `gate.sh --lane review` |
| flake detection | the 3x ritual | **20x the diff's tests** in the gate; **20x full suite nightly** |
| a flaky test | blocks the gate, silently re-run until green | quarantined with a date and an owner, and it feeds a **ticket**, not a gate block |
| reviewer | re-runs the dev's commands | an **independent** `gate.sh --lane review` run at the reviewed sha, plus their own mutation arms |

Suite-level flake rate is a property of the suite, not of the diff, so measuring it on every
change measures the same thing repeatedly at the worst possible moment. It belongs on a
schedule. The nightly lane is the schedule; `test/quarantine.txt` is the holding pattern,
with the exit rule written in the file.

## Flake quarantine

A test that flaked in two separate gate runs within 7 days is listed in `test/quarantine.txt`
(format in its header; a `dash/tests/test_x.py` entry is a whole file).

- `make cov` runs `scripts/quarantine.py run`: the main pytest run with the listed ids
  deselected, then the listed ids alone with `--cov-append`. The reports after it read the
  combined data, so a line only a listed test reaches is covered only if that test ran it.
- A failed listed test prints `QUARANTINED FAIL <id>`, then `QUARANTINED: failed=M run=N`;
  the full output is in `.quarantine-run.log`. It is not red.
- `QUARANTINE STEP DIED` is red: bad exit code, no result line, no coverage written, a crashed
  worker, a safety guard, or a failure that names no listed test.
- `dash/tests/run_sharded.py` runs listed files too and reports them the same way.
- The nightly `flakefull` leg runs every entry 20x (`scripts/quarantine.py flake`).
- Narrow runs that call pytest directly do not read the list.

Installing the nightly cron on the runner is an ops action, not a code change — the box is
shared with render work, and the load guard will refuse a nightly that lands on top of it:

```cron
17 4 * * *  cd ~/cct-clean && _scripts/gate.sh --lane nightly >> ~/.cct-gate/nightly.log 2>&1
```

## A FIFTH WAY, and it is in the MUTATION leg (2026-09-10, SND-ATTR-FALLBACK)

**A SKIPPED TEST KILLS NO ARM.** An arm whose named test `pytest.skip`s on the runner
comes back `SURVIVED` while passing on the dev box, and the skip is invisible in the
mutation leg's output — you see a survivor and go looking for an unpinned guard that is
in fact pinned everywhere except where the verdict is taken.

Found live: `attr-08` (the ancestry walk's tty matcher) survived on host-b2 and was killed
locally. The test derived a controlling tty from the real process ancestry, and a
HEADLESS runner has none above pytest — so it skipped there. The fix was to synthesise
the chain rather than read it off the host.

The general shape: **a conditional skip converts a pin into nothing, silently, and only
on the hosts where the condition bites.** The gate runs on a box that differs from the
dev box in exactly the ways that trigger such conditions (no tty, no display, no
attached terminal), which is what makes it worth having — but it means any
`pytest.skip` guarding an environmental precondition is a candidate survivor.

Rule: **an arm's named test must not be able to skip.** If a test needs an
environmental fact, SYNTHESISE it (monkeypatch the reader) rather than detect it.
Detection is legitimate only for tests that pin no arm.

## A SIXTH WAY: AN ARM THAT NO LONGER COMPILES (2026-10-04, rollover rebase)

**A MUTANT THAT DIES OF `SyntaxError` IS REPORTED KILLED AND PROVES NOTHING.** Arms match
by verbatim string. When the line an arm anchors to is EDITED rather than moved, the stored
anchor can survive as a strict PREFIX of the new line — it still matches exactly once, so
every anchor check passes, and applying it splices the replacement in while leaving the rest
of the old line dangling. The mutant then fails to parse, every named test errors, and the
leg prints `KILLED`. The arm has stopped testing its decision and the gate says it is fine.

Found here: `chain-13` (the rejected POSITION rule) anchored on a block ending `return nxt`.
The rollover work made that line `return nxt, when` — so the anchor matched, applied, and
left `, when` behind. It had become a syntax check wearing the costume of the predicate's
strongest arm.

**THE FOUND INSTANCE ANNOUNCED ITSELF; THE CLASS DOES NOT** (reviewer, same day). `chain-13`
SyntaxErrored only because of what its replacement happened to end with. The quiet variant
parses:

    anchor `return nxt`   line grew to `return nxt, when`   replacement `return None`
    -> mutant `return None, when`  -> parses, runs, and scores a verdict on behaviour the arm
       was never written to test, with NOTHING in the output to flag it.

Same for `x = 1` against a line grown to `x = 1 + y`: the mutant `x = 2 + y` is valid and aimed
at the wrong thing. So `compile()` catches the loud variant and is blind to the quiet one, and
it was luck that the first instance found was loud.

**NO STRUCTURAL RULE REPLACES IT, MEASURED TWICE.** Line-alignment flags 17 healthy
fragment-swap arms. "A MULTI-LINE anchor must end at a line boundary" looks exact and separates
chain-13 from single-line swaps — and flags 30 of the manifest's 36 multi-line anchors. The
reason it generalises: the distinguishing fact is what USED to follow the anchor, and that is
not in the file any more.

Rule, in two parts:

1. **Each hunk stores its TRAILING CONTEXT** — the rest of the line after the anchor's last
   character, as of authoring (`after`, filled by `mutate.py --record-context` on a tree whose
   arms all kill). Checked beside the existing `count == 1`, at run time (`context_drift`) and
   at gate time (GR-03/GR-11). For an anchor already ending at a line boundary it is `""` and
   the check is free — and chain-13's was `""` and became `", when"`, so it would have been
   reported ANCHOR_STALE instead of silently re-aimed. A hunk with NO `after` is stale, not
   empty: defaulting it would let the manifest degrade back one arm at a time (gate-04).
2. **`compile()` stays as the cheap belt** — it costs nothing and catches the loud variant
   early. It is not the discriminator.

## STANDING WIDENING RULE (protocol, 2026-08-27)

**Every arm whose value is "applies to X and NOT Y" gets a WIDENING mutation in the DEV pass,
not only a removal.** A removal reports that a guard exists somewhere. Only a widening — letting
through what the guard should reject, or extending it onto ground a ruling excluded — pins the
BOUNDARY. Three instances in one week made this protocol rather than advice:

| case | the arm's value | what a removal proved | what the widening proved |
|---|---|---|---|
| AT-SEP O2 | host matching is case-SENSITIVE | that matching happens | that a case-insensitive host match is refused (`test_at_03c`) |
| LS-TABLE L1 | `_NAME_COL` is never NARROWER than 28 | nothing — it survived every existing test | that a floor below 28 breaks the grid at 80 columns |
| BRANCH-AS B1 | the guards apply to `--as` and NOT to the derived name | nothing — it survived the whole suite | that extending them onto the derived path is refused |

In two of the three, the removal survived every test that existed. A suite can be at 100 %
coverage with a scope ruling pinned by nothing, because coverage sees the line execute and has
no opinion about which inputs reach it.

**A CAP IS NOT A FIX: safety is a property of the PREDICATE, not the COUNT.** When a defect
produces N of something and the instinct is to cap N, ask two questions: if the predicate that
generates it is SOUND, is the cap needed? If it is UNSOUND, does the cap save you? When both
answers are no — as they were for capping send re-types at one — the cap measures the wrong
axis, leaves the defect, and removes the pressure to fix it by hiding the symptom. It can also
convert a rare over-delivery into a SYSTEMATIC under-delivery, which is how a lying return code
gets replaced by a differently-lying one. Applies to retry limits, rate caps, truncation guards
and max-attempt bounds alike; the re-type case is just where this fleet met it.

**Audit the manifest by running each named test ALONE.** `mutate.py` runs an arm's named
tests together with `-x`, so an arm reads KILLED the moment ONE of them fails — and a test
added later specifically to discriminate can sit inside a "killed" arm, green, saying nothing.
That is exactly how the AR-R1 half-revert hid. The standard (architect, 2026-08-27) is to
re-run each arm with its named tests run INDIVIDUALLY and treat any green named test as
suspect: either the arm is malformed, or the test list is over-broad. Measured on the full
manifest: **1 suspect of 33**, and it was an over-broad list rather than a bad arm.

**RUN EVERY HUNK ALONE — it is the default, not the diligence step.** An arm that only kills
with ALL hunks applied has not shown that each hunk matters. Measured on `rev-05`: one hunk
reddened nothing, and its removal silently downgraded a PROVEN delivery to
DELIVERED-UNCONFIRMED — inviting a resend of a message the target had demonstrably consumed —
while the other hunk acted as a BACKSTOP that made the loss invisible end to end. The combined
run cannot see that; only per-hunk can. `_scripts/mutate.py` does it automatically for every
multi-hunk arm.

Turning it on immediately found three more, and none of them were missing tests — a return-type
annotation Python does not enforce at runtime, a `ControlError` fallback site the normal path
never reaches, and an `in`/`==` tightening equivalent to its partner while that partner holds.
Those record WHY in `inert_hunks` — and the reason carries a **kind**, because the three look
identical in free text and carry different follow-ups:

| kind | means | follow-up |
|---|---|---|
| `EQUIVALENT-UNDER-CURRENT-DATA` | equal only while the data holds | record the CONDITION; re-check when the data moves |
| `COVERED-BY-ANOTHER-GATE` | tested, just not by a mutation arm | name the gate — this is coverage, not absence |
| `GENUINELY-UNOBSERVABLE` | nothing can see it alone | the only kind that should be silent |

**A fourth thing wears the third one's clothes: observable, merely UNOBSERVED.** That is how
`rev-03`'s second `_settle` site stayed unpinned — I recorded "the normal path never reaches
it", which is true and is not the same claim as "nothing can reach it". `CCT_TEST_CONTROL_DIE`
reaches it deliberately, and with the exemption reverted there the payload is SWALLOWED,
arrivals=0. Naming the kind forces the question "which is this?", and that question is what
separates them.

**A guard that spans more than one line needs a multi-HUNK arm.** This was the finding of the
AR-R1 batch, and it is a runner gap rather than a bad arm: a single-substitution arm reverting
HALF of a two-line guard leaves a state the product never had — in that case an identity return
paired with a compare that can never match — so it SURVIVES while proving nothing, and reads as
"the guard is pinned". `_scripts/mutate.py` takes a `hunks` list (one guard, several lines,
still ONE arm) and `test_gr_03` anchors EVERY hunk exactly once. It was found only because a
fixture expected to kill was actually run.

**Method note, learned the hard way.** `test_gate.py::test_gr_03` asserts every manifest anchor
matches its file exactly once, so ANY edit to anchored source reds it. An ad-hoc full-suite
mutation probe therefore reports a false KILL for a guard that is behaviourally unpinned —
measured on B1, which "died" to GR-03 while surviving all 1220 behavioural tests. Run arms
through `_scripts/mutate.py` (it runs only the named tests) or deselect GR-03 when probing by
hand. A kill you did not attribute to a NAMED behavioural test is not a kill.

## Standing fixture: a REAL resume picker in 90 seconds

The resume picker normally needs a session dormant for ~21 days, which is why AUTO-RESUME was
first built against a fixture — and that fixture described a dialog that does not exist. Two
env vars collapse the wait, so there is no excuse for testing this one against a double:

```bash
tmux -L cct-arfix new-session -d -s seed -c "$THROWAWAY" \
  "claude --session-id $SID --dangerously-skip-permissions"     # seed a transcript, then exit
sleep 70                                                        # clear the 1-minute threshold
tmux -L cct-arfix new-session -d -s pick -c "$THROWAWAY" \
  "CLAUDE_CODE_RESUME_THRESHOLD_MINUTES=1 CLAUDE_CODE_RESUME_TOKEN_THRESHOLD=1 \
   claude --resume $SID --dangerously-skip-permissions"
```

**A PRIVATE tmux server (`-L`) and a throwaway cwd, always.** The answerer sends keystrokes;
pointing it at the default server puts it one target-name typo away from a live session.
Drive cct at it with `CCT_TMUX_SOCKET=cct-arfix`.

Measured on the real picker this produces: the pane carries a stale `❯ say ok` prompt row in
the scrollback directly above the dialog — the AR1 hazard in the wild, and the reason
`_marked_option` scans bottom-up and requires the marked row to carry an option label.

## Rejected, with evidence — do not retry these

| idea | verdict | evidence |
|---|---|---|
| pin the pane shell to `/bin/sh` to cut spawn cost | **no effect** | 35.4 s → 35.7 s on a spawn-heavy 3-file subset. Hypothesis tested and thrown away. |
| `COVERAGE_CORE=sysmon` | **~2 %, and needs 3.12** | host-b2: 91.0 s → 89.3 s without the PYTHONPATH fix, 101.5 s → 91.5 s with it. Warehouse got 53 % because its tests are long-lived in-process work; ours are thousands of ~100 ms subprocesses, so interpreter startup dominates, not tracing. |
| `pytest-xdist --tx ssh=host` instead of an ssh runner | **rejected** | coverage still has to be collected and combined on the remote, so you get the hard part of a runner with none of the control; and it rsyncs a working tree where the playbook demands a fresh clone at an exact sha. |
| `mutmut` / `cosmic-ray` in the gate | **rejected, idea stolen** | both want to own the run loop and assume the test command is cheap and in-process; cct's is neither, and `mutate_only_covered_lines` interacts badly with subprocess-mediated coverage. The incremental *idea* is 40 lines in `_scripts/mutate.py`. |
| a bare `pkill -f pytest` between legs | **refused** | shared box. `pgrep` matches the reaper's own argument list, and the report lost a leg to a `pkill` pattern that did not match what was actually running. Kill by exact pid after reading `/proc/<pid>/cmdline`, prefix-scoped, and verify before the next leg. |

## Test-suite dedup (DEBLOAD), and what it actually found

Measured at `cb4ce3f`: 73 files, 1149 tests, 23114 LOC. **Zero deletable tests.** No exact
duplicates; the 4.2 % of tests that add no unique coverage are all PARAMETRIZED ARMS, whose
siblings cover their lines by construction. Deleting them keeps coverage at 100 % and still
passes a coarse mutation — both gates say "delete", and both are wrong, because an arm pins
a distinct INPUT and line coverage cannot see inputs.

`_scripts/debload.py` reproduces the candidate list and documents the two ways it lies. Use
it as a list to investigate with the mutation runner, never as a list to delete: **a
parametrized arm needs an arm-specific mutation to prove it load-bearing, because a coarse
one is answered by its siblings.**

The pass's real yield was in the product, not the tests: two of four `_DIALOG_MARKERS`
survive the entire suite (see `test/TRACEABILITY.md` §42).

## Known gaps

* **The runner is not dedicated.** host-b2 was measured "clean, no live agents, load 1.14" by the
  research agent and was found at **load 111 under three concurrent ffmpeg renders** while
  this runner was being built. The load guard turns that into a refusal instead of a
  contaminated green, but it does not get the box back.
* **The suite leaks.** host-b2 held 3745 `/tmp/cctt-sandbox-*` directories, 3658 of them older
  than the day they were found, plus `sshd` listeners still bound from `test_rmt_realcond.py`.
  Killing pytest does not take the children with it — `dummy-engine` and
  `cct _rename-when-ready` outlive it. `prepare` reaps by prefix; the leak itself is a bug
  that has not been fixed.
* **The dev box and the runner are different Pythons** (3.10.12 vs 3.12.3). Coverage's
  denominator is pinned by the tooling versions, not by the interpreter, and the two agree
  today — but nothing asserts that they must.

## Property tests (hypothesis) and the `deep` marker (WO-0, 2026-12-08)

`hypothesis==6.130.0` is a DEV-ONLY pin (`pyproject.toml` dev extra); cct stays stdlib at runtime.
The property files import it plainly and are measured by the 100 % floor like every other test
file (QA-03: no omit for them); the gate venvs on every gate host therefore MUST have the pinned wheel
installed before a property file merges. A dev venv without it fails those files loudly.

- `test/proptest_gens.py` registers two profiles and loads one by `CCT_PROP_PROFILE` (default
  `gate`): **gate** = derandomized, no example database, no deadline, 25 examples (same examples on
  every host, nothing written to disk; every past bug is a pinned `@example`); **deep** = random
  seed, 3,000 examples, for the weekly run and before a STABLE tag.
- `deep` marker: `addopts` carries `-m 'not deep'`, so nothing marked `deep` runs in any gate leg;
  run them with `-m deep` (and `CCT_PROP_PROFILE=deep`). `make deep` runs the `formal/` models and then `proptests/` at the deep profile (3,000 examples per property).
  `test/test_gate_prop.py` pins that no gate command selects `deep`.
- `_scripts/prop_replay.py <throwaway-worktree> <test file> <cct/file.py>` applies each stored
  mutation arm for that file and reports which ones the property KILLS.
- Rules for generators: never draw a range that depends on a file size, a pid or the clock
  (`FlakyStrategyDefinition`); no fixture-scoped state inside `@given` without tidying per example.
