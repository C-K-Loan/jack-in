#!/usr/bin/env python3
"""Build the release file and its checksum, into one local folder. Uploads nothing.

    python3 scripts/release_file.py [OUT_DIR] [--root CHECKOUT] [--allow-placeholders]

OUT_DIR gets `cct.pyz` (built and run-checked by build_pyz.py, version from cct.__version__),
`SHA256SUMS` for the site and `RELEASE-NOTES.md`: the same hash as a line for the code host's
release notes, the second place the install page compares against.
Only a clean committed tree is built: any change `git status` shows is a refusal (exit 2).
So is a tree that holds cct/legacy-names.json (our private old names, which a pyz packs): the public
release is built from the public export, which leaves that file out.
A tree with a NOT-FOR-PUBLISHING file (an export with open placeholders) is refused too, unless
`--allow-placeholders` asks for a check build: that one is named cct-NOT-FOR-PUBLISHING.pyz.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_pyz

NAME = "cct.pyz"
MARK = "NOT-FOR-PUBLISHING"
MARKED_NAME = f"cct-{MARK}.pyz"
SUMS = "SHA256SUMS"
NOTES = "RELEASE-NOTES.md"
LEGACY = "cct/legacy-names.json"


def dirty(root: Path) -> str:
    """What `git status` shows for root; ValueError when there is no commit to release."""
    if not build_pyz.head_commit(root / "cct"):
        raise ValueError(f"{root} is not a git checkout: a release is built from a commit")
    mark = "## "  # --branch always prints this line: no output at all means git failed
    out = build_pyz._git(  # noqa: SLF001 - the same GIT_*-free git the build reads with
        root, "status", "--porcelain", "--branch", "--untracked-files=normal"
    )
    if not out.startswith(mark):
        raise ValueError(f"git cannot say whether {root} is clean")
    return "\n".join(line for line in out.splitlines() if not line.startswith(mark))


def release(root: Path, out_dir: Path, allow_placeholders: bool = False) -> Path:
    """Write the release file and SHA256SUMS into out_dir; return the file."""
    changed = dirty(root)
    if changed:
        raise ValueError(f"the tree is not clean, commit first:\n{changed}")
    if build_pyz._git(root, "ls-tree", "--name-only", "HEAD", "--", LEGACY):  # noqa: SLF001
        raise ValueError(f"{LEGACY} is in this tree: build the release from the public export")
    marked = bool(build_pyz._git(root, "ls-tree", "--name-only", "HEAD", "--", MARK))  # noqa: SLF001
    if marked and not allow_placeholders:
        raise ValueError(f"{MARK} is in this tree: it has open placeholders, not a release")
    out_dir.mkdir(parents=True, exist_ok=True)
    sums, notes = out_dir / SUMS, out_dir / NOTES
    for old in (sums, notes):
        old.unlink(missing_ok=True)  # never an old hash beside a new or a failed build
    name = MARKED_NAME if marked else NAME
    dest = out_dir / name
    if build_pyz.main([str(dest), "--pkg-root", str(root / "cct")]):
        raise ValueError("the build failed, no release file")
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    sums.write_text(f"{digest}  {name}\n", encoding="utf-8")
    notes.write_text(f"{name} sha256 {digest}\n", encoding="utf-8")
    return dest


def main(argv: list[str] | None = None) -> int:
    """CLI: release_file.py [OUT_DIR] [--root CHECKOUT] [--allow-placeholders]; 2 on refusal."""
    ap = argparse.ArgumentParser(description="build the release file and SHA256SUMS")
    ap.add_argument("out_dir", nargs="?", type=Path, default=Path("dist/release"))
    ap.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    ap.add_argument("--allow-placeholders", action="store_true", help="check build, marked")
    args = ap.parse_args(argv)
    try:
        dest = release(args.root, args.out_dir, args.allow_placeholders)
    except (ValueError, OSError) as e:
        print(f"release_file: {e}", file=sys.stderr)
        return 2
    print((dest.parent / SUMS).read_text(encoding="utf-8"), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
