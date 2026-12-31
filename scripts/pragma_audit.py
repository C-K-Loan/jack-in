#!/usr/bin/env python3
"""QA-04 pragma audit — every `# pragma: no cover` must carry a justification tag.

100% branch coverage is only honest if the exclusions are honest. A bare
`# pragma: no cover` can hide anything, so the gate requires each one to name WHY
it is uncoverable, drawn from a closed set. An untagged or unknown-tag pragma
FAILS the gate (QA-04) — you cannot pragma your way to 100%.

Importable (audit()/main()) so it is exercised in-process by test_qa and counts
under the same 100% coverage gate it enforces.
"""

from __future__ import annotations

import io
import sys
import tokenize
from pathlib import Path

__all__ = ["ALLOWED_TAGS", "PRAGMA", "Violation", "audit", "main"]

# The closed set of reasons a line may be excluded from coverage. Each names a
# genuinely-uncoverable condition; anything else is a coverage hole in disguise.
ALLOWED_TAGS = (
    "platform-exclusive",  # branch runs only on an OS this CI job isn't (mac-vs-linux)
    "defensive-unreachable",  # guard for a state the type/flow makes impossible; kept for safety
    "interactive-tty",  # needs a real terminal/attach a headless runner can't provide
    "forked-child",  # the child side of an os.fork(): leaves by os._exit, writes no coverage data
)

PRAGMA = "pragma: no cover"


class Violation:
    """One offending pragma: a file:line whose tag is missing or unknown."""

    def __init__(self, path: Path, lineno: int, line: str, reason: str) -> None:
        """Record an offending pragma at path:lineno with the failure reason."""
        self.path = path
        self.lineno = lineno
        self.line = line
        self.reason = reason

    def __str__(self) -> str:
        """Render as `path:lineno: reason -> source`."""
        return f"{self.path}:{self.lineno}: {self.reason} -> {self.line.strip()}"


def audit(roots: list[Path]) -> list[Violation]:
    """Scan every *.py under roots; return a Violation per untagged/unknown pragma.

    Only genuine COMMENT tokens are inspected (via tokenize), so a docstring or a
    string literal that merely mentions the pragma text is never a false positive.
    """
    violations: list[Violation] = []
    for root in roots:
        files = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            tokens = tokenize.generate_tokens(io.StringIO(text).readline)
            for tok in tokens:
                if tok.type != tokenize.COMMENT or PRAGMA not in tok.string:
                    continue
                if not any(tag in tok.string for tag in ALLOWED_TAGS):
                    violations.append(
                        Violation(
                            path,
                            tok.start[0],
                            tok.string,
                            "no-cover pragma missing a justification tag",
                        ),
                    )
    return violations


def main(argv: list[str] | None = None) -> int:
    """CLI: audit the given roots (default cct test scripts). Non-zero on any violation."""
    args = list(sys.argv[1:] if argv is None else argv)
    roots = [Path(a) for a in args] if args else [Path("cct"), Path("test"), Path("scripts")]
    roots = [r for r in roots if r.exists()]
    violations = audit(roots)
    if violations:
        print(f"pragma-audit: {len(violations)} disallowed no-cover pragma(s):", file=sys.stderr)
        for v in violations:
            print(f"  {v}", file=sys.stderr)
        print(f"allowed tags: {', '.join(ALLOWED_TAGS)}", file=sys.stderr)
        return 1
    print("pragma-audit: all no-cover pragmas carry a valid tag")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
