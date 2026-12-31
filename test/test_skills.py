"""The shipped Claude Code skills (skills/*): front matter, real verbs and flags, installer."""

import pathlib
import re
import subprocess
import sys

import pytest

from cct import cli, commands, mcp

REPO = pathlib.Path(__file__).resolve().parent.parent
# cct's own skills; skills/install-cct is the website's unfilled template, not for this installer
SKILLS = sorted((REPO / "skills").glob("cct-*/SKILL.md"))
INSTALL = REPO / "etc" / "skills" / "install-skills"
NAMES = [p.parent.name for p in SKILLS]
FLAG = re.compile(r"(?<![\w-])--?[a-z][a-z-]*")
SPAWN_FLAGS = set(cli._FLAGS_WITH_VALUE) | set(cli._BOOL_FLAGS) | set(cli._PTY_FLAGS)


def code_spans(text):
    """Every fenced block line and inline code span."""
    fenced = re.findall(r"^```[a-z]*\n(.*?)^```", text, re.MULTILINE | re.DOTALL)
    rest = re.sub(r"^```[a-z]*\n.*?^```", "", text, flags=re.MULTILINE | re.DOTALL)
    inline = [s.replace("\n", " ") for s in re.findall(r"`([^`]+)`", rest)]
    return [line for block in fenced for line in block.splitlines()] + inline


def problems(span):
    """What in one `cct ...` line is not real: an unknown verb, or a flag it does not have."""
    words = re.sub(r'"[^"]*"', '""', span).split()
    if words[:1] != ["cct"]:
        return []
    head = words[1]
    if head.startswith("<"):
        known = SPAWN_FLAGS
    elif head in commands.all_names():
        known = set(FLAG.findall(commands.help_for(head)))
    else:
        return [f"unknown verb: {span}"]
    return [f"unknown flag {w}: {span}" for w in words[2:] if w.startswith("-") and w not in known]


def test_skills_01_the_expected_skills_ship():
    assert NAMES == ["cct-agent-status", "cct-inbox", "cct-send", "cct-spawn"]


@pytest.mark.parametrize("path", SKILLS, ids=NAMES)
def test_skills_02_front_matter(path):
    match = re.match(
        r"---\nname: (.+)\ndescription: (.+)\n---\n\n# ", path.read_text(encoding="utf-8")
    )
    assert match, "front matter is exactly name and a one-line description"
    name, description = match.groups()
    assert name == path.parent.name
    assert description.startswith("Use ") and len(description) <= 1024
    assert ": " not in description, "a plain YAML scalar cannot hold ': '"


@pytest.mark.parametrize("path", SKILLS, ids=NAMES)
def test_skills_03_only_real_verbs_flags_and_tools(path):
    text = path.read_text(encoding="utf-8")
    assert [p for span in code_spans(text) for p in problems(span)] == []
    tools = set(re.findall(r"mcp__cct__([a-z_]+)", text))
    assert tools <= set(mcp.CORE)


def test_skills_04_the_checker_catches_inventions():
    assert problems("cct frobnicate-xyz x")[0].startswith("unknown verb")  # no such verb, ever
    assert problems("cct send --twice x")[0].startswith("unknown flag --twice")
    assert problems("cct <name> --nope")[0].startswith("unknown flag --nope")
    assert problems('cct send x "--not-a-flag"') == [] == problems("echo hi")


def run(home, *args):
    return subprocess.run(
        [sys.executable, str(INSTALL), *args],
        env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_skills_05_install_fresh_then_again(tmp_path):
    first = run(tmp_path)
    assert first.returncode == 0, first.stderr
    assert first.stdout.count("copied SKILL.md") == len(SKILLS)
    for path in SKILLS:
        got = tmp_path / ".claude" / "skills" / path.parent.name / "SKILL.md"
        assert got.read_bytes() == path.read_bytes()
    second = run(tmp_path)
    assert second.returncode == 0
    assert second.stdout.count(": unchanged") == len(SKILLS)


def test_skills_06_a_changed_file_is_refused_and_kept(tmp_path):
    mine = tmp_path / "s" / "cct-send" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own\n")
    done = run(tmp_path, "--dest", str(tmp_path / "s"))
    assert done.returncode == 1
    assert "REFUSED: SKILL.md differs from this version" in done.stdout
    assert mine.read_text() == "my own\n"
    assert (tmp_path / "s" / "cct-spawn" / "SKILL.md").exists(), "the others still install"


def test_skills_07_links_and_foreign_targets(tmp_path):
    dest = tmp_path / "s"
    dest.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (dest / "cct-send").symlink_to(outside)
    (dest / "cct-spawn").write_text("a file\n")
    (dest / "cct-inbox").mkdir()
    (dest / "cct-inbox" / "SKILL.md").symlink_to(outside / "gone")
    copy = run(tmp_path, "--dest", str(dest))
    assert copy.returncode == 1
    assert copy.stdout.count("REFUSED") == 3
    assert list(outside.iterdir()) == [], "nothing is written through a link"
    linked = tmp_path / "l"
    assert run(tmp_path, "--link", "--dest", str(linked)).returncode == 0
    assert (linked / "cct-send").resolve() == REPO / "skills" / "cct-send"
    again = run(tmp_path, "--link", "--dest", str(linked))
    assert again.returncode == 0 and again.stdout.count("unchanged (linked)") == len(SKILLS)
    run(tmp_path, "--dest", str(tmp_path / "d"))
    refused = run(tmp_path, "--link", "--dest", str(tmp_path / "d"))
    assert refused.returncode == 1 and refused.stdout.count("REFUSED") == len(SKILLS)
