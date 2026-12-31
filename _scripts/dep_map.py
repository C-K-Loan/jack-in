#!/usr/bin/env python3
"""Generate docs/DEP-MAP.md: the cct/ intra-package import graph, leaf-first.

Stdlib only, ast based. For every cct/*.py it records lines, intra-package imports
(eager, lazy = inside a function, type = under `if TYPE_CHECKING:`), callers, test
files importing it, outside importers (bin/cct, scripts/, _scripts/, libexec/) and
the features it carries per docs/FEATURE-LEDGER.md. The leaf-first order is a
topological sort over runtime edges (eager + lazy); cycles are collapsed into
strongly-connected groups and ordered as one unit.

Usage: python3 _scripts/dep_map.py            regenerate docs/DEP-MAP.md
       python3 _scripts/dep_map.py --check    exit 1 if docs/DEP-MAP.md is stale
"""

from __future__ import annotations

import argparse
import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "cct"
OUT = ROOT / "docs" / "DEP-MAP.md"
LEDGER = ROOT / "docs" / "FEATURE-LEDGER.md"
COMMAND = "python3 _scripts/dep_map.py"
OUTSIDE = ("bin", "scripts", "_scripts", "libexec")
TESTS = "test"

EAGER, LAZY, TYPE = "eager", "lazy", "type"
RANK = {EAGER: 0, LAZY: 1, TYPE: 2}


@dataclass
class Module:
    """One cct/*.py file and everything the map says about it."""

    name: str
    lines: int
    imports: dict[str, str] = field(default_factory=dict)
    callers: dict[str, str] = field(default_factory=dict)
    outside: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    features: list[str] = field(default_factory=list)


def _is_type_checking(node: ast.If) -> bool:
    test = node.test
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _imports(tree: ast.AST) -> list[tuple[ast.Import | ast.ImportFrom, str]]:
    """Every import statement in `tree` with its kind (eager/lazy/type)."""
    found: list[tuple[ast.Import | ast.ImportFrom, str]] = []

    def walk(node: ast.AST, kind: str) -> None:
        for child in ast.iter_child_nodes(node):
            sub = kind
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sub = LAZY if kind == EAGER else kind
            elif isinstance(child, ast.If) and _is_type_checking(child):
                sub = TYPE
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                found.append((child, sub))
            walk(child, sub)

    walk(tree, EAGER)
    return found


def _targets(node: ast.Import | ast.ImportFrom, names: set[str], *, inside: bool) -> set[str]:
    """Package modules `node` imports. `inside` enables relative-import resolution."""
    out: set[str] = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            if parts[0] == "cct":
                out.add(parts[1] if len(parts) > 1 and parts[1] in names else "__init__")
        return out
    if node.level:
        if not inside or node.level != 1:
            return out
        base = node.module
    elif node.module and node.module.split(".")[0] == "cct":
        base = node.module.split(".", 1)[1] if "." in node.module else None
    else:
        return out
    if base:
        out.add(base.split(".")[0] if base.split(".")[0] in names else "__init__")
        return out
    for alias in node.names:
        out.add(alias.name if alias.name in names else "__init__")
    return out


def _parse(path: Path) -> ast.AST | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError, ValueError):
        return None


def _python_files(top: Path) -> list[Path]:
    if top.is_file():
        return [top]
    if not top.is_dir():
        return []
    return sorted(
        p
        for p in top.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.suffix in {".py", ""}
    )


def load_ledger(path: Path) -> dict[str, list[str]] | None:
    """Map cct module name -> ["13 Verified send", ...]; None when the ledger is missing."""
    if not path.is_file():
        return None
    carried: dict[str, list[str]] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in raw.strip().strip("|").split("|")]
        if len(cells) < 3 or not cells[0].isdigit():
            continue
        label = f"{cells[0]} {cells[1]}".strip()
        for item in cells[2].split(","):
            ref = item.strip().strip("`")
            if ref.startswith("cct/") and ref.endswith(".py"):
                carried.setdefault(ref[4:-3], []).append(label)
    return carried


def _scan_package(pkg: Path) -> dict[str, Module]:
    paths = sorted(pkg.glob("*.py"))
    names = {p.stem for p in paths}
    mods: dict[str, Module] = {}
    for p in paths:
        text = p.read_text(encoding="utf-8")
        mod = mods[p.stem] = Module(p.stem, len(text.splitlines()))
        for node, kind in _imports(ast.parse(text, filename=str(p))):
            for tgt in _targets(node, names, inside=True) - {p.stem}:
                prev = mod.imports.get(tgt)
                if prev is None or RANK[kind] < RANK[prev]:
                    mod.imports[tgt] = kind
    for name, mod in mods.items():
        for tgt, kind in mod.imports.items():
            mods[tgt].callers[name] = kind
    return mods


def _scan_importers(root: Path, mods: dict[str, Module]) -> None:
    names = set(mods)
    for top in (*OUTSIDE, TESTS):
        for f in _python_files(root / top):
            tree = _parse(f)
            if tree is None:
                continue
            rel = f.relative_to(root).as_posix()
            hit: set[str] = set()
            for node, _ in _imports(tree):
                hit |= _targets(node, names, inside=False)
            for tgt in hit:
                (mods[tgt].tests if top == TESTS else mods[tgt].outside).append(rel)


def build(root: Path = ROOT) -> tuple[dict[str, Module], bool]:
    """Scan the tree. Returns (modules by name, whether the ledger was found)."""
    mods = _scan_package(root / "cct")
    _scan_importers(root, mods)
    ledger = load_ledger(root / "docs" / "FEATURE-LEDGER.md")
    for name, mod in mods.items():
        mod.features = (ledger or {}).get(name, [])
    return mods, ledger is not None


def _sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan, iterative. Emits components dependencies-first (reverse topological)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on: set[str] = set()
    out: list[list[str]] = []
    for start in sorted(graph):
        if start in index:
            continue
        work = [(start, iter(sorted(graph[start])))]
        index[start] = low[start] = len(index)
        stack.append(start)
        on.add(start)
        while work:
            node, it = work[-1]
            nxt = next(it, None)
            if nxt is None:
                work.pop()
                if work:
                    low[work[-1][0]] = min(low[work[-1][0]], low[node])
                if low[node] == index[node]:
                    comp: list[str] = []
                    while not comp or comp[-1] != node:
                        comp.append(stack.pop())
                        on.discard(comp[-1])
                    out.append(sorted(comp))
            elif nxt not in index:
                index[nxt] = low[nxt] = len(index)
                stack.append(nxt)
                on.add(nxt)
                work.append((nxt, iter(sorted(graph[nxt]))))
            elif nxt in on:
                low[node] = min(low[node], index[nxt])
    return out


def leaf_first(mods: dict[str, Module]) -> list[list[str]]:
    """Units in leaf-first order over runtime edges; ties broken by name, stably."""
    graph = {n: {t for t, k in m.imports.items() if k != TYPE} for n, m in mods.items()}
    comps = _sccs(graph)
    owner = {n: i for i, c in enumerate(comps) for n in c}
    deps = {i: {owner[t] for n in c for t in graph[n]} - {i} for i, c in enumerate(comps)}
    done: set[int] = set()
    order: list[list[str]] = []
    while len(done) < len(comps):
        ready = sorted(
            (i for i in deps if i not in done and deps[i] <= done), key=lambda i: comps[i][0]
        )
        done.update(ready)
        order.extend(comps[i] for i in ready)
    return order


def _edges(edges: dict[str, str]) -> str:
    if not edges:
        return "-"
    tag = {EAGER: "", LAZY: " (lazy)", TYPE: " (type)"}
    return ", ".join(f"{n}{tag[k]}" for n, k in sorted(edges.items()))


def _files(files: list[str]) -> str:
    return ", ".join(sorted(files)) if files else "-"


def render(mods: dict[str, Module], *, have_ledger: bool) -> str:
    """The full DEP-MAP.md text."""
    order = leaf_first(mods)
    cycles = [u for u in order if len(u) > 1]
    lines = [
        "# cct dependency map",
        "",
        f"GENERATED FILE, never hand-edit. Regenerate with `{COMMAND}`;",
        f"`{COMMAND} --check` exits 1 when this file is stale.",
        "",
        "Edge kinds: plain = module-level import, (lazy) = function-level import,",
        "(type) = under `if TYPE_CHECKING:`. Leaf-first order uses runtime edges",
        "(plain + lazy); type-only edges are listed but do not order.",
        "",
        "## Summary",
        "",
        f"- modules: {len(mods)}",
        f"- total lines: {sum(m.lines for m in mods.values())}",
        f"- cycles: {len(cycles)}" + ("" if cycles else " (none)"),
    ]
    lines += [f"  - {{{', '.join(u)}}}" for u in cycles]
    if not have_ledger:
        lines.append("- features: (ledger missing)")
    lines += ["", "## Leaf-first order", ""]
    for i, unit in enumerate(order, 1):
        text = f"{{{', '.join(unit)}}} (cycle, one unit)" if len(unit) > 1 else unit[0]
        lines.append(f"{i}. {text}")
    lines += ["", "## Modules", ""]
    for unit in order:
        for name in unit:
            m = mods[name]
            feats = ", ".join(m.features) if m.features else "-"
            if not have_ledger:
                feats = "(ledger missing)"
            lines += [
                f"### cct/{name}.py",
                "",
                f"- lines: {m.lines}",
                f"- imports: {_edges(m.imports)}",
                f"- imported-by: {_edges(m.callers)}",
                f"- outside importers: {_files(m.outside)}",
                f"- tests ({len(m.tests)}): {_files(m.tests)}",
                f"- features: {feats}",
                "",
            ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry: regenerate, or with --check report staleness via exit code."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if DEP-MAP.md is stale")
    args = ap.parse_args(argv)
    mods, have_ledger = build()
    text = render(mods, have_ledger=have_ledger)
    if args.check:
        current = OUT.read_text(encoding="utf-8") if OUT.is_file() else ""
        if current != text:
            print(f"{OUT.relative_to(ROOT)} is stale; run {COMMAND}", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
