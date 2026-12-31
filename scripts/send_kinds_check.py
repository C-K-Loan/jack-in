#!/usr/bin/env python3
"""The send-kinds check (GR-13).

The metric's send-kind allow-list must equal what the code can emit.

Run standalone or from `test_gr_13`. Exit: 0 clean, 1 problems, 2 precondition failed.

usage: PROTO-gr-send-kinds.py [<tree>]        # default "."

WHY A RULE AND NOT JUST A FIX. `_SEND_KINDS` in _scripts/bus_unconfirmed_rate.py is a list that
was correct when written -- the fourth thing of 2026-10-20 to break that way, after a hardcoded
`"kind": "send"` literal, a fixture's row ORDER, and a parent sha in verify_doc_merge.py. Fixing
the membership fixes this instance; the rule makes the next one unable to go wrong.

THE DISCRIMINATOR, and cct-rev-lastact's first formulation was WRONG. "The allow-list equals the
kinds at any status-carrying log_message site" yields {send, broadcast, inbox-drain}, because four
of the six status-carrying sites are `kind="inbox-drain"` with drain-refused/drain-delivered. That
readmits exactly the rows f7dd088 removed. CARRYING A STATUS IS NOT THE DISCRIMINATOR; CARRYING A
DELIVERY-OUTCOME STATUS IS -- one of the metric's OWN bucket keys, which closes the loop with no
new hand-maintained list.

TWO ASSERTIONS, split on their advice so the fragile half is NAMED rather than buried:
  1. The log_message sites whose status is a bucket key are exactly the two inside send().
     Pure enumeration; cannot miss one.
  2. The values `kind` can take at those sites equal the allow-list: send()'s default plus every
     override. This half needs a resolver, and a resolver can UNDER-report, which is the
     direction that silently passes.

FOUR DEFECTS THIS PROTOTYPE HAS ALREADY HAD, each found by RUNNING it:
  (a) regex enumeration missed broadcast.py:155 -- `send(cfg, _World(cfg), ...)` has a nested `)`
      that `[^)]*?` stops at. Hence ast, never regex.
  (b) keyword-only walk missed a POSITIONAL pass. `kind` is send()'s 7th positional-or-keyword
      parameter (index 6 of 12, zero keyword-only), so `send(cfg,w,t,m,high,transport,"dm")` sets
      it positionally. The index is DERIVED below, never hardcoded. (cct-rev-lastact)
  (c) ONE pass meant callers sorting before messaging.py saw kind_index=None, so a positional
      pass in such a file was silently missed. The real tree hid it because its only override is
      a KEYWORD. Hence two passes: signature first, call sites second.
  (d) a *args or **kwargs splat AT THE CALLER cannot be resolved statically. The only sound
      response is REPORT AND FAIL, never skip -- skipping under-reports. Note the earlier
      `**kwargs` guard read the CALLEE's signature while every hole lives at the CALLER.
"""

from __future__ import annotations

import ast
import glob
import re
import sys
from pathlib import Path

# EXIT CODES, DISJOINT AND NAMED. The count of problems is NEVER the exit code: `bad` is
# normalised at the end, so a two-problem tree still returns 1. That matters because the control
# set must distinguish DETECTED from COULD-NOT-EVALUATE, and `rc > 0` cannot (cct-rev-lastact).
EXIT_CLEAN = 0
EXIT_PROBLEMS = 1
EXIT_PRECONDITION = 2


def _metric_facts(script_path: str) -> tuple[set[str], set[str]]:
    """(bucket keys, allow-list) read from the metric script itself, never hardcoded."""
    script = Path(script_path).read_text(encoding="utf-8")
    buckets = set(re.findall(r'status == "([a-z-]+)"', script))
    allow = set(
        re.findall(r"_SEND_KINDS = frozenset\(\{([^}]*)\}\)", script)[0]
        .replace('"', "")
        .replace(" ", "")
        .split(",")
    )
    return buckets, allow


def _status_value(node: ast.AST, src: str) -> str:
    """The status argument resolved to a literal where possible."""
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.Name):
        lit = re.search(rf'^{re.escape(node.id)} = "([a-z-]+)"', src, re.MULTILINE)
        return lit.group(1) if lit else node.id
    return "<expr>"


def _bucketed_sites(files: list[str], buckets: set[str]) -> list[tuple[str, int, str]]:
    """ASSERTION 1: log_message sites whose status is one of the metric's bucket keys."""
    out = []
    for f in files:
        src = Path(f).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(src, filename=f)):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "log_message"):
                continue
            st = next((k.value for k in node.keywords if k.arg == "status"), None)
            if st is None:
                continue
            resolved = _status_value(st, src)
            if resolved not in buckets and not (isinstance(st, ast.Name) and st.id == "status"):
                continue
            kind = node.args[5] if len(node.args) >= 6 else None
            kname = kind.value if isinstance(kind, ast.Constant) else getattr(kind, "id", "<expr>")
            out.append((f, node.lineno, str(kname)))
    return out


def _send_signature(files: list[str]) -> tuple[str | None, int | None]:
    """send()'s `kind` default and POSITIONAL index, read before any call site (defect c)."""
    default, index = None, None
    for f in files:
        if not f.endswith("messaging.py"):
            continue
        for node in ast.walk(ast.parse(Path(f).read_text(encoding="utf-8"), filename=f)):
            if not (isinstance(node, ast.FunctionDef) and node.name == "send"):
                continue
            names = [a.arg for a in node.args.args]
            if node.args.defaults:
                for a, d in zip(names[-len(node.args.defaults) :], node.args.defaults):
                    if a == "kind" and isinstance(d, ast.Constant):
                        default = d.value
            for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults):
                if a.arg == "kind" and isinstance(d, ast.Constant):
                    default = d.value
            index = names.index("kind") if "kind" in names else None
    return default, index


def _kind_values(files: list[str], index: int | None) -> tuple[dict[str, str], list[str], bool]:
    """ASSERTION 2's raw material: (overrides, unresolvable call sites, saw any send() call)."""
    overrides: dict[str, str] = {}
    unresolvable: list[str] = []
    seen = False
    for f in files:
        for node in ast.walk(ast.parse(Path(f).read_text(encoding="utf-8"), filename=f)):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            nm = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            if nm != "send":
                continue
            seen = True
            if any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                unresolvable.append(f"{f}:{node.lineno} (splat)")
                continue
            if index is not None and len(node.args) > index:
                pos = node.args[index]
                if isinstance(pos, ast.Constant):
                    overrides[f"{f}:{node.lineno} (positional)"] = pos.value
                else:
                    unresolvable.append(f"{f}:{node.lineno} (positional non-literal)")
            for k in node.keywords:
                if k.arg != "kind":
                    continue
                if isinstance(k.value, ast.Constant):
                    overrides[f"{f}:{node.lineno}"] = k.value.value
                else:
                    unresolvable.append(f"{f}:{node.lineno} (kind= non-literal)")
    return overrides, unresolvable, seen


def check(repo: str = ".") -> int:
    """Both assertions over `repo`. 0 clean, 1 problems, 2 precondition failed."""
    buckets, allow = _metric_facts(f"{repo}/_scripts/bus_unconfirmed_rate.py")
    files = sorted(glob.glob(f"{repo}/cct/*.py"))
    bad = 0

    bucketed = _bucketed_sites(files, buckets)
    print(f"bucket keys (read from the script): {sorted(buckets)}")
    print("ASSERTION 1 -- log_message sites whose status is a bucket key:")
    for f, ln, k in sorted(bucketed):
        print(f"    {f}:{ln}  kind={k}")
    if len(bucketed) != 2 or not all(f.endswith("messaging.py") for f, _, _ in bucketed):
        bad += 1
        print("    !! expected exactly 2 sites, both in messaging.py")

    default, index = _send_signature(files)
    if default is None:
        print("    !! send()'s `kind` default not found: the rule cannot run")
        return EXIT_PRECONDITION
    overrides, unresolvable, seen = _kind_values(files, index)
    if not seen:
        print("\n    !! PRECONDITION FAILED: the walk found no send() call anywhere under cct/")
        print("       nothing was enumerated, so neither assertion means anything")
        return EXIT_PRECONDITION

    derived = {default} | set(overrides.values())
    print(f"\nASSERTION 2 -- default={default!r}  kind is positional index {index}")
    print(f"    overrides: {overrides or 'none'}")
    print(f"    derived={sorted(derived)}  allow-list={sorted(allow)}")
    if derived != allow:
        bad += 1
        print(f"    !! missing from allow-list: {sorted(derived - allow) or 'none'}")
        print(f"    !! in allow-list but unreachable: {sorted(allow - derived) or 'none'}")
    if unresolvable:
        bad += 1
        print(f"    !! send() calls not statically resolvable: {unresolvable}")
        print("       enumeration NOT complete -- reported and failed, never skipped")
    else:
        print("    all send() calls statically resolvable -> enumeration complete by construction")

    print(f"\nVERDICT: {'CLEAN' if not bad else str(bad) + ' PROBLEM(S)'}")
    return EXIT_PROBLEMS if bad else EXIT_CLEAN


def main() -> int:
    """CLI entry: `send_kinds_check.py [<tree>]`."""
    return check(sys.argv[1] if len(sys.argv) > 1 else ".")


if __name__ == "__main__":
    sys.exit(main())
