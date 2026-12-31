#!/usr/bin/env python3
"""Single-arm mutation runner: break ONE guard, run ONLY the test(s) that name it.

Measured on host-b2 at 229aab2 (docs/RESEARCH-TESTINFRA.md §5.1): killing a guard and running
its named test costs 2.4 s against 386 s for the whole suite — 160x. At ~157 guard sites the
whole-suite method is 16.8 h and the named-test method is ~7 min, and the named-test result is
STRICTLY better evidence: a full-suite RED says something broke, a named-test RED says THAT
test pins THAT guard. Coarse reverts cannot tell the two apart.

Three things this runner refuses to do quietly, because each one turns a mutation pass into
theatre:

* EVERY HUNK OF A MULTI-HUNK ARM must kill a named test on its own. An arm that only kills
  with ALL hunks applied has not shown that each one matters: measured on `rev-05`, one hunk
  reddened nothing and its removal silently downgraded a PROVEN delivery to unconfirmed —
  inviting a resend of a message the target had consumed — while the other hunk acted as a
  BACKSTOP that hid it end to end. A hunk that genuinely cannot be observed alone (a type
  annotation, a rarely-reached fallback site, a tightening equivalent to its partner) records
  WHY in `inert_hunks`, so the fact is reviewed rather than silent.
* An arm whose `old` text is not found EXACTLY ONCE is a HARD ERROR, never a survivor. A stale
  anchor patches nothing, the named test stays green, and the arm reads as "the guard is not
  pinned" — sending a reviewer to fix a test that was fine.
* `__pycache__` is cleared either side of every arm. The suite drives cct as a SUBPROCESS; a
  stale .pyc serves the unmutated module and the arm scores GREEN for a reason that has
  nothing to do with the test.
* Scoring is on the runner's EXIT CODE, not on parsed FAILED lines. A collection error or a
  killed run prints no FAILED line, and a harness that counts lines reads that as 0 RED —
  inverted. rc outside (0, 1) is UNSCORED and fails the leg. The parsed counts ARE consulted,
  but only to CORROBORATE rc 1 and to refuse when they disagree with it — never to promote a
  code to a verdict. See `objections` and `unscorable_run`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MANIFEST = os.path.join(REPO, "test", "mutations")
# THE THREE KINDS OF "this hunk kills nothing", because they carry DIFFERENT follow-ups and
# look identical in a free-text field. A missing pin wearing GENUINELY-UNOBSERVABLE's clothes
# is exactly how rev-03's silently-lost-message half stayed unpinned: observable, merely
# unobserved. Naming the kind forces the question "which is this?", and that question is what
# separates them.
_INERT_KINDS = {
    "EQUIVALENT-UNDER-CURRENT-DATA",  # record the CONDITION; re-check when the data moves
    "COVERED-BY-ANOTHER-GATE",  # name the gate — this is coverage, not absence
    "GENUINELY-UNOBSERVABLE",  # the only kind that should ever be silent
}

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def load_arms() -> list[dict[str, Any]]:
    """Every arm in the manifest, id-sorted so a run is reproducible."""
    arms = []
    for name in sorted(os.listdir(MANIFEST)):
        if name.endswith(".json"):
            with open(os.path.join(MANIFEST, name), encoding="utf-8") as fh:
                arms.append(json.load(fh))
    return arms


def changed_lines(base: str, head: str) -> dict[str, set[int]]:
    """Post-image line numbers touched by base..head, per file (the cr-filter-git rule)."""
    out = subprocess.run(
        ["git", "-C", REPO, "diff", "--unified=0", f"{base}..{head}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        raise SystemExit(f"mutate: git diff {base}..{head} failed: {out.stderr.strip()}")
    touched: dict[str, set[int]] = {}
    path = ""
    for line in out.stdout.splitlines():
        if line.startswith("+++ b/"):
            path = line[6:]
            touched.setdefault(path, set())
        elif line.startswith("@@") and path:
            m = HUNK.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2) or 1)
                touched[path].update(range(start, start + count))
    return touched


# A SELECTION OF ZERO IS NOT A PASS, and it must not share an exit code with one. 4 rather
# than 1 so "nothing measured" is still distinguishable from "an arm survived", which is a
# different failure needing a different response.
EXIT_NOTHING_MEASURED = 4


def arm_hunks(arm: dict[str, Any]) -> list[dict[str, Any]]:
    """An arm's hunks, single-hunk arms included.

    A single-hunk arm keeps ``old``/``new``/``after`` at the top level, so the synthetic hunk
    must carry ``after`` ACROSS — and must leave it ABSENT when the arm has none, or a missing
    field would read as an empty trailing context and pass the drift check it exists to fail.
    """
    if arm.get("hunks"):
        return list(arm["hunks"])
    h: dict[str, Any] = {"old": arm["old"], "new": arm["new"]}
    if "after" in arm:
        h["after"] = arm["after"]
    return [h]


def trailing_context(src: str, old: str) -> str:
    """The rest of the LINE after the anchor's last character, as the file has it NOW.

    THE FIELD IS THE PRICE, and the reviewer measured why there is no cheaper option
    (2026-10-04). An anchor can survive an edit to its own line as a strict PREFIX: it still
    matches exactly once, so `count == 1` passes, and applying it splices the replacement in
    while leaving the rest of the old line behind. `chain-13` did this and happened to produce
    a SyntaxError, which is the LOUD variant. The quiet variant parses:

        anchor "return nxt"   line grew to "return nxt, when"   replacement "return None"
        -> mutant "return None, when"   -> parses, runs, scores a verdict on behaviour the
           arm was never written to test, with nothing to flag it.

    No purely STRUCTURAL rule separates the two, because the distinguishing fact is what USED
    to follow the anchor and that is no longer in the file: "a multi-line anchor must end at a
    line boundary" looked exact and flags 30 of the manifest's 36 multi-line anchors, which is
    the same false-positive wall as line-alignment. So the authoring-time remainder is stored
    and compared. For an anchor that already ends at a line boundary it is "" and the check
    costs nothing — and chain-13's was "" and became ", when", so it would have been reported
    STALE instead of silently re-aimed.
    """
    at = src.index(old) + len(old)
    nl = src.find("\n", at)
    return src[at:] if nl == -1 else src[at:nl]


def context_drift(src: str, hunks: list[dict[str, Any]]) -> str:
    """Empty string if every hunk's trailing context still matches, else the drift."""
    for i, h in enumerate(hunks):
        if "after" not in h:
            return f"hunk {i} has no `after` field (run mutate.py --record-context)"
        actual = trailing_context(src, h["old"])
        if actual != h["after"]:
            return f"hunk {i} trailing context changed: stored {h['after']!r}, file has {actual!r}"
    return ""


def arm_span(src: str, old: str) -> tuple[int, int]:
    """1-indexed [first, last] line numbers the arm's anchor covers."""
    first = src.count("\n", 0, src.index(old)) + 1
    return first, first + old.rstrip("\n").count("\n")


def clear_pycache() -> None:
    """A stale .pyc serves the UNMUTATED module to the cct subprocesses — a false GREEN."""
    for top in ("cct", "test", "scripts"):
        for root, dirs, _files in os.walk(os.path.join(REPO, top)):
            for d in list(dirs):
                if d == "__pycache__":
                    shutil.rmtree(os.path.join(root, d), ignore_errors=True)
                    dirs.remove(d)


def run_tests(tests: list[str], workers: int) -> tuple[int, int, int, float]:
    """(rc, failed-count, error-count, wall) for a pytest run over exactly `tests`."""
    env = dict(os.environ)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    # A KILLED ARM IS A NON-ZERO EXIT, so without this the harness's keep-on-failure retention
    # retains the sandbox of every SUCCESSFUL kill -- i.e. it exempts mutate, which is the volume
    # driver the retention was written for (cct-rev-lastact measured 21 survivors against exactly
    # 21 killed arms, one-to-one). Here a failure is the EXPECTED, CORRECT outcome and needs no
    # post-mortem, so say so rather than letting the exit code imply otherwise.
    env["CCT_SANDBOX_EXPECT_FAILURE"] = "1"
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "xdist.plugin",
        "-p",
        "xdist.looponfail",
        "-p",
        "pytest_cov.plugin",
        "-q",
        "--no-header",
    ]
    # `-x` ONLY WHEN SERIAL, and this combination made the whole tool unable to score anything.
    # Measured, repo-independent, one failing test in a temp dir (cct-rev-lastact, reproduced):
    #     serial      -x        rc=1
    #     xdist -n 4  -x        rc=2     <-- xdist turns -x from FAILED into INTERRUPTED
    #     xdist -n 4  no -x     rc=1
    # Scoring is on the EXIT CODE (see the module docstring, and that is the right choice), and
    # rc outside (0, 1) is UNSCORED. So with `--workers` EVERY KILLED ARM REPORTED UNSCORED: a
    # reviewer's leg printed "12 arm(s) NOT killed -- the guard is unpinned or the manifest is
    # stale" while all 12 mutants had in fact FAILED their tests (failed=1..4 each). A documented
    # flag that silently inverts the tool's verdict, and it fails in the ALARMING direction.
    #
    # FIXED BY REMOVING THE AMBIGUITY, NOT BY INTERPRETING IT. Mapping rc 2 + failed>0 to KILLED
    # would read a code that means two things; refusing the combination would delete a documented
    # flag. Dropping `-x` under xdist costs nothing measurable -- an arm names 1 to 4 tests, so
    # early exit was never where the time went -- and leaves rc unambiguous on both paths.
    if workers:
        cmd += ["-n", str(workers)]
    else:
        cmd.append("-x")
    started = time.time()
    proc = subprocess.run(
        cmd + tests, cwd=REPO, env=env, capture_output=True, text=True, check=False
    )
    failed, errored = objections(proc.stdout)
    if proc.returncode == 2 and failed + errored:
        # Unreachable via the invocation above; kept because the LAST time this happened the
        # symptom was "every arm unscored" with no hint as to why, which cost a reviewer a whole
        # leg. An rc that cannot be scored should say what it suspects.
        print(
            f"  mutate: rc 2 with {failed + errored} objection line(s) -- pytest reported "
            f"INTERRUPTED rather "
            f"than FAILED. If `-x` is being combined with xdist again, that is the cause; the "
            f"arm is almost certainly KILLED and is being reported UNSCORED.",
            file=sys.stderr,
        )
    return proc.returncode, failed, errored, time.time() - started


def _apply_and_run(
    target: str,
    original: str,
    hunks: list[dict[str, Any]],
    arm: dict[str, Any],
    workers: int,
) -> tuple[int, int, int, float]:
    """Apply `hunks` to `original`, run the arm's named tests, leave the file mutated.

    The caller's `finally` restores it — this never restores, so a per-hunk pass can run
    several configurations without re-reading the file between them.
    """
    mutated = original
    for h in hunks:
        mutated = mutated.replace(h["old"], h["new"], 1)
    with open(target, "w", encoding="utf-8") as fh:
        fh.write(mutated)
    clear_pycache()
    return run_tests(arm["tests"], workers)


def objections(stdout: str) -> tuple[int, int]:
    """(failed, errored) from pytest's short summary. PYTEST OBJECTS THROUGH TWO CHANNELS.

    A test that fails prints `FAILED <nodeid>`; a test whose SETUP or fixture raises prints
    `ERROR <nodeid>` and no FAILED line at all. Both mean a named test objected to the mutant,
    and counting only the first makes an arm caught by a fixture error look like a run in which
    nothing objected. Measured on host-a, same argv the runner builds, at the repo's effective
    verbosity (the argv's own `-q` plus pyproject's `addopts = "-q"`, i.e. `-qq`):

        ordinary failing assert     rc=1  FAILED=1  ERROR=0
        mutant breaks a fixture     rc=1  FAILED=0  ERROR=1

    THE CONSEQUENCE WAS NOT SYMMETRIC WITH THE DEFECT IT CAME FROM (reviewer, post-merge on
    85d9b6f). Missing the ERROR channel cannot produce a false KILLED, only a false UNSCORED --
    but it is DETERMINISTIC, not transient: such an arm can never score at all, and the natural
    response to a permanently unscoreable arm is to weaken it or ignore it. That is what made it
    worth a fix rather than a note; the "a false UNSCORED merely costs one rerun" argument
    assumes the misreading goes away on a rerun, and this one does not.

    Both line kinds are matched at LINE START because that is where pytest's summary puts them,
    and a mid-line "ERROR" in a traceback or a test's own output is not a summary row.
    """
    failed = len(re.findall(r"^FAILED ", stdout, re.MULTILINE))
    errored = len(re.findall(r"^ERROR ", stdout, re.MULTILINE))
    return failed, errored


def unscorable_run(rc: int, objected: int) -> tuple[str, str] | None:
    """(verdict, detail) when a completed run is not evidence either way, else None.

    SCORING STAYS ON THE EXIT CODE. This decides only which codes are not scoreable at all, and
    it exists as ONE function because the whole-arm pass and the per-hunk pass both need the
    answer and had drifted apart: the whole-arm path refused `rc not in (0, 1)` while the
    per-hunk path asked `hrc == 0` and credited EVERYTHING else, so an interrupted per-hunk run
    was read as "this hunk earns its place". Two sites asking one question separately is the
    shape this repo has already been bitten by (cwm-28: four refusal sites, two of them reading
    the rule the comment said all of them read).

    RC 1 WITH ZERO `FAILED` LINES IS A CRASH BANKING AS A KILL (reviewer G3). pytest's rc 1 means
    "collected and ran, some failed", so the code alone was taken as the verdict and `failed` was
    never consulted. But a fault in a SESSION-SCOPED HOOK exits 1 while every test passed:
    measured on this repo's own conftest before #163, where `pytest_sessionfinish` raised
    FileNotFoundError and the run reported `62 passed`, rc 1, ZERO FAILED lines. Every arm scored
    in such a tree banked KILLED without one test having objected to the mutant -- a guard
    certified by an exit code that no test produced.

    THE ASYMMETRY WITH THE `-x` FIX IN `run_tests` IS DELIBERATE, since that one refuses to read a
    code that means two things. Consulting `failed` to REFUSE is not the same act as consulting it
    to PROMOTE: this can only downgrade to UNSCORED, which asks for a rerun, whereas mapping
    rc 2 + failed>0 up to KILLED would manufacture a verdict out of INTERRUPTED. The consequences
    are asymmetric too -- a false KILLED certifies a guard nobody tested and is silent forever, a
    false UNSCORED is noisy and costs one rerun. The ambiguity in rc 1 is pytest's and cannot be
    removed from here, so it is refused rather than interpreted.
    """
    if rc not in (0, 1):
        # Not a survivor and not a kill: the runner itself did not complete.
        return (
            "UNSCORED",
            f"rc {rc} is neither a pass nor a test failure, so the run did not complete. "
            f"Under xdist, rc 2 means INTERRUPTED.",
        )
    if rc == 1 and objected == 0:
        return (
            "UNSCORED",
            "rc 1 with no objection lines: the run exited non-zero without any test failing or "
            "erroring, which is a harness or hook fault and not a detected mutant. Scoring it "
            "KILLED would certify this guard on an exit code no test produced.",
        )
    return None


def score_arm(arm: dict[str, Any], workers: int, full_suite: bool) -> dict[str, Any]:
    """Apply ONE arm, run its named tests, restore. Returns the verdict record."""
    target = os.path.join(REPO, arm["file"])
    with open(target, encoding="utf-8") as fh:
        original = fh.read()
    # An arm may carry HUNKS: one guard whose implementation spans several lines is still
    # ONE arm, and reverting half of it produces a state the product never had. Measured on
    # AR-R1 (identity return + `in`->`==`): the half-revert could not match anything, so it
    # "survived" while proving nothing. Single old/new stays the common case.
    hunks = arm_hunks(arm)
    hits = min(original.count(h["old"]) for h in hunks)
    if hits != 1 or any(original.count(h["old"]) != 1 for h in hunks):
        # HARD ERROR, never a survivor: a stale anchor patches nothing and would read as
        # "the guard is not pinned" when the truth is "the manifest is out of date".
        return {
            "id": arm["id"],
            "verdict": "ANCHOR_STALE",
            "occurrences": hits,
            "file": arm["file"],
            "detail": "manifest `old` must match EXACTLY once",
        }
    drift = context_drift(original, hunks)
    if drift:
        # The PREFIX-SURVIVAL class. The anchor still matches once, so the check above is
        # happy; what changed is the text AFTER it, which means the anchor no longer describes
        # the decision it was written for. Reported as stale rather than run, because a mutant
        # built from it scores a verdict on something nobody chose to test.
        return {
            "id": arm["id"],
            "verdict": "ANCHOR_STALE",
            "occurrences": 1,
            "file": arm["file"],
            "detail": drift,
        }
    first, last = arm_span(original, hunks[0]["old"])
    try:
        rc, failed, errored, wall = _apply_and_run(target, original, hunks, arm, workers)
        rec: dict[str, Any] = {
            "id": arm["id"],
            "kind": arm.get("kind", ""),
            "file": arm["file"],
            "lines": [first, last],
            "rc": rc,
            # BOTH CHANNELS ARE RECORDED SEPARATELY and `failed` keeps its old meaning, so no
            # existing reader is silently redefined. `objected` is the one the verdict uses, and
            # it is the one an audit of "KILLED without anything objecting" must read.
            "failed": failed,
            "errored": errored,
            "objected": failed + errored,
            "wall": round(wall, 2),
            "tests": len(arm["tests"]),
        }
        unscorable = unscorable_run(rc, failed + errored)
        if unscorable:
            # ONE PRODUCER FOR BOTH SCORING SITES, which is the point rather than tidiness: the
            # per-hunk pass below asks the same question, and when the two asked it separately
            # they DISAGREED -- see `unscorable_run`.
            rec["verdict"], rec["detail"] = unscorable
            return rec
        if rc != 0:
            rec["verdict"] = "KILLED"
            if len(hunks) > 1:
                # EVERY HUNK MUST EARN ITS PLACE. An arm that only kills with ALL hunks
                # applied has not shown that each one matters — measured on rev-05, where
                # one hunk reddened nothing and its removal silently downgraded a PROVEN
                # delivery to unconfirmed, inviting a resend of a consumed message. The
                # other hunk was the BACKSTOP hiding it. Combined runs cannot see this;
                # only running each hunk alone can.
                rec["hunks"] = []
                for i in range(len(hunks)):
                    hrc, hfailed, herrored, _hw = _apply_and_run(
                        target, original, [hunks[i]], arm, workers
                    )
                    rec["hunks"].append(
                        {"hunk": i, "rc": hrc, "failed": hfailed, "errored": herrored}
                    )
                    inert = (arm.get("inert_hunks") or {}).get(str(i))
                    hunk_unscorable = unscorable_run(hrc, hfailed + herrored)
                    if hunk_unscorable:
                        rec["verdict"] = hunk_unscorable[0]
                        rec["detail"] = f"hunk {i}: {hunk_unscorable[1]}"
                        return rec
                    if hrc == 0 and not inert:
                        rec["verdict"] = "HUNK_UNPINNED"
                        rec["detail"] = (
                            f"hunk {i} kills no named test. Either a pin is missing, or it is "
                            f"genuinely unobservable — in which case record WHY in "
                            f'"inert_hunks": {{"{i}": {{"kind": ..., "why": ...}}}} so the '
                            f"fact is reviewed rather than silent. kind is one of "
                            f"{sorted(_INERT_KINDS)}."
                        )
            return rec
        rec["verdict"] = "SURVIVED"
        if full_suite:
            srn, sfailed, serrored, swall = run_tests([], workers)
            rec["full_suite"] = {
                "rc": srn,
                "failed": sfailed,
                "errored": serrored,
                "objected": sfailed + serrored,
                "wall": round(swall, 2),
            }
        return rec
    finally:
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(original)
        clear_pycache()


def select_by_diff(
    arms: list[dict[str, Any]], touched: dict[str, set[int]]
) -> list[dict[str, Any]]:
    """The arms anchored on a line this diff touched (the cr-filter-git rule).

    EVERY HUNK IS CONSULTED, not a top-level `old`. A multi-hunk arm has no `old` key at all,
    so reading one raised KeyError here and took the WHOLE `--base` run down with it: the first
    multi-hunk arm added to the manifest would break the one command the dev and the reviewer
    both run on every gate. An arm is selected when ANY of its hunks is anchored on a touched
    line, because applying one hunk without the others is not a thing the runner can do.
    """
    manifest_rel = os.path.relpath(MANIFEST, REPO)
    selected = []
    for arm in arms:
        # AN ARM THIS SHA ADDS OR EDITS IS ALWAYS SELECTED, whatever its anchor lines say.
        # The line predicate below asks "did the diff touch the code this arm is aimed at",
        # which misses the arm added AWAY FROM the diff: `inb-20`'s anchor is the park log
        # site, a sha that only adds a test and a manifest never touches it, and the leg
        # reported rc 0 with everything killed while the new arm had never run. A new arm's
        # own manifest is ALWAYS in its own diff, so this closes that case completely.
        # (cct-rev-lastact proposed and priced it; measured on f7dd088 the two predicates
        # together yield inb-02, inb-17, inb-19, inb-20 with no false positives.)
        if f"{manifest_rel}/{arm['id']}.json" in touched:
            selected.append(arm)
            continue
        lines = touched.get(arm["file"])
        if not lines:
            continue
        with open(os.path.join(REPO, arm["file"]), encoding="utf-8") as fh:
            src = fh.read()
        anchors = [h["old"] for h in arm_hunks(arm)]
        if any(src.count(old) != 1 for old in anchors):
            selected.append(arm)  # let score_arm report the stale anchor loudly
            continue
        spans = [arm_span(src, old) for old in anchors]
        if any(lines & set(range(first, last + 1)) for first, last in spans):
            selected.append(arm)
    return selected


def record_context(arms: list[dict[str, Any]]) -> int:
    """Fill in every hunk's `after` from the current files. Run on a VERIFIED-GOOD baseline.

    Writing the remainder of the line as it is RIGHT NOW is only honest when the anchors are
    known to still describe their decisions — which is what a green mutation leg establishes.
    Run on a tree whose arms all kill, never to silence a stale-anchor report.
    """
    changed = 0
    for arm in arms:
        path = os.path.join(MANIFEST, arm["id"] + ".json")
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        with open(os.path.join(REPO, arm["file"]), encoding="utf-8") as fh:
            src = fh.read()
        hunks = raw.get("hunks") or [raw]
        touched = False
        for h in hunks:
            if src.count(h["old"]) != 1:
                print(f"  SKIP {arm['id']}: anchor does not resolve once — fix it first")
                touched = False
                break
            ctx = trailing_context(src, h["old"])
            if h.get("after") != ctx:
                h["after"] = ctx
                touched = True
        if touched:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, indent=2)
                fh.write("\n")
            changed += 1
            print(f"  recorded {arm['id']}")
    print(f"mutate: trailing context recorded for {changed} arm(s)")
    return 0


def main() -> int:
    """Parse the flags, select the arms, score each one, and report."""
    ap = argparse.ArgumentParser(description="single-arm mutation runner")
    ap.add_argument(
        "--base", default="", help="diff base: run only arms on lines base..HEAD touched"
    )
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--all", action="store_true", help="run every arm in the manifest")
    ap.add_argument("--workers", type=int, default=0, help="xdist workers for each arm's tests")
    ap.add_argument("--json", default="", help="write the verdict list here")
    ap.add_argument(
        "--full-suite-on-survivor",
        action="store_true",
        help="a SURVIVING arm re-runs the WHOLE suite, to see whether anything else catches it",
    )
    ap.add_argument(
        "--allow-empty",
        action="store_true",
        help=f"an empty --base selection exits 0 instead of {EXIT_NOTHING_MEASURED}; "
        "for a diff with no armed lines",
    )
    ap.add_argument(
        "--record-context",
        action="store_true",
        help="fill in each hunk's `after` (trailing context) from the CURRENT file and exit; "
        "only for arms whose anchor resolves exactly once, i.e. a verified-good baseline",
    )
    args = ap.parse_args()

    arms = load_arms()
    if args.record_context:
        return record_context(arms)
    if not args.all:
        if not args.base:
            raise SystemExit("mutate: pass --base <ref> (diff-scoped) or --all")
        arms = select_by_diff(arms, changed_lines(args.base, args.head))

    print(f"mutate: {len(arms)} arm(s) selected", flush=True)
    results = []
    for arm in arms:
        rec = score_arm(arm, args.workers, args.full_suite_on_survivor)
        results.append(rec)
        # `failed=` KEEPS ITS NAME AND POSITION because other lanes grep this line, and
        # `errored=` appears ONLY when it is non-zero: a kill caught by a setup ERROR would
        # otherwise print "KILLED ... failed=0", which reads as the alarming thing this unit
        # exists to prevent. Terse in the common case, self-explanatory in the odd one.
        errored = rec.get("errored") or 0
        print(
            f"  {rec['verdict']:12s} {rec['id']:34s} "
            f"rc={rec.get('rc', '-')} failed={rec.get('failed', '-')} "
            f"{f'errored={errored} ' if errored else ''}{rec.get('wall', '-')}s",
            flush=True,
        )
    if not results:
        # "all 0 arms killed" reads as a pass for a measurement that never happened. Saying so
        # on stdout was not enough: the EXIT CODE is what wrappers and gate logs read, and rc 0
        # here is indistinguishable from "measured and clean". It went vacuous twice in one day
        # from two different causes — a --base equal to HEAD, and an uncommitted edit shifting
        # line numbers while the changed-line set came from the committed diff — and both times
        # the leg reported success. A distinct code cannot be mistaken for proof, and
        # --allow-empty is how a caller that legitimately expects nothing (a docs-only diff)
        # says so out loud instead of leaning on a code that means something else.
        print("mutate: NOTHING MEASURED — no arm anchors on a line this diff touched")
        if args.json:
            with open(args.json, "w", encoding="utf-8") as fh:
                json.dump({"arms": [], "unkilled": 0, "measured": False}, fh, indent=2)
        return 0 if args.allow_empty else EXIT_NOTHING_MEASURED
    bad = [r for r in results if r["verdict"] != "KILLED"]
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump({"arms": results, "unkilled": len(bad)}, fh, indent=2)
    if bad:
        print(
            f"mutate: {len(bad)} arm(s) NOT killed — the guard is unpinned or the manifest is stale"
        )
        return 1
    print(f"mutate: all {len(results)} arm(s) killed by their named tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
