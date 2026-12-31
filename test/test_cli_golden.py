# ruff: noqa: E501
"""CLG: CLI goldens (P1 "visual baseline", part 2): the text of every command's --help and of the key read-only outputs.

Why: the Fable "delusional rounds" lanes (USER 12-23, hard rule "no visible change") may refactor but must not change what a command prints. Every PR of
those lanes runs this file; ANY difference fails and needs a human look. Not a behaviour spec: a tripwire.

What is pinned (test/fixtures/cli_golden/):
  help/<verb>.txt      `cct <verb> --help` of every registered verb, plus top-level `--help` (help/_top.txt)
  out/<name>.txt       key outputs in a FAKE STORE (a sandboxed CCT_DIR, two dormant agents, one task, no live tmux pane): ls, ls --json, ls --all,
                       who, doctor, task ls (+ --json), prompts (+ --json), top (non-tty = the one-shot table, + --json), inbox
Normalised, so the text is the same on any host, user and day: paths (the sandbox, the repo, HOME), the per-run name prefix, hosts, versions, uuids, times,
pids, ANSI. Everything is invented; nothing reads the real home, a real pane or the network.

A deliberate output change regenerates the goldens with exactly this command (the run FAILS on purpose, so a leftover variable can never turn the
gate green; rerun without it, and put the diff of test/fixtures/cli_golden/ in the PR for the human look):

    CCT_CLI_GOLDEN_REGEN=1 python -m pytest test/test_cli_golden.py

The tests themselves never write a golden except in that mode.
"""

import difflib
import io
import json
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from cct import commands, enginecheck, engines, initcmd, version

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
GOLDEN_DIR = os.path.join(HERE, "fixtures", "cli_golden")
REGEN_VAR = "CCT_CLI_GOLDEN_REGEN"
DAY = 86400.0

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_STAMP = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?")
_CLOCK = re.compile(r"(?<![\d.])\d\d:\d\d:\d\d(?![\d])")
_PID = re.compile(r"\b(pid[ =:]+)\d+", re.IGNORECASE)
# doctor's host probes: interpreter and tmux versions, the engines installed on the host, the state dir's mode (umask)
_PROBES = (
    (re.compile(r"(ok\s+python\s+)[\d.]+"), r"\g<1>{VER}"),
    (re.compile(r"(ok\s+tmux\s+)[\d.]+"), r"\g<1>{VER}"),
    (re.compile(r"(ok\s+engine\s+).*"), r"\g<1>{ENGINES}"),
    (re.compile(r"\bmode \d+"), "mode {MODE}"),
    # root installs the strict proof per host (cct/humanproof.MARKER): the row says which this host has
    (re.compile(r"^(\s*)\S+(\s+human proof\s+).*$", re.MULTILINE), r"\g<1>{HP}\g<2>{HUMAN_PROOF}"),
    # one row per engine installed on the host, with what its login check found: one placeholder for the block
    (re.compile(r"(?:^ *\S+ +login +\S+: .*\n)+", re.MULTILINE), "  {LOGINS}\n"),
)
_EPOCH = re.compile(r"(?<![\d.])1[6-9]\d{8}(?:\.\d+)?(?![\d])")


def normalise(text, iso):
    """The text with everything that differs between hosts, users, runs and days replaced by a {PLACEHOLDER}."""
    text = _ANSI.sub("", text)
    text = re.sub(r"(?m)^cct \S+ — ", "cct {VERSION} — ", text)  # a public copy starts at 0.0.1
    names = [
        (iso.state_dir, "{SANDBOX}"),
        (iso.agent_root, "{ROOT}"),
        (REPO, "{REPO}"),
        (os.path.expanduser("~"), "{HOME}"),
        (iso.name(""), "{P}"),
        (socket.gethostname(), "{HOST}"),
        (iso.socket, "{SOCKET}"),
    ]
    for raw, token in sorted(
        names, key=lambda p: -len(p[0])
    ):  # the longest path first: {ROOT} sits inside {SANDBOX}
        text = text.replace(raw, token)
    text = text.replace(version.version_line(), "{VERSION_LINE}")
    text = _UUID.sub("{UUID}", text)
    text = _STAMP.sub("{TIME}", text)
    text = _CLOCK.sub("{HMS}", text)
    text = _EPOCH.sub("{EPOCH}", text)
    text = _PID.sub(r"\g<1>{PID}", text)
    for pattern, repl in _PROBES:
        text = pattern.sub(repl, text)
    return "\n".join(line.rstrip() for line in text.splitlines()).rstrip("\n") + "\n"


def compare(directory, name, text, regen, root=None):
    """Fail unless `directory/name` (under `root`, default the golden folder) holds exactly `text`; with `regen`, write it and still fail."""
    path = os.path.join(root or GOLDEN_DIR, directory, name)
    if regen:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        pytest.fail(f"regenerated {directory}/{name}: rerun without {REGEN_VAR}")
    if not os.path.exists(path):
        pytest.fail(
            f"no golden {directory}/{name}: run it once with {REGEN_VAR}=1 (an intended new command only)"
        )
    with open(path, encoding="utf-8") as f:
        want = f.read()
    if want != text:
        diff = "".join(
            difflib.unified_diff(
                want.splitlines(True),
                text.splitlines(True),
                f"golden {directory}/{name}",
                "now",
                n=2,
            )
        )
        pytest.fail(
            f"{directory}/{name} changed (any change needs a human look; regenerate only for an INTENDED one: see the module docstring)\n{diff[:3000]}"
        )


def check(directory, name, text):
    """Compare unless the regenerate variable is set; collected so one run reports every difference."""
    try:
        compare(directory, name, text, bool(os.environ.get(REGEN_VAR)))
    except pytest.fail.Exception as e:
        return str(e)
    return ""


def _stamp_file(path, epoch):
    """Give every record of a transcript an embedded timestamp and mtime `epoch` (whole days ago, so the AGE column is stable)."""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(epoch))
    with open(path) as f:
        rows = [json.loads(line) for line in f]
    with open(path, "w") as f:
        f.writelines(json.dumps({**r, "timestamp": stamp}) + "\n" for r in rows)
    os.utime(path, (epoch, epoch))


@pytest.fixture
def store(iso):
    """The fake store: two dormant mapped agents (fleets alpha, bravo), one adoptable transcript, one open task. Nothing live."""
    for i, (name, fleet) in enumerate((("alpha-dev", "alpha"), ("bravo-dev", "bravo"))):
        who = iso.name(name)
        uuid, transcript = iso.seed_transcript(
            iso.agent_root, uuid=f"00000000-0000-4000-8000-00000000000{i + 1}", title=who
        )
        iso.write_mapping(who, uuid=uuid, cwd=iso.agent_root, fleet=fleet)
        _stamp_file(transcript, time.time() - (2 + i) * DAY)
    _, adoptable = iso.seed_transcript(
        iso.agent_root, uuid="00000000-0000-4000-8000-0000000000a1", title=iso.name("charlie-adopt")
    )
    _stamp_file(adoptable, time.time() - 5 * DAY)
    os.chmod(
        iso.cct_dir, 0o700
    )  # doctor notes a group-writable state dir: pin the mode so the umask of the host cannot add or drop that line
    iso.run(
        "task", "add", "write the golden tests", "--project", "demo", "--priority", "high", check=0
    )
    return iso


def run_cct(iso, *argv):
    """One real `bin/cct` process in the sandbox, columns and timezone pinned; returns stdout + stderr + the exit code, normalised."""
    r = iso.run(
        *argv,
        env={
            "COLUMNS": "100",
            "LINES": "40",
            "TZ": "UTC",
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
            "TERM": "dumb",
        },
        timeout=60,
    )
    return normalise(f"{r.stdout}{r.stderr}[exit {r.returncode}]\n", iso)


# the key outputs (name, argv): read-only, deterministic in the fake store
OUTPUTS = (
    ("ls", ("ls",)),
    ("ls-json", ("ls", "--json")),
    ("ls-all", ("ls", "--all")),
    ("who", ("who",)),
    ("doctor", ("doctor",)),
    ("task-ls", ("task", "ls", "--all")),
    ("task-ls-json", ("task", "ls", "--all", "--json")),
    ("prompts", ("prompts", "--local")),
    ("prompts-json", ("prompts", "--local", "--json")),
    ("top", ("top",)),
    ("top-json", ("top", "--json")),
    ("inbox", ("inbox",)),
)


def test_cli_golden_01_every_registered_verb_has_a_help_golden_and_no_stale_ones():
    """The golden set and the command registry cannot drift apart: a new verb needs its golden (regenerate), a removed verb loses its file."""
    have = {f[:-4] for f in os.listdir(os.path.join(GOLDEN_DIR, "help"))}
    want = {c.name for c in commands.COMMANDS} | {"_top"}
    assert have == want, f"missing {sorted(want - have)}, stale {sorted(have - want)}"
    have_out = {f[:-4] for f in os.listdir(os.path.join(GOLDEN_DIR, "out"))}
    assert have_out == {n for n, _ in OUTPUTS}


def test_cli_golden_02_help_of_every_command(iso):
    """`cct --help` and `cct <verb> --help` for every verb: the whole text, byte for byte."""
    verbs = [("_top", ("--help",))] + [(c.name, (c.name, "--help")) for c in commands.COMMANDS]
    with ThreadPoolExecutor(max_workers=8) as pool:
        texts = list(pool.map(lambda v: run_cct(iso, *v[1]), verbs))
    problems = [
        p for (name, _), text in zip(verbs, texts) if (p := check("help", name + ".txt", text))
    ]
    assert not problems, "\n".join(problems)


def test_cli_golden_03_key_outputs_in_the_fake_store(store):
    problems = [
        p for name, argv in OUTPUTS if (p := check("out", name + ".txt", run_cct(store, *argv)))
    ]
    assert not problems, "\n".join(problems)


def test_cli_golden_04_normalise_hides_host_user_and_time(iso):
    """The placeholders really remove what differs between machines (this is what makes the goldens portable)."""
    host = socket.gethostname()
    raw = (
        f"\x1b[1mhi\x1b[0m {iso.agent_root}/x {REPO}/cct {iso.name('a-b')} on {host} 2026-12-23T01:02:03Z at 01:02:03 pid 4242 "
        f"{version.version_line()} 123e4567-e89b-12d3-a456-426614174000 1793500000 \n"
        "ok   python      3.10 (need >= 3.10)\nok   tmux        3.4\nok   engine      claude, codex\n  note login       claude: not found: x\n  ok   login       codex: found (y), not tested\nstate is mode 775: x\n\n"
    )
    out = normalise(raw, iso)
    assert (
        out
        == "hi {ROOT}/x {REPO}/cct {P}a-b on {HOST} {TIME} at {HMS} pid {PID} {VERSION_LINE} {UUID} {EPOCH}\nok   python      {VER} (need >= 3.10)\nok   tmux        {VER}\nok   engine      {ENGINES}\n  {LOGINS}\nstate is mode {MODE}: x\n"
    )


def test_cli_golden_05_compare_writes_only_in_regen_mode(tmp_path):
    """The comparison fails on a change, on a missing golden and in regen mode (which writes the file first); a plain run never writes."""
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.txt").write_text("one\n")
    root = str(tmp_path)
    compare("d", "a.txt", "one\n", False, root)  # same: passes
    with pytest.raises(pytest.fail.Exception, match="changed"):
        compare("d", "a.txt", "two\n", False, root)
    assert (tmp_path / "d" / "a.txt").read_text() == "one\n"  # a plain run left it alone
    with pytest.raises(pytest.fail.Exception, match="no golden"):
        compare("d", "b.txt", "x\n", False, root)
    assert not (tmp_path / "d" / "b.txt").exists()
    with pytest.raises(pytest.fail.Exception, match="regenerated"):
        compare("e", "c.txt", "new\n", True, root)
    assert (tmp_path / "e" / "c.txt").read_text() == "new\n"
    with open(os.path.join(GOLDEN_DIR, "help", "_top.txt"), encoding="utf-8") as f:
        assert check("help", "_top.txt", f.read()) == ""  # check(): same -> empty string
    assert "changed" in check("help", "_top.txt", "something else\n")


def test_cli_golden_06_the_exact_text_of_doctors_login_rows(iso, monkeypatch):
    """The golden holds one {LOGINS} placeholder (a host has its own engines), so the wording of every row is pinned here with one fake engine."""
    fake = type("Fake", (), {"binary_default": "fake-cli"})
    monkeypatch.setitem(engines.ENGINES, "fakeng", fake)
    states = (("found", "$FAKE_KEY"), ("none", ""), ("unknown", "~/.fake"), ("unknown", ""))
    monkeypatch.setattr(enginecheck, "installed", lambda _cfg: [("fakeng", *s) for s in states])
    out = io.StringIO()
    initcmd._print(initcmd._engine_checks(iso.cfg), out)
    rows = (
        "  ok   login       fakeng: found ($FAKE_KEY), not tested\n"
        "  note login       fakeng: not found: start `fake-cli` once and sign in\n"
        "  note login       fakeng: unknown (~/.fake alone does not show a login): if it asks, start `fake-cli` once and sign in\n"
        "  note login       fakeng: unknown (cct does not know where it keeps its login)\n"
    )
    assert out.getvalue() == "  ok   engine      fakeng, fakeng, fakeng, fakeng\n" + rows
    assert normalise(rows, iso) == "  {LOGINS}\n"  # and the placeholder takes each of them
