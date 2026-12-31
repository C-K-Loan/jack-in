#!/usr/bin/env python3
"""CWM (d): prove on the REAL claude that a repointed cwd still revives the same conversation.

usage: _scripts/real_engine_revive.py [--keep]

WHY THIS EXISTS AS A SCRIPT AND NOT A TEST. The claim the whole migration rests on is that a
stored cwd is a record and not an address: `cct`'s resume argv is `claude --resume <uuid>` with
no path in it, so rewriting the cwd cannot move a conversation. `transcripts.resume_cwd_for`'s
docstring says the opposite ("claude --resume must run from that dir (monolith parity)"), and if
IT were right the migration would break every session whose transcript dir encodes the old path
-- 129 of the 131 resolvable ones on this host. A dummy-engine test cannot settle that, because
the dummy is the thing that would have to be wrong. Only the real binary can, and a real binary
spends model turns, so this is opt-in and lives outside the suite: `_scripts/` is linted but is
not in the coverage source list, so the gate neither runs it nor loses its 100% floor over it.

WHAT IT DOES, in a sandbox root that mirrors the reorg exactly (a real `<root>/<org>/<project>`
plus the compat symlink `<root>/<project>` beside it):

  1. spawn a real claude session with its cwd set to the SYMLINK spelling
  2. make it write a marker, and record the transcript file, its sessionId and its line count
  3. `cct migrate-cwds --apply`, which repoints the record at the realpath
  4. revive from the new cwd and make it write a second marker
  5. assert ONE transcript, ONE sessionId, the first marker still in it, more lines than before,
     and NO second project directory for the realpath's encoding

It never touches the real `~/Agent` (its root is a mkdtemp) and never the real cct store (its
own CCT_DIR and tmux socket). It does create ONE project directory under the real
`~/.claude/projects` for its temp path, because that is where the real engine writes and the
point is to use the real engine; the path is printed at the end so it can be swept, and --keep
leaves the sandbox in place for inspection.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cct import mapping as mapping_mod  # noqa: E402
from cct.config import Config  # noqa: E402
from cct.transcripts import encode  # noqa: E402

ORG, PROJECT = "cct", "cwm-probe"
MARK1 = "CWM-PROBE-ONE"
MARK2 = "CWM-PROBE-TWO"
TIMEOUT = 240.0


def _run(env: dict[str, str], *argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """One cct invocation against the sandbox store."""
    r = subprocess.run(
        [os.path.join(ROOT, "bin", "cct"), *argv],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"  $ cct {' '.join(argv)}  -> rc={r.returncode}")
    for line in (r.stdout + r.stderr).splitlines():
        print(f"      {line}")
    if check and r.returncode != 0:
        raise SystemExit(f"FAILED: cct {' '.join(argv)} exited {r.returncode}")
    return r


def _transcripts(projects: str, enc: str) -> list[str]:
    d = os.path.join(projects, enc)
    if not os.path.isdir(d):
        return []
    return sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".jsonl"))


def _read(path: str) -> str:
    """The whole transcript as text (these are the probe's own, so bounded)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _sids(body: str) -> set[str]:
    """Every sessionId in the transcript: more than one means a fresh conversation started.

    Records WITHOUT the field are dropped rather than counted as a None id -- the resume appends
    some (a summary row among them), and counting them made a transcript with one conversation
    in it read as two.
    """
    out = set()
    for ln in body.splitlines():
        if not ln.strip().startswith("{"):
            continue
        sid = json.loads(ln).get("sessionId")
        if isinstance(sid, str) and sid:
            out.add(sid)
    return out


def _await_mark(path: str, mark: str) -> int:
    """Wait until `mark` is in the transcript; return its line count. Raises on timeout."""
    deadline = time.time() + TIMEOUT
    while time.time() < deadline:
        if os.path.exists(path) and mark in (body := _read(path)):
            return len(body.splitlines())
        time.sleep(2.0)
    raise SystemExit(f"FAILED: {mark} never reached {path} within {TIMEOUT:.0f}s")


def _send(env: dict[str, str], name: str, body: str, tmp: str) -> None:
    """A payload through cct's own send path, from a FILE (a body built inline gets eaten)."""
    bf = os.path.join(tmp, "payload.txt")
    with open(bf, "w", encoding="utf-8") as fh:
        fh.write(body)
    _run(env, "send", "--file", bf, name)


def _first_turn(
    env: dict[str, str], name: str, base: str, link: str, real: str
) -> tuple[str, int, set[str]]:
    """Spawn a real session at the SYMLINK spelling and make it speak. (transcript, lines, sids)."""
    _run(env, name, "--new", "--cwd", link, "--detach")
    _send(env, name, f"Reply with exactly this text and nothing else: {MARK1}", base)
    projects = os.path.expanduser("~/.claude/projects")
    enc_link, enc_real = encode(link), encode(real)
    jf = ""
    deadline = time.time() + TIMEOUT
    while time.time() < deadline and not jf:
        found = _transcripts(projects, enc_link) + _transcripts(projects, enc_real)
        if found:
            jf = found[0]
        else:
            time.sleep(2.0)
    if not jf:
        raise SystemExit(f"FAILED: no transcript under {enc_link} or {enc_real}")
    lines = _await_mark(jf, MARK1)
    return jf, lines, _sids(_read(jf))


def main() -> int:
    """Run the probe; print a verdict table. Non-zero on any failed assertion."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="leave the sandbox root in place")
    args = ap.parse_args()

    base = tempfile.mkdtemp(prefix="cwm-probe-")
    root = os.path.join(base, "agent")
    real = os.path.join(root, ORG, PROJECT)
    link = os.path.join(root, PROJECT)
    os.makedirs(real)
    os.symlink(os.path.join(ORG, PROJECT), link)
    env = {
        "CCT_ROOT": root,
        "CCT_DIR": os.path.join(base, "cct"),
        "CCT_TMUX_SOCKET": f"cwm-probe-{os.getpid()}",
    }
    projects = os.path.expanduser("~/.claude/projects")
    name = f"cwm-probe-{os.getpid()}"
    print(f"sandbox root : {root}\nreal project : {real}\ncompat link  : {link}\n")

    verdicts: list[tuple[str, bool, str]] = []
    left: list[str] = []
    try:
        # 1-2. a real claude session whose recorded cwd is the SYMLINK spelling
        jf, lines_before, sids_before = _first_turn(env, name, base, link, real)
        enc_link, enc_real = encode(link), encode(real)
        print(f"\ntranscript   : {jf}\nlines        : {lines_before}\nsessionIds   : {sids_before}")

        # 3. the migration repoints the record at the realpath
        _run(env, "migrate-cwds", "--apply")
        # through the package's own dual-read: the authoritative value lives in the v2 record
        # and only its MIRROR is the legacy sessions/<name>.json, so reading that file directly
        # would be reading the copy and not the record.
        rec = mapping_mod.load_listing(Config.from_env({**os.environ, **env}), name) or {}
        verdicts.append(
            ("the record now holds the realpath", rec.get("cwd") == real, str(rec.get("cwd")))
        )

        # 4. revive from the NEW cwd and make it speak again
        _run(env, "kill", name, check=False)
        time.sleep(2.0)
        _run(env, name, "--detach")
        _send(env, name, f"Reply with exactly this text and nothing else: {MARK2}", base)
        lines_after = _await_mark(jf, MARK2)

        # 5. the assertions that matter
        body = _read(jf)
        sids_after = _sids(body)
        after_dirs = [d for d in (enc_link, enc_real) if os.path.isdir(os.path.join(projects, d))]
        left = after_dirs
        verdicts += [
            (
                "the engine keyed its transcript on the REALPATH",
                os.path.basename(os.path.dirname(jf)) == enc_real,
                os.path.basename(os.path.dirname(jf)),
            ),
            (
                "the SAME transcript grew",
                lines_after > lines_before,
                f"{lines_before} -> {lines_after}",
            ),
            ("the first turn is still in it", MARK1 in body, "a fresh start would not have it"),
            ("the second turn landed too", MARK2 in body, ""),
            ("one sessionId, unchanged", sids_after == sids_before, f"{sids_after}"),
            ("no second project dir", len(after_dirs) == 1, f"{after_dirs}"),
        ]
    finally:
        _run(env, "kill", name, check=False)
        subprocess.run(["tmux", "-L", env["CCT_TMUX_SOCKET"], "kill-server"], check=False)
        if args.keep:
            print(f"\nsandbox kept at {base}")
        else:
            shutil.rmtree(base, ignore_errors=True)

    print("\n--- verdict " + "-" * 50)
    bad = 0
    for what, ok, detail in verdicts:
        bad += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  {what:34s} {detail}")
    print(f"\nproject dirs left under ~/.claude/projects: {left or '(none)'}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
