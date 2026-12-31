#!/usr/bin/env python3
"""Per-PR changelog fragments: validate them and fold them into CHANGELOG.md at release.

A PR never edits CHANGELOG.md (every PR touched the same few lines, so concurrent PRs conflicted
and the merge train dropped them). It adds `changelog.d/<slug>.md` instead:

    section: Fixed
    - **What changed, for a user.** Why, in one or two sentences.
      A continuation line is indented by two spaces.
    - A second bullet of the same section.

`section:` is one of SECTIONS (the Keep-a-Changelog names plus the `Behaviour changes` section
this repo already uses). At release this script appends each fragment's bullets to the matching
`###` section of the TOP block of CHANGELOG.md (`## [Unreleased]`), in file-name order, and removes
the consumed fragments (`git rm` inside a git tree). Only the top block is ever touched: every
byte below it is left exactly as it was.

    changelog_assemble.py --check             # validate the fragments, change nothing
    changelog_assemble.py --dry-run           # print the new top block, change nothing
    changelog_assemble.py                     # fold into [Unreleased], remove the fragments
    changelog_assemble.py --release 1.2.0     # cut `## [1.2.0] - <today>`, fresh [Unreleased] above
    changelog_assemble.py --release 1.2.0 --commit    # ... and commit it, with the guard's marker

Exit: 0 ok, 1 invalid fragment or no top block, 2 usage.
"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SECTIONS = ("Added", "Changed", "Deprecated", "Removed", "Fixed", "Security", "Behaviour changes")
MARKER = "Changelog-Assemble: yes"  # trailer of the release commit; the guard accepts it
SLUG = re.compile(r"[a-z0-9][a-z0-9._-]*\.md")
TAG = re.compile(r"section:[ \t]*(.*)")


_RELEASE = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")


def fragment_files(root: pathlib.Path) -> list[pathlib.Path]:
    """The fragment files, in file-name order (README.md documents the directory and is not one)."""
    d = root / "changelog.d"
    return (
        sorted(p for p in d.glob("*") if p.is_file() and p.name != "README.md")
        if d.is_dir()
        else []
    )


def _shape_problem(body: list[str]) -> str:
    """What is wrong with a fragment's text after the section line ('' = nothing)."""
    if not body:
        return "empty (no bullet after the section line)"
    if not body[0].startswith("- ") or not body[0][2:].strip():
        return "the text after the section line must start with a '- ' bullet"
    bad = next((ln for ln in body if ln and not ln.startswith(("- ", "  "))), None)
    if bad is not None:
        return f"line {bad[:40]!r} is neither a '- ' bullet nor indented by two spaces"
    return ""


def parse_fragment(path: pathlib.Path) -> tuple[str, str, list[str]]:
    """(section, bullets text, problems) of one fragment; a non-empty problem list means invalid."""
    name = path.name
    if not SLUG.fullmatch(name):
        return "", "", [f"{name}: file name must be <slug>.md (lower-case letters, digits, . _ -)"]
    lines = path.read_text().splitlines()
    first = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    m = TAG.fullmatch(lines[first].strip()) if first is not None else None
    if not m:
        return "", "", [f"{name}: the first line must be 'section: <{'|'.join(SECTIONS)}>'"]
    section = m.group(1).strip()
    if section not in SECTIONS:
        return "", "", [f"{name}: unknown section {section!r} (known: {', '.join(SECTIONS)})"]
    body = [ln.rstrip() for ln in lines[first + 1 :]]
    while body and not body[0]:
        body.pop(0)
    while body and not body[-1]:
        body.pop()
    problem = _shape_problem(body)
    return section, "\n".join(body), [f"{name}: {problem}"] if problem else []


def validate(root: pathlib.Path) -> list[str]:
    """Every problem found in every fragment (empty = all valid).

    Anything in changelog.d/ that is not a readable plain file is a problem too: skipping it
    would drop a fragment without a word.
    """
    d = root / "changelog.d"
    odd = [
        f"{p.name}: not a plain file; fragments sit directly in changelog.d/"
        for p in sorted(d.glob("*"))
        if p.is_symlink() or not p.is_file()
    ]
    if odd:
        return odd
    return [p for f in fragment_files(root) for p in parse_fragment(f)[2]]


def split_bullets(lines: list[str]) -> list[str]:
    """Each '- ' bullet of `lines` with its continuation lines, as one string."""
    out: list[list[str]] = []
    open_ = False
    for ln in lines:
        if ln.startswith("- "):
            out.append([ln])
            open_ = True
        elif open_ and (not ln or ln.startswith("  ")):
            out[-1].append(ln)
        else:
            open_ = False
    return ["\n".join(x.rstrip() for x in b).rstrip() for b in out]


def section_bullets(head: list[str], tag: str) -> set[str]:
    """The bullets the top block already holds under `### tag`."""
    mine: list[str] = []
    inside = False
    for ln in head:
        if ln.startswith(("### ", "## ")):
            inside = ln == f"### {tag}"
            mine.append("")  # ends the bullet before the heading
        elif inside:
            mine.append(ln)
    return set(split_bullets(mine))


def top_block(lines: list[str]) -> tuple[int, int]:
    """[start, end) of the first `## [` block, or raise ValueError when there is none."""
    starts = [i for i, ln in enumerate(lines) if ln.startswith("## [")]
    if not starts:
        raise ValueError("CHANGELOG.md has no '## [' block")
    return starts[0], starts[1] if len(starts) > 1 else len(lines)


def insert_bullets(lines: list[str], tag: str, bullets: list[str]) -> list[str]:
    """`lines` (the top block) with `bullets` appended to its first `### tag` section.

    A missing section is added at the end of the block.
    """
    out = list(lines)
    heads = [i for i, ln in enumerate(out) if ln.startswith(("### ", "## "))]
    mine = [i for i in heads if out[i] == f"### {tag}"]
    if mine:
        nxt = [i for i in heads if i > mine[0]]
        end = nxt[0] if nxt else len(out)
    else:
        end = len(out)
        bullets = [f"### {tag}", *bullets]
    while (
        end > 0 and not out[end - 1].strip()
    ):  # insert above the blank lines that trail the section
        end -= 1
    out[end:end] = bullets
    return out


def assemble(text: str, fragments: list[tuple[str, str]], release: str = "", date: str = "") -> str:
    """The new CHANGELOG.md text: `fragments` ((section, bullets) pairs) folded into the top block.

    Everything from the second `## [` heading down is returned byte-for-byte. A bullet already in
    the top block is not added twice (a re-run after a failed `git rm` is a no-op). `release`
    renames the block to `## [release] - date` and puts a fresh empty `## [Unreleased]` above it.
    """
    lines = text.splitlines(keepends=True)
    start, end = top_block([ln.rstrip("\n") for ln in lines])
    head = [ln.rstrip("\n") for ln in lines[start:end]]
    if fragments and not head[0].startswith("## [Unreleased]"):
        # folding into a released block would file new entries under a version already out
        raise ValueError(f"the top block is {head[0]!r}, not '## [Unreleased]'; add one first")
    for tag in SECTIONS:
        # whole bullets of the same section: part of a longer one, or the same words under
        # another heading, is a different entry
        have = section_bullets(head, tag)
        mine = [b for s, text_ in fragments if s == tag for b in split_bullets(text_.split("\n"))]
        new = [b for b in mine if b not in have]
        if new:
            head = insert_bullets(head, tag, "\n".join(new).split("\n"))
    block = "".join(ln + "\n" for ln in head)
    if release:
        if not block.startswith("## [Unreleased]"):
            raise ValueError("the top block is not '## [Unreleased]'; nothing to release")
        block = f"## [Unreleased]\n\n## [{release}] - {date}" + block[len("## [Unreleased]") :]
    return "".join(lines[:start]) + block + "".join(lines[end:])


def git_run(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run `git -C root args`; never raises on a non-zero exit."""
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def bump(root: pathlib.Path, release: str) -> list[str]:
    """Write `release` into pyproject.toml and cct/__init__.py; the files changed."""
    done = []
    for name, key in (("pyproject.toml", "version"), ("cct/__init__.py", "__version__")):
        path = root / name
        if path.is_file():
            text, n = re.subn(
                rf'^{key} = "[^"]*"', f'{key} = "{release}"', path.read_text(), flags=re.MULTILINE
            )
            if n:
                path.write_text(text)
                done.append(name)
    return done


def consume(root: pathlib.Path, files: list[pathlib.Path]) -> list[str]:
    """Remove consumed fragments: `git rm` when tracked, else unlink; the paths git removed.

    OSError when git refuses the removal.
    """
    removed = []
    for f in files:
        # only a fragment HEAD holds leaves something for the commit to name
        in_head = git_run(root, "ls-tree", "--name-only", "HEAD", "--", str(f)).stdout.strip()
        if git_run(root, "ls-files", "--error-unmatch", "--", str(f)).returncode == 0:
            r = git_run(root, "rm", "-q", "-f", "--", str(f))
            if r.returncode:
                raise OSError(f"git rm {f.name} failed: {r.stderr.strip()}")
            if in_head:
                removed.append(str(f))
        else:
            f.unlink()
    return removed


def edits_not_ours(root: pathlib.Path, release: str) -> str:
    """`git status` of the files --commit will name, taken before this run writes them."""
    ours = ["CHANGELOG.md", *(["pyproject.toml", "cct/__init__.py"] if release else [])]
    return git_run(root, "status", "--porcelain", "--", *ours).stdout.strip()


def main(argv: list[str] | None = None, root: pathlib.Path = ROOT) -> int:  # noqa: PLR0911
    """CLI entry (see the module docstring)."""
    ap = argparse.ArgumentParser(description="fold changelog.d/ fragments into CHANGELOG.md")
    ap.add_argument("--check", action="store_true", help="validate the fragments only")
    ap.add_argument(
        "--dry-run", action="store_true", help="print the new top block, change nothing"
    )
    ap.add_argument(
        "--release",
        metavar="VERSION",
        default="",
        help="cut `## [VERSION] - <date>` from the folded block",
    )
    ap.add_argument("--date", default="", help="release date, YYYY-MM-DD (default: today)")
    ap.add_argument(
        "--commit", action="store_true", help=f"git commit the result with the trailer '{MARKER}'"
    )
    args = ap.parse_args(argv)
    if args.release and not _RELEASE.fullmatch(args.release):
        print(f"changelog: --release wants MAJOR.MINOR.PATCH, got {args.release!r}")
        return 2
    problems = validate(root)
    for p in problems:
        print(f"changelog: {p}")
    if problems:
        return 1
    files = fragment_files(root)
    if args.check:
        print(f"changelog: {len(files)} fragment(s) valid")
        return 0
    path = root / "CHANGELOG.md"
    old = path.read_text()
    try:
        new = assemble(
            old,
            [parse_fragment(f)[:2] for f in files],
            args.release,
            args.date or datetime.datetime.now(datetime.timezone.utc).date().isoformat(),
        )
    except ValueError as e:
        print(f"changelog: {e}")
        return 1
    if args.dry_run:
        out = new.splitlines()
        heads = [i for i, ln in enumerate(out) if ln.startswith("## [")]
        cut = (
            heads[2 if args.release else 1] if len(heads) > (2 if args.release else 1) else len(out)
        )
        print("".join(ln + "\n" for ln in out[heads[0] : cut]), end="")
        print(f"changelog: dry run, would consume {len(files)} fragment(s)")
        return 0
    if args.commit and (dirty := edits_not_ours(root, args.release)):
        print(f"changelog: uncommitted changes this script did not write:\n{dirty}")
        return 1
    path.write_text(new)
    try:
        removed = consume(root, files)
    except OSError as e:
        print(f"changelog: {e}")
        return 1
    bumped = bump(root, args.release) if args.release else []
    print(f"changelog: folded {len(files)} fragment(s) into CHANGELOG.md")
    if args.commit:
        paths = ["CHANGELOG.md", *bumped]
        r = git_run(root, "add", "--", *paths)
        if r.returncode:
            print(f"changelog: git add failed: {r.stderr.strip()}")
            return 1
        subject = (
            f"changelog: release {args.release}"
            if args.release
            else "changelog: assemble fragments"
        )
        # only these paths: other staged work must not travel under the trailer the guard trusts
        msg = f"{subject}\n\n{MARKER}"
        r = git_run(root, "commit", "-q", "-m", msg, "--", *paths, *removed)
        if r.returncode:
            print(f"changelog: git commit failed: {r.stderr.strip()}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
