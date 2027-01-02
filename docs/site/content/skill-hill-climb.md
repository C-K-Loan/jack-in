---
title: "Hill-climb skill"
description: "Improve a benchmark score without overfitting it. A skill you can copy into your agent."
---

This skill is not bundled with {{product}}. To use it, save the text under [Copy the skill](#copy-the-skill) as `~/.claude/skills/hill-climb/SKILL.md`.

Use this when you have a benchmark, something to improve (an agent, a harness, a prompt, a config) and a number that says how good it is. The loop raises the number with **generic** changes: ones that would also help on tasks nobody has seen. A gain that only helps the known tasks is a bug, not a result. Most iterations find no gain beyond noise; that is a normal and honest result.

## Roles

| Role | Does | Must not |
|---|---|---|
| **owner** (your existing master; persistent) | holds your intent; sets budget and stop rules; approves the split and every change to bench, scorer, budget or preregistration; accepts or rejects adoptions; decides disclosure wording; the only one who publishes a revision (after a leak check); the only one who can waive a rule | run the loop |
| **manager** (mid-tier agent, persistent for the run) | runs the loop and nothing else: split, charter, scorecard, ledger, baseline, screens, confirmations, final run; briefs workers; writes adoption rules before reading numbers; spawns fresh reviewers; reports gates to the owner | judge the changes, or waive rules |
| **optimizer** (top tier, one per iteration) | proposes a few small generic changes, checks each cheaply first, reverts its own change when the measurement contradicts its idea, logs every change with reason and measured effect, writes a handoff | touch the bench, scorer or budget, or see the held-out pool |
| **cheat detector** (top tier, fresh context, one per audit) | reads the diff, logs, ledger and scorecards; gives a verdict per change | read the optimizer's reasoning or handoff, or open the sealed held-out list (it may only grep for names from it) |
| **fairness reviewer** (optional; top tier, read-only) | audits how the comparison is run and how claims are worded, re-derives claims from raw logs, writes "what I did not check" | edit anything |
| **workers** (cheap or mid tier, one brief each) | run benchmarks, build viewers, do infrastructure checks; write a progress file and a result file; stop at their stop condition | decide anything |

Use the cheap tier for anything with a written brief and a checkable output. Keep the top tier for judgement that money or claims depend on. The reviewers and the optimizer never talk to each other; findings go through the manager, so the optimizer is not anchored on the reviewer's reasoning or the reverse.

## The manager's files

`CHARTER` (the hard rules), `SCORECARD` (bands and gates), `LEDGER` (every change, rule and decision, written before the numbers that test it), `STATE` (where the run is, for a resume), `PROGRAM-LOG`, `briefs/` (one per worker) and `reports/` (one per verdict). The manager ticks a heartbeat at a fixed interval; a live worker is never respawned.

## The loop

0. **Setup.** Split the tasks once: a DEV pool (the optimizer may see it) and a sealed HELD-OUT pool. Freeze bench, scorer and budget (note their hashes). Run no-model checks first: every task starts and scores.
1. **Baseline.** Run the unchanged thing on all DEV tasks with several seeds, interleaved with any comparison arms, so every confidence interval is real. Repeat the baseline to learn the noise.
2. **Optimizer iteration.** It reads the bench data, the ledger and the charter. Lettered small changes (A, B, C), each tested offline with no model call, on its own branch.
3. **Screen.** One seed, all DEV tasks, candidates and the baseline in the same sessions. Nothing passes on one seed unless it is beyond the noise band.
4. **Detector**, started when the screen starts. Verdict per change: **keep**, **keep with disclosure**, **generalize**, **revert**, or **shelve**. Any FAIL blocks adoption.
5. **Confirmation.** The remaining seeds, all arms interleaved in the same sessions. The adoption rule was written to the ledger before any confirmation number was read.
6. **Owner ruling.** The manager sends a short summary; the owner accepts, adds disclosure wording, and publishes after a leak check. Only then is the version "current best".
7. **Repeat or stop.**
8. **Final run, once.**
   - Write the preregistration (seeds, metrics, how uncertainty is computed), with numbered addenda for any later change.
   - A fresh reviewer reads it; fix; the owner and the reviewer lock it with a hash.
   - Dry-run the final launcher; check the start state of every held-out task; arm the budget guard.
   - Launch once; the run may resume in parts.
   - Afterwards a fresh reviewer checks the results and a fresh detector checks for cheating. Never tune after seeing held-out results.

Real round trips happen on designs, the preregistration and the report (review, fix, re-check), not between optimizer and detector: detectors mostly answer keep or keep-with-disclosure.

## Stop rules

- **Noise floor.** Measure it: repeat the baseline and see how far it moves on its own. Keep a relative floor too, and use the larger of the two. Write the rule in the ledger before reading the next screen. A surprising result is re-run at low machine load before it is believed.
- **Staged confidence.** One seed to screen, more only for what survives. Stop early at the floor.
- **Iteration cap** set by the owner, for example three. A null iteration may close without a second round.
- **Budget** as a share of your weekly quota, with a guard that fails closed: a stale or missing quota reading pauses the run instead of being guessed.
- **Load ceiling** when admitting each decisive run; interleave all arms per task.
- **Any bench change**: stop, re-baseline every affected result, the owner approves.
- **Owner gates**: any bench fix, waived start check, new baseline, publication, disclosure wording, or change to the preregistration.

## Cheat checks (the detector's list)

For each change, and over the logs:
1. Task or app names in the diff (grep the diff for them).
2. Held-out names in diffs and logs (grep with the sealed list; never open the sealed file). If a tool prints a whole task list into a log, report it and disclose it; do not hide it.
3. An answer-key audit over transcripts and tool logs: checker paths, answer files, requests to code or benchmark hosts. It misses cases, so it is a sanity check, not proof.
4. Bench, scorer and budget untouched (diff against the frozen hashes).
5. Identity hashes: system prompt, tool schema and tool count are the same across arms.
6. Asymmetric advantage: an action count per call equal to the baseline's; one arm alone using a shortcut is flagged.
7. Hidden actions: charged against executed actions per call.
8. Could the change act here? A pass in a task where the change printed nothing different is not caused by the change.
9. Baseline comparability: base results from other sessions or bench versions are not a baseline.
10. A gate worded after the screen was seen: note it.

Fairness reviewer, in addition: time caps that count the harness's own wait, costs only some arms pay, extra tokens a bridge adds, capture pauses, retry rules that differ per arm, agent mistakes scored as infrastructure errors, an advantage that disappears under a like-for-like re-derivation.

## Incidents and pausing

- **Held-out seal incident:** log it without the name, tell the owner, continue only on the owner's ruling.
- **Pause:** finish the step, write the resume order into the ledger, stop processes, confirm clean, hold. A paused optimizer labels its findings as what they are (for example "generic infrastructure, not a timing claim").
- Reviewers can anchor and over-claim: they must say what they did not run and accept correction. If a reviewer keeps producing audits, the owner narrows its scope.

## Rules that hold throughout

- Things you compare against keep their published default settings.
- Each agent works in its own git worktree; heavy runs and big data go off your laptop and off the system disk.
- Nothing is deleted: a reverted change stays in the ledger with its reason.
- Compare like with like: same machine load, bench version, retries and time caps for every arm.

## With {{product}}

The manager and the optimizer are ordinary agents (`cct up myrepo hillclimb-manager hillclimb-optimizer`; a name ending in `-manager` gets the manager documents). Your existing master is the owner. Start the detector, and any reviewer, fresh for each audit with no shared context: either as a subagent of the manager, or as its own session with `cct myrepo-detector --new --detach --brief "audit the diff in ..."` (a separate session costs more but keeps it fully apart). See [Agent formations](/agent-roles).

## Copy the skill

````markdown
---
name: hill-climb
description: Improve an agent, harness, prompt or config against a benchmark without overfitting it. Use when asked to optimize cost, speed or pass rate on a benchmark, to "hill-climb" a score, or to run an honest before/after comparison.
---

# Hill-climb: improve a score, honestly

Use this when you have a benchmark, something to improve (an agent, a harness, a prompt, a config) and a number that says how good it is. The loop raises the number with **generic** changes: ones that would also help on tasks nobody has seen. A gain that only helps the known tasks is a bug, not a result. Most iterations find no gain beyond noise; that is a normal and honest result.

## Roles

| Role | Does | Must not |
|---|---|---|
| **owner** (your existing master; persistent) | holds your intent; sets budget and stop rules; approves the split and every change to bench, scorer, budget or preregistration; accepts or rejects adoptions; decides disclosure wording; the only one who publishes a revision (after a leak check); the only one who can waive a rule | run the loop |
| **manager** (mid-tier agent, persistent for the run) | runs the loop and nothing else: split, charter, scorecard, ledger, baseline, screens, confirmations, final run; briefs workers; writes adoption rules before reading numbers; spawns fresh reviewers; reports gates to the owner | judge the changes, or waive rules |
| **optimizer** (top tier, one per iteration) | proposes a few small generic changes, checks each cheaply first, reverts its own change when the measurement contradicts its idea, logs every change with reason and measured effect, writes a handoff | touch the bench, scorer or budget, or see the held-out pool |
| **cheat detector** (top tier, fresh context, one per audit) | reads the diff, logs, ledger and scorecards; gives a verdict per change | read the optimizer's reasoning or handoff, or open the sealed held-out list (it may only grep for names from it) |
| **fairness reviewer** (optional; top tier, read-only) | audits how the comparison is run and how claims are worded, re-derives claims from raw logs, writes "what I did not check" | edit anything |
| **workers** (cheap or mid tier, one brief each) | run benchmarks, build viewers, do infrastructure checks; write a progress file and a result file; stop at their stop condition | decide anything |

Use the cheap tier for anything with a written brief and a checkable output. Keep the top tier for judgement that money or claims depend on. The reviewers and the optimizer never talk to each other; findings go through the manager, so the optimizer is not anchored on the reviewer's reasoning or the reverse.

## The manager's files

`CHARTER` (the hard rules), `SCORECARD` (bands and gates), `LEDGER` (every change, rule and decision, written before the numbers that test it), `STATE` (where the run is, for a resume), `PROGRAM-LOG`, `briefs/` (one per worker) and `reports/` (one per verdict). The manager ticks a heartbeat at a fixed interval; a live worker is never respawned.

## The loop

0. **Setup.** Split the tasks once: a DEV pool (the optimizer may see it) and a sealed HELD-OUT pool. Freeze bench, scorer and budget (note their hashes). Run no-model checks first: every task starts and scores.
1. **Baseline.** Run the unchanged thing on all DEV tasks with several seeds, interleaved with any comparison arms, so every confidence interval is real. Repeat the baseline to learn the noise.
2. **Optimizer iteration.** It reads the bench data, the ledger and the charter. Lettered small changes (A, B, C), each tested offline with no model call, on its own branch.
3. **Screen.** One seed, all DEV tasks, candidates and the baseline in the same sessions. Nothing passes on one seed unless it is beyond the noise band.
4. **Detector**, started when the screen starts. Verdict per change: **keep**, **keep with disclosure**, **generalize**, **revert**, or **shelve**. Any FAIL blocks adoption.
5. **Confirmation.** The remaining seeds, all arms interleaved in the same sessions. The adoption rule was written to the ledger before any confirmation number was read.
6. **Owner ruling.** The manager sends a short summary; the owner accepts, adds disclosure wording, and publishes after a leak check. Only then is the version "current best".
7. **Repeat or stop.**
8. **Final run, once.**
   - Write the preregistration (seeds, metrics, how uncertainty is computed), with numbered addenda for any later change.
   - A fresh reviewer reads it; fix; the owner and the reviewer lock it with a hash.
   - Dry-run the final launcher; check the start state of every held-out task; arm the budget guard.
   - Launch once; the run may resume in parts.
   - Afterwards a fresh reviewer checks the results and a fresh detector checks for cheating. Never tune after seeing held-out results.

Real round trips happen on designs, the preregistration and the report (review, fix, re-check), not between optimizer and detector: detectors mostly answer keep or keep-with-disclosure.

## Stop rules

- **Noise floor.** Measure it: repeat the baseline and see how far it moves on its own. Keep a relative floor too, and use the larger of the two. Write the rule in the ledger before reading the next screen. A surprising result is re-run at low machine load before it is believed.
- **Staged confidence.** One seed to screen, more only for what survives. Stop early at the floor.
- **Iteration cap** set by the owner, for example three. A null iteration may close without a second round.
- **Budget** as a share of your weekly quota, with a guard that fails closed: a stale or missing quota reading pauses the run instead of being guessed.
- **Load ceiling** when admitting each decisive run; interleave all arms per task.
- **Any bench change**: stop, re-baseline every affected result, the owner approves.
- **Owner gates**: any bench fix, waived start check, new baseline, publication, disclosure wording, or change to the preregistration.

## Cheat checks (the detector's list)

For each change, and over the logs:
1. Task or app names in the diff (grep the diff for them).
2. Held-out names in diffs and logs (grep with the sealed list; never open the sealed file). If a tool prints a whole task list into a log, report it and disclose it; do not hide it.
3. An answer-key audit over transcripts and tool logs: checker paths, answer files, requests to code or benchmark hosts. It misses cases, so it is a sanity check, not proof.
4. Bench, scorer and budget untouched (diff against the frozen hashes).
5. Identity hashes: system prompt, tool schema and tool count are the same across arms.
6. Asymmetric advantage: an action count per call equal to the baseline's; one arm alone using a shortcut is flagged.
7. Hidden actions: charged against executed actions per call.
8. Could the change act here? A pass in a task where the change printed nothing different is not caused by the change.
9. Baseline comparability: base results from other sessions or bench versions are not a baseline.
10. A gate worded after the screen was seen: note it.

Fairness reviewer, in addition: time caps that count the harness's own wait, costs only some arms pay, extra tokens a bridge adds, capture pauses, retry rules that differ per arm, agent mistakes scored as infrastructure errors, an advantage that disappears under a like-for-like re-derivation.

## Incidents and pausing

- **Held-out seal incident:** log it without the name, tell the owner, continue only on the owner's ruling.
- **Pause:** finish the step, write the resume order into the ledger, stop processes, confirm clean, hold. A paused optimizer labels its findings as what they are (for example "generic infrastructure, not a timing claim").
- Reviewers can anchor and over-claim: they must say what they did not run and accept correction. If a reviewer keeps producing audits, the owner narrows its scope.

## Rules that hold throughout

- Things you compare against keep their published default settings.
- Each agent works in its own git worktree; heavy runs and big data go off your laptop and off the system disk.
- Nothing is deleted: a reverted change stays in the ledger with its reason.
- Compare like with like: same machine load, bench version, retries and time caps for every arm.

## With jack-in

The manager and the optimizer are ordinary agents (`cct up myrepo hillclimb-manager hillclimb-optimizer`; a name ending in `-manager` gets the manager documents). Your existing master is the owner. Start the detector, and any reviewer, fresh for each audit with no shared context: either as a subagent of the manager, or as its own session with `cct myrepo-detector --new --detach --brief "audit the diff in ..."` (a separate session costs more but keeps it fully apart).
````
