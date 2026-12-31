#!/usr/bin/env python3
"""Choose the tests and bench sections a diff needs, and how risky the diff is.

    select_tests.py select [--base REF] [--head REF] [--map PATH] [--json] [--files F ...]
    select_tests.py build-map [--cov PATH] --out PATH       per-test coverage contexts -> file map
    select_tests.py due --state PATH [--every N] [--hours H] [--head REF] [--record]
    select_tests.py blame --good REF --bad REF [--failed TEST ...] [--map PATH]

`select` prints the tier (LOW / MEDIUM / HIGH), one reason per changed file, the core tests, the
dash tests and the bench sections to run, and exits 0 when the SELECTED tests are enough for a
deploy (LOW, MEDIUM) or 10 when the full gate must run first (HIGH). Usage errors exit 2. It is
advice plus an exit code for fastbatch; the maintainer can always force the full gate. `due` exits 0
when a full gate is due (every N merges or H hours) and 1 when not; `blame` ranks the merges between
a good and a bad sha by how much of the failing tests they touch.

THE SAFETY RULE: a file nothing maps to is HIGH, and so is a diff of more than MAX_FILES files, a
python file whose tests cannot be found, and any change to the gate, the deploy scripts, the send
path, the database, the daemon, the pty host, or a module most of the package imports.

Stdlib only; coverage.py is imported only by `build-map` (it is on the gate host).
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
LOW, MEDIUM, HIGH = "LOW", "MEDIUM", "HIGH"
RANK = {LOW: 0, MEDIUM: 1, HIGH: 2}
EXIT_FULL = 10
MAX_FILES = 25  # more files than this is a wide change: full gate
SHARED_IMPORTERS = 10  # a cct module imported by this many others is shared core
DASH_ALL = "all"
BLIND_MAX = (
    0.05  # more than this share of a module's function-body lines run only in subprocesses: HIGH
)
BLIND_KEY = "_blind"  # build-map's per-file share of those lines (not a source path)

# Paths whose change always needs the full gate (regexes on the repo-relative path).
HIGH_PATHS = (
    r"^cct/(messaging|ipc|outbox|netoutbox|batchrecv|remote|throttle|ptydraft|sendledger)\.py$",
    r"^cct/(pty\w*|db\w*|schema\w*|daemon\w*)\.py$",
    r"^(Makefile|pyproject\.toml|sitecustomize\.py|setup\.\w+)$",
    r"^(scripts|_scripts|libexec|bin|etc|\.github)/",
    r"(^|/)(conftest|deploy\w*|gate\w*)\.(py|sh)$",
    r"^test/(conftest|mutations/)",
    r"^contracts/",
)
# Path -> bench section ids it should trigger. exp-manager owns the ids (run as
# `hx-tetris/bench/m25/run_suite.sh --only <id,id>`, bench/history/sections.json); I own the
# regexes. 0 model calls, host-b only. Paid sections (h2h, realtui, settle_h2h) are never listed.
BENCH_SECTIONS = (
    (r"^cct/(fleetview|fvwviewer|fleetreport|humanlog|dbreports)\.py$", "fleetview fleetdashdown"),
    (
        r"^cct/(messaging|ipc|throttle|sendledger|sendasync|sendoutcome|paste|ptydraft)\.py$",
        "send burst busy sendphase integrity dialogue",
    ),
    (r"^cct/(ptyhost|ptyholder|ptyentry)\.py$", "send busy crash memclass spawnready"),
    (r"^cct/(outbox|netoutbox|outboxtimer|batchrecv)\.py$", "send queue deadlink sender integrity"),
    (r"^cct/(remote|remotels)\.py$", "send xhostprod sshmux deadlink"),
    (r"^cct/(db\w*|schema\w*)\.py$", "dbsync netsync netsync2 traffic"),
    (r"^cct/(move|relocate)\.py$", "move movefleet"),
    (r"^cct/(daemon|lifecycle|runner|engines|sandbox)\.py$", "spawnready crash cpumem"),
    (r"^cct/prompts?\w*\.py$|^cct/promptcli\.py$", "promptsize"),
    (
        r"^dash/(app|busdb|statusdb|reportdb|smallstores)\.py$",
        "traffic webui phone cpumemview netsync fleetdashdown",
    ),
    (r"^dash/(static/|index\.html)", "webui phone livereply"),
    (r"^dash/chat\.py$", "webui livereply"),
    (r"^dash/(diskwalk|procusage|cgroupusage)\.py$", "diskscan cpumemview cpumem"),
)
# Sections with a paid arm: only their 0-call part may be triggered (shown as id[--quick]).
BENCH_FLAGS = {"promptsize": "--quick"}
# Cheap global-invariant tests every python change runs (they pin properties of the WHOLE tree:
# throttle call sites, eager imports, pragmas, the CLI registry; real gate reds came from them).
ALWAYS_CORE = (
    "test/test_qa.py",
    "test/test_import_cost.py",
    "test/test_cov_unit.py",
    "test/test_gate.py",
    "test/test_commands.py",
    "test/test_cov_cli.py",
    "test/test_tru.py",
    "test/test_ptyentry.py",
)
MODULE_REF = re.compile(r"\bcct\.(\w+)|\bfrom \.(\w+)")
FROM_IMPORT = re.compile(r"\bfrom cct import ([^\n]+)")
STYLE = re.compile(r"<style\b.*?</style>", re.DOTALL)
DOC_SUFFIX = (".md", ".txt", ".rst")
ASSET_SUFFIX = (".svg", ".png", ".jpg", ".ico", ".woff", ".woff2", ".css", ".ttf")


def git(*args: str, cwd: Path | None = None) -> str:
    """Run git in the repo and return stdout ('' on failure: a missing ref reads as no content)."""
    p = subprocess.run(["git", *args], cwd=cwd or ROOT, capture_output=True, text=True, check=False)
    return p.stdout if p.returncode == 0 else ""


def changed(base: str, head: str) -> list[tuple[str, str]]:
    """[(status, path)] of the diff base...head, renames reported as the new path."""
    out = git("diff", "--name-status", "-M", f"{base}...{head}")
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        rows.append((parts[0][0], parts[-1]))
    return rows


def importers(root: Path | None = None) -> dict[str, set[str]]:
    """Cct module -> the cct modules that import it (AST, relative and absolute forms)."""
    root = root or ROOT
    mods = {p.stem for p in (root / "cct").glob("*.py")}
    out: dict[str, set[str]] = {m: set() for m in mods}
    for p in (root / "cct").glob("*.py"):
        seen: set[str] = set()
        for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if not isinstance(n, ast.ImportFrom):
                continue
            if n.level == 1 or (n.module or "").split(".")[0] == "cct":
                head = (n.module or "").split(".")
                if n.level == 0:
                    head = head[1:]
                seen.update([head[0]] if head and head[0] else [a.name for a in n.names])
        for m in (seen & mods) - {p.stem}:
            out[m].add(p.stem)
    return out


def module_tests(root: Path | None = None) -> dict[str, set[str]]:
    """Cct module -> core test files that mention it (import or `cct.<mod>` reference)."""
    root = root or ROOT
    out: dict[str, set[str]] = {}
    mods = {p.stem for p in (root / "cct").glob("*.py")}
    for t in sorted((root / "test").glob("test_*.py")):
        text = t.read_text(encoding="utf-8", errors="replace")
        named = {g for pair in MODULE_REF.findall(text) for g in pair if g}
        for imp in FROM_IMPORT.findall(text):
            named.update(re.findall(r"\w+", imp))
        for m in named & mods:
            out.setdefault(m, set()).add(f"test/{t.name}")
    return out


def load_map(path: str | None) -> dict[str, Any]:
    """The recorded coverage map {source file: [test files]}; {} when absent or unreadable."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: (v if k == BLIND_KEY else list(v)) for k, v in data.items()}


def comment_only(base: str, head: str, path: str) -> bool:
    """True iff the python file's AST (docstrings dropped) is identical at base and head."""
    try:
        return _norm(git("show", f"{base}:{path}")) == _norm(git("show", f"{head}:{path}"))
    except (SyntaxError, ValueError):
        return False


def _norm(src: str) -> str:
    """ast.dump of a module with every docstring removed ('' source -> a distinct sentinel)."""
    if not src:
        msg = "empty"
        raise ValueError(msg)
    tree = ast.parse(src)
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = n.body
            first = body[0].value if body and isinstance(body[0], ast.Expr) else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                n.body = body[1:] or [ast.Pass()]
    return ast.dump(tree)


def css_only(base: str, head: str, path: str) -> bool:
    """True iff the html file differs only inside <style> blocks (its markup/script are equal)."""
    old, new = git("show", f"{base}:{path}"), git("show", f"{head}:{path}")
    if not old or not new:
        return False
    return STYLE.sub("<style/>", old) == STYLE.sub("<style/>", new) and old != new


def dash_tests(root: Path | None = None) -> list[str]:
    """Every dash test file, as `tests/test_x.py` (the form run_sharded.py takes)."""
    root = root or ROOT
    return sorted(f"tests/{p.name}" for p in (root / "dash" / "tests").glob("test_*.py"))


def tokens(base: str, head: str, path: str) -> set[str]:
    """Identifiers, ids and classes on the CHANGED lines of a file: what a test could name."""
    out = git("diff", "-U0", f"{base}...{head}", "--", path)
    words: set[str] = set()
    for line in out.splitlines():
        if line[:1] in "+-" and line[:3] not in ("+++", "---"):
            words.update(re.findall(r"[#.]?[A-Za-z_][A-Za-z0-9_-]{4,}", line[1:]))
        elif line.startswith("@@") and (ctx := line.rsplit("@@", 1)[-1]):
            words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]{4,}", ctx))
    return {w.lstrip("#.") for w in words}


def grep_dash(words: set[str], root: Path | None = None) -> list[str]:
    """Dash tests whose text names any of the words (static selector/id/function grep)."""
    root = root or ROOT
    hit = []
    for t in dash_tests(root):
        text = (root / "dash" / t).read_text(encoding="utf-8", errors="replace")
        if any(w in text for w in words):
            hit.append(t)
    return hit


def classify(path: str, status: str, ctx: dict[str, Any]) -> tuple[str, str, set[str], set[str]]:  # noqa: PLR0911
    """(tier, reason, core tests, dash tests) for a changed file; DASH_ALL = the whole dash leg."""
    base, head, cmap = ctx["base"], ctx["head"], ctx["map"]
    if any(re.search(p, path) for p in HIGH_PATHS):
        return HIGH, "send path / db / daemon / pty / gate / deploy / tooling", set(), set()
    if re.match(r"^(test/test_\w+\.py|dash/tests/test_\w+\.py)$", path):
        if path.startswith("dash/"):
            return LOW, "test-only", set(), set() if status == "D" else {path[5:]}
        return LOW, "test-only", set() if status == "D" else {path}, set()
    if path.startswith("dash/tests/") and path.endswith(".py"):
        stem = Path(path).stem  # a shared helper (_phone.py, _port.py): the tests that import it
        return MEDIUM, "dash test helper", set(), set(grep_dash({stem}, ctx["root"])) or {DASH_ALL}
    if path.endswith(DOC_SUFFIX) or path.startswith("docs/"):
        return LOW, "docs", _named_tests(path, ctx), set()
    if path.startswith("dash/"):
        return _classify_dash(path, base, head, ctx)
    if re.match(r"^cct/\w+\.py$", path):
        return _classify_cct(path, status, ctx, cmap)
    return HIGH, "unmapped file", set(), set()


def _named_tests(path: str, ctx: dict[str, Any]) -> set[str]:
    """Core tests whose text names this file (a doc a test pins)."""
    name = os.path.basename(path)
    return {t for t, text in ctx["test_text"].items() if name in text}


def _classify_dash(
    path: str, base: str, head: str, ctx: dict[str, Any]
) -> tuple[str, str, set[str], set[str]]:
    """dash/: assets and CSS are LOW, a page or module change is MEDIUM with grep-picked tests."""
    root = ctx["root"]
    if path.endswith(ASSET_SUFFIX) or path.startswith(("dash/static/", "dash/fonts/")):
        return LOW, "static asset", set(), set(grep_dash({os.path.basename(path)}, root))
    if path.endswith(".html") and css_only(base, head, path):
        return LOW, "css-only", set(), set(grep_dash(tokens(base, head, path), root)) or {DASH_ALL}
    if re.match(r"^dash/\w+\.(html|py|js)$", path):
        hit = grep_dash(tokens(base, head, path), root)
        return MEDIUM, "dash page/module", set(), set(hit) or {DASH_ALL}
    return HIGH, "unmapped dash file", set(), set()


def _classify_cct(
    path: str, status: str, ctx: dict[str, Any], cmap: dict[str, Any]
) -> tuple[str, str, set[str], set[str]]:
    """cct/<module>.py: comment-only LOW; shared core HIGH; otherwise MEDIUM with its tests."""
    mod = Path(path).stem
    if status == "M" and comment_only(ctx["base"], ctx["head"], path):
        return LOW, "comments/docstrings only", set(ctx["by_mod"].get(mod, set())), set()
    if len(ctx["importers"].get(mod, ())) >= SHARED_IMPORTERS:
        return HIGH, f"shared core ({len(ctx['importers'][mod])} importers)", set(), set()
    # UNION, not "map else grep": a stale map entry used to REPLACE the grep, so a module whose
    # newer tests the map never saw (monitor.py: test_reaper_self, nudge, login) was measured for
    # 100% coverage by an incomplete set and every PR touching it came back RED
    # Subprocess coverage carries no test context, so the map cannot say WHICH tests run the lines
    # a `cct ...` subprocess reaches (cli.py: 44% of its function bodies). The selected set then
    # cannot be shown to reach the whole-file 100%, and every such PR came back RED at 85-94%.
    blind = cmap.get(BLIND_KEY, {}).get(path, 0)
    if blind > BLIND_MAX:
        return (
            HIGH,
            f"{blind:.0%} of its function lines run only in subprocesses the map cannot attribute",
            set(),
            set(),
        )
    tests = set(cmap.get(path, [])) | set(ctx["by_mod"].get(mod, set()))
    if not tests:
        return HIGH, "no test maps to it", set(), set()
    near: set[str] = set()
    for imp in ctx["importers"].get(mod, ()):
        near |= set(cmap.get(f"cct/{imp}.py", [])) | set(ctx["by_mod"].get(imp, set()))
    return MEDIUM, "one module, no shared core", tests | near, set()


def bench_sections(paths: list[str]) -> list[str]:
    """Bench sections the changed paths should trigger, in first-seen order, no repeats."""
    out: list[str] = []
    for p in paths:
        for pat, sections in BENCH_SECTIONS:
            if re.search(pat, p):
                out.extend(s for s in sections.split() if s not in out)
    return out


def tree_facts() -> dict[str, Any]:
    """The parts of a decision that depend only on the tree (a replay computes them once)."""
    return {
        "importers": importers(),
        "by_mod": module_tests(),
        "test_text": {
            f"test/{p.name}": p.read_text(encoding="utf-8", errors="replace")
            for p in sorted((ROOT / "test").glob("test_*.py"))
        },
    }


def select(
    base: str,
    head: str,
    files: list[tuple[str, str]],
    map_path: str | None = None,
    facts: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The decision for a diff: tier, per-file reasons, tests, bench sections, full-gate flag."""
    ctx = {"base": base, "head": head, "map": load_map(map_path), "root": ROOT}
    ctx.update(facts or tree_facts())
    tier, rows, core, dash = LOW, [], set(), set()
    for status, path in files:
        t, why, c, d = classify(path, status, ctx)
        rows.append({"file": path, "tier": t, "why": why})
        core |= c
        dash |= d
        tier = max(tier, t, key=RANK.__getitem__)
    wide = sum(1 for r in rows if r["tier"] != LOW)  # 95 svgs are one change, not 95
    if wide > MAX_FILES:
        tier = HIGH
        rows.append(
            {"file": f"({wide} files)", "tier": HIGH, "why": f"more than {MAX_FILES} files"}
        )
    if not files:
        rows.append({"file": "(empty diff)", "tier": LOW, "why": "nothing changed"})
    dash_list = [DASH_ALL] if DASH_ALL in dash else sorted(dash)
    py = [p for st, p in files if p.endswith(".py") and re.match(r"^(cct|test)/", p) and st != "D"]
    tooling = any(
        p.startswith(("_scripts/", "scripts/")) for _, p in files
    )  # test_qa guards these dirs
    if py or tooling:
        core |= {t for t in ALWAYS_CORE if (ROOT / t).exists()}
    return {
        "tier": tier,
        "full": tier == HIGH,
        "files": rows,
        "core_tests": sorted(core),
        "dash_tests": dash_list,
        "bench": bench_sections([p for _, p in files]),
        "cover": sorted(py),
        # a diff with no cct/test source (docs only) has nothing to hold at 100%: the caller must
        # skip the cct coverage step, not measure it (it would read 0% and go red)
        "cover_note": "" if py else "no cct/test .py changed: 100% coverage step skipped",
    }


def render(res: dict[str, Any]) -> str:
    """The human text of a `select` result (one reason per file)."""
    lines = [f"TIER: {res['tier']}   FULL GATE: {'yes' if res['full'] else 'no'}"]
    lines += [f"  {r['tier']:<6} {r['file']}  ({r['why']})" for r in res["files"]]
    lines.append("CORE_TESTS: " + (" ".join(res["core_tests"]) or "-"))
    lines.append("DASH_TESTS: " + (" ".join(res["dash_tests"]) or "-"))
    lines.append(
        "BENCH: "
        + (
            " ".join(f"{b}[{BENCH_FLAGS[b]}]" if b in BENCH_FLAGS else b for b in res["bench"])
            or "-"
        )
    )
    lines.append(
        "COVER (100% under the selected tests): "
        + (" ".join(res["cover"]) or f"- ({res['cover_note']})")
    )
    return "\n".join(lines)


def build_map(cov_path: str, out_path: str) -> int:
    """Turn per-test coverage contexts into {source file: [test files]}; returns the file count.

    One query per TEST FILE (a regex over its contexts' `|run` phase), not per test: a few hundred
    queries over the cct files instead of millions. Reads branch (arc) data, which the gate records.
    """
    import coverage

    data = coverage.CoverageData(basename=cov_path)
    data.read()
    sources = [f for f in data.measured_files() if os.path.relpath(f, ROOT).startswith("cct/")]
    tests = {
        m.group(1)
        for c in data.measured_contexts()
        if (m := re.match(r"(test/test_\w+\.py)::", c.replace("\\", "/")))
    }
    result: dict[str, Any] = {}
    for tf in sorted(tests):
        data.set_query_contexts([rf"^{re.escape(tf)}::.*\|run$"])
        for f in sources:
            if data.lines(f):
                result.setdefault(os.path.relpath(f, ROOT), []).append(tf)
    n = len(result)
    blind = _blind_shares(data, sources)
    if blind:
        result[BLIND_KEY] = blind
    Path(out_path).write_text(json.dumps(dict(sorted(result.items())), indent=1) + "\n")
    return n


def _body_lines(path: str) -> set[int]:
    """Line numbers inside function bodies (module-level lines run at import in every test)."""
    out: set[int] = set()
    for n in ast.walk(ast.parse(Path(path).read_text(encoding="utf-8"))):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.update(x.lineno for c in n.body for x in ast.walk(c) if hasattr(x, "lineno"))
    return out


def _blind_shares(data: Any, sources: list[str]) -> dict[str, float]:
    """{cct file: share of its covered function-body lines that no test's `run` phase hit}.

    Those lines were reached only by subprocesses (no test context), so the file map cannot name
    the tests that cover them.
    """
    out: dict[str, float] = {}
    for f in sources:
        data.set_query_contexts(None)
        covered = set(data.lines(f) or []) & _body_lines(f)
        data.set_query_contexts([r"^test/test_\w+\.py::.*\|run$"])
        seen = set(data.lines(f) or [])
        if covered and (share := len(covered - seen) / len(covered)) > 0:
            out[os.path.relpath(f, ROOT)] = round(share, 3)
    data.set_query_contexts(None)
    return dict(sorted(out.items()))


def due(state_path: str, *, every: int, hours: float, head: str, record: bool) -> tuple[bool, str]:
    """Is a full gate due? Yes after `every` merges or `hours` since the last full gate's sha."""
    try:
        state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    last, when = state.get("sha", ""), float(state.get("t", 0.0))
    merges = len(git("rev-list", "--first-parent", f"{last}..{head}").split()) if last else every
    age = (time.time() - when) / 3600.0
    answer = merges >= every or age >= hours
    why = f"{merges} merge(s) and {age:.1f}h since the last full gate (every {every} / {hours:g}h)"
    if record:
        Path(state_path).write_text(
            json.dumps({"sha": git("rev-parse", head).strip(), "t": time.time()})
        )
    return answer, why


def blame(good: str, bad: str, failed: list[str], map_path: str | None) -> list[dict[str, Any]]:
    """Rank the first-parent merges between good and bad by overlap with the failing tests."""
    cmap = load_map(map_path)
    want = {f.split("::")[0] for f in failed}
    rows = []
    for sha in reversed(git("rev-list", "--first-parent", f"{good}..{bad}").split()):
        files = git("diff", "--name-only", f"{sha}^1", sha).split()
        hit = sorted(
            want
            & (
                {f for f in files if f.startswith("test/")}
                | {t for f in files for t in cmap.get(f, [])}
            )
        )
        subject = git("log", "-1", "--format=%s", sha).strip()
        rows.append({"sha": sha[:8], "subject": subject, "overlap": hit})
    return sorted(rows, key=lambda r: -len(r["overlap"]))


def main(argv: list[str]) -> int:
    """CLI entry; see the module docstring."""
    ap = argparse.ArgumentParser(prog="select_tests")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--base", default="origin/main")
    s.add_argument("--head", default="HEAD")
    s.add_argument("--map")
    s.add_argument("--json", action="store_true")
    s.add_argument("--files", nargs="*")
    b = sub.add_parser("build-map")
    b.add_argument("--cov", default=".coverage")
    b.add_argument("--out", required=True)
    d = sub.add_parser("due")
    d.add_argument("--state", required=True)
    d.add_argument("--every", type=int, default=5)
    d.add_argument("--hours", type=float, default=24.0)
    d.add_argument("--head", default="HEAD")
    d.add_argument("--record", action="store_true")
    bl = sub.add_parser("blame")
    bl.add_argument("--good", required=True)
    bl.add_argument("--bad", required=True)
    bl.add_argument("--failed", nargs="*", default=[])
    bl.add_argument("--map")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return 2
    if a.cmd == "select":
        files = [("M", f) for f in a.files] if a.files else changed(a.base, a.head)
        res = select(a.base, a.head, files, a.map)
        print(json.dumps(res, indent=1) if a.json else render(res))
        return EXIT_FULL if res["full"] else 0
    if a.cmd == "build-map":
        print(f"select_tests: {build_map(a.cov, a.out)} source files mapped")
        return 0
    if a.cmd == "due":
        yes, why = due(a.state, every=a.every, hours=a.hours, head=a.head, record=a.record)
        print(("FULL GATE DUE: " if yes else "not due: ") + why)
        return 0 if yes else 1
    for r in blame(a.good, a.bad, a.failed, a.map):
        print(f"{r['sha']}  {len(r['overlap'])} overlap  {r['subject']}  {' '.join(r['overlap'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
