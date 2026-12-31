#!/usr/bin/env python3
"""gate_preflight.py — refuse to gate a sha that is not what the branch says, or a dirty tree (#58).

The RC branch moved under the architect's gate twice on 2026-11-03 (69ffbe0 -> 6077e7d ->
f1ab48d after the gate had frozen its sha), so a green verdict described a commit nobody was
about to merge. "Measure what the gate measures" becomes mechanical here: the caller names the
sha it was ASKED to gate and the ref it believes that sha is the tip of; this script refuses
when the ref no longer points there, or when the worktree it would measure has uncommitted
changes, and stamps the verdict (sha, ref, tip, clean, time) into the gate log so a later
reader can tell which commit a log line was about.

    python3 scripts/gate_preflight.py --sha <sha> [--ref <branch>] [--expect-sha <sha>]
                                      [--repo <path>] [--log <file>]

`--expect-sha` is the sha the CALLER declared the ref's tip to be (gate.sh passes $EXPECT_SHA
through): a moved-ref check against a sha DERIVED from the ref is a tautology, so the real check
compares the ref's tip to what the caller said. Unset, that check is SKIPPED, and says so.
Only TRACKED modifications make the tree dirty; untracked files are counted in a NOTE line.

Exit 0: recorded and ok. Exit 2: refused (the message names the drift). Exit 1: bad arguments or
not a git repository. Stdlib only, no network; `git` is the one tool it runs.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

__all__ = ["main", "preflight"]


def _git(repo: str, *args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)
    return r.returncode, (r.stdout if r.returncode == 0 else r.stderr).strip()


def _check_expected(repo: str, expect_sha: str, target: str) -> str:
    """'' when the caller's declared sha is the tip of `target` (or nothing was declared)."""
    if not expect_sha:
        return ""
    rc, want = _git(repo, "rev-parse", "--verify", f"{expect_sha}^{{commit}}")
    if rc != 0:
        return f"--expect-sha {expect_sha!r} does not resolve: {want}"
    rc, now = _git(repo, "rev-parse", "--verify", f"{target}^{{commit}}")
    if rc != 0 or now != want:
        return (
            f"{target!r} is at {now[:12]}, the caller declared {want[:12]} — "
            f"the ref moved since it was declared"
        )
    return ""


def _check_ref(repo: str, ref: str, full: str, facts: dict[str, str]) -> str:
    """'' when `ref` (if given) still points at the gated sha; records the tip in `facts`."""
    if not ref:
        return ""
    rc, tip = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if rc != 0:
        return f"ref {ref!r} does not resolve: {tip}"
    facts["tip"] = tip
    if tip != full:
        return (
            f"ref {ref!r} moved: it is at {tip[:12]}, the gate was asked for {full[:12]} — "
            f"re-run with the tip, or name the sha you really mean"
        )
    return ""


def preflight(
    sha: str, *, ref: str = "", repo: str = ".", expect_sha: str = ""
) -> tuple[bool, str, dict[str, str]]:
    """``(ok, reason, facts)``: the sha resolves, the ref still points at it, the tree is clean.

    `facts` is what gets stamped into the log either way.
    """
    facts: dict[str, str] = {
        "sha": sha,
        "ref": ref,
        "tip": "",
        "dirty": "",
        "head": "",
        "untracked": "",
        "expect": expect_sha or "SKIP",
    }
    rc, full = _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}")
    if rc != 0:
        return False, f"sha {sha!r} does not resolve in {repo}: {full}", facts
    facts["sha"] = full
    rc, head = _git(repo, "rev-parse", "HEAD")
    facts["head"] = head if rc == 0 else ""
    bad = _check_ref(repo, ref, full, facts)
    if bad:
        return False, bad, facts
    bad = _check_expected(repo, expect_sha, ref or facts["sha"])
    if bad:
        return False, bad, facts
    rc, status = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if rc != 0:
        return False, f"git status failed: {status}", facts
    dirty = [ln for ln in status.splitlines() if ln.strip()]
    facts["dirty"] = str(len(dirty))
    rc, others = _git(repo, "ls-files", "--others", "--exclude-standard")
    facts["untracked"] = str(
        len([ln for ln in others.splitlines() if ln.strip()]) if rc == 0 else 0
    )
    if dirty and facts["head"] == full:
        # the tree that would be measured is the sha PLUS uncommitted edits: not the sha
        return (
            False,
            f"worktree at {full[:12]} has {len(dirty)} uncommitted change(s); a gate measures "
            f"a commit, never a working tree — commit or stash first",
            facts,
        )
    return True, "", facts


def _stamp(log: str, ok: bool, reason: str, facts: dict[str, str]) -> None:
    line = (
        f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} preflight "
        f"{'OK' if ok else 'REFUSED'} sha={facts['sha']} ref={facts['ref'] or '-'} "
        f"tip={facts['tip'] or '-'} head={facts['head'] or '-'} dirty={facts['dirty'] or '-'} "
        f"untracked={facts['untracked'] or '-'} expect={facts['expect']}"
        + (f" reason={reason!r}" if reason else "")
    )
    print(line)
    if log:
        os.makedirs(os.path.dirname(os.path.abspath(log)), exist_ok=True)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def main(argv: list[str] | None = None) -> int:
    """CLI entry: 0 ok, 2 refused, 1 usage."""
    ap = argparse.ArgumentParser(description="gate preflight: sha pinned, ref unmoved, tree clean")
    ap.add_argument("--sha", required=True, help="the commit the gate was asked to measure")
    ap.add_argument("--ref", default="", help="the branch that sha is believed to be the tip of")
    ap.add_argument("--expect-sha", default="", help="the sha the caller declared the ref's tip")
    ap.add_argument("--repo", default=".", help="repository path (default: cwd)")
    ap.add_argument("--log", default="", help="append the stamp line here")
    a = ap.parse_args(argv)
    if not os.path.isdir(a.repo):
        print(f"gate_preflight: no such directory {a.repo!r}", file=sys.stderr)
        return 1
    ok, reason, facts = preflight(a.sha, ref=a.ref, repo=a.repo, expect_sha=a.expect_sha)
    _stamp(a.log, ok, reason, facts)
    if not a.expect_sha:
        print("gate_preflight: SKIP moved-ref check — no --expect-sha / EXPECT_SHA declared")
    if ok and facts["untracked"] not in ("", "0"):
        print(
            f"NOTE: {facts['untracked']} untracked path(s) in {a.repo} are NOT in this gate "
            f"— it runs {facts['sha'][:12]} as committed"
        )
    if not ok:
        print(f"gate_preflight: REFUSED — {reason}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
